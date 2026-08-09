#!/usr/bin/env bash
# =============================================================================
#  End-to-end smoke test for the local rbuilder devnet.
#
#    scripts/smoke-test.sh            # full run
#    scripts/smoke-test.sh --quick    # skip the two slowest checks (5, 9)
#
#  Exits non-zero if ANY required check fails. Each check prints PASS / FAIL
#  and, on failure, what to look at.
#
#  Checks
#    1  reth JSON-RPC responds and reports the expected chain id
#    2  Lighthouse reports a head slot that is advancing
#    3  the validator set is active and the VC has keys loaded
#    4  rbuilder received payload attribute events from the CL
#    5  rbuilder saw a transaction that was sent only to reth's mempool (IPC)
#    6  rbuilder accepted a bundle over eth_sendBundle
#    7  the local relay received a builder submission
#    8  a block built by rbuilder was delivered to the proposer
#    9  the submitted transaction landed on chain
#   10  logs and order-flow traces are on persistent volumes
# =============================================================================
set -uo pipefail
cd "$(dirname "$0")/.."

QUICK=0
[ "${1:-}" = "--quick" ] && QUICK=1

# shellcheck source=scripts/lib/envfile.sh
. "$(dirname "$0")/lib/envfile.sh"

RETH="http://127.0.0.1:${PORT_RETH_HTTP:-8545}"
BEACON="http://127.0.0.1:${PORT_LIGHTHOUSE_BN_HTTP:-5052}"
VC_METRICS="http://127.0.0.1:${PORT_LIGHTHOUSE_VC_METRICS:-5064}"
RELAY="http://127.0.0.1:${PORT_RELAY_API:-9062}"
RBUILDER_RPC="http://127.0.0.1:${PORT_RBUILDER_RPC:-8645}"
RBUILDER_TELEMETRY="http://127.0.0.1:${PORT_RBUILDER_TELEMETRY:-6060}"
EXPECTED_CHAIN_ID="${DEVNET_CHAIN_ID:-7788}"

PASSED=0
FAILED=0
declare -a FAILURES=()

RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; BOLD=$'\033[1m'; RESET=$'\033[0m'
[ -t 1 ] || { RED=""; GREEN=""; YELLOW=""; BOLD=""; RESET=""; }

step()  { printf '\n%s[%s]%s %s\n' "${BOLD}" "$1" "${RESET}" "$2"; }
pass()  { PASSED=$((PASSED+1)); printf '     %sPASS%s  %s\n' "${GREEN}" "${RESET}" "$1"; }
fail()  { FAILED=$((FAILED+1)); FAILURES+=("$1"); printf '     %sFAIL%s  %s\n' "${RED}" "${RESET}" "$1"; }
hint()  { printf '           %s%s%s\n' "${YELLOW}" "$1" "${RESET}"; }
info()  { printf '           %s\n' "$1"; }

for tool in curl jq docker; do
  command -v "${tool}" >/dev/null 2>&1 || { echo "ERROR: '${tool}' is required" >&2; exit 2; }
done

rpc() { # rpc <url> <method> <params-json>
  curl -fsS --max-time 10 -X POST -H 'content-type: application/json' \
    --data "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"$2\",\"params\":$3}" "$1"
}

echo "=============================================================="
echo " rbuilder local devnet smoke test"
echo " reth=${RETH}  beacon=${BEACON}  relay=${RELAY}  rbuilder=${RBUILDER_RPC}"
echo "=============================================================="

# -----------------------------------------------------------------------------
step 1 "reth JSON-RPC responds"
# -----------------------------------------------------------------------------
CHAIN_ID_HEX="$(rpc "${RETH}" eth_chainId '[]' 2>/dev/null | jq -r '.result // empty')"
if [ -n "${CHAIN_ID_HEX}" ]; then
  CHAIN_ID=$((CHAIN_ID_HEX))
  if [ "${CHAIN_ID}" = "${EXPECTED_CHAIN_ID}" ]; then
    BLOCK_HEX="$(rpc "${RETH}" eth_blockNumber '[]' | jq -r '.result')"
    pass "chain id ${CHAIN_ID}, head block $((BLOCK_HEX))"
  else
    fail "chain id is ${CHAIN_ID}, expected ${EXPECTED_CHAIN_ID}"
    hint "the shared volume may hold a chain from an older .env; run 'make clean'"
  fi
else
  fail "reth did not answer eth_chainId"
  hint "docker compose logs --tail=80 reth"
fi

# -----------------------------------------------------------------------------
step 2 "Lighthouse reports an advancing head slot"
# -----------------------------------------------------------------------------
SLOT_A="$(curl -fsS --max-time 10 "${BEACON}/eth/v1/node/syncing" 2>/dev/null | jq -r '.data.head_slot // empty')"
if [ -z "${SLOT_A}" ]; then
  fail "beacon node did not report a head slot"
  hint "docker compose logs --tail=80 lighthouse-bn"
elif [ "${SLOT_A}" = "0" ]; then
  info "head slot is 0; waiting up to 60s for genesis ..."
  for _ in $(seq 1 60); do
    sleep 1
    SLOT_A="$(curl -fsS --max-time 5 "${BEACON}/eth/v1/node/syncing" | jq -r '.data.head_slot // "0"')"
    [ "${SLOT_A}" != "0" ] && break
  done
fi

if [ -n "${SLOT_A}" ] && [ "${SLOT_A}" != "0" ]; then
  SLOT_SECS="$(docker compose exec -T lighthouse-bn cat /shared/metadata/devnet.env 2>/dev/null \
                 | awk -F= '/^SECONDS_PER_SLOT=/{print $2}')"
  SLOT_SECS="${SLOT_SECS:-3}"
  sleep $(( SLOT_SECS * 2 + 1 ))
  SLOT_B="$(curl -fsS --max-time 5 "${BEACON}/eth/v1/node/syncing" | jq -r '.data.head_slot // "0"')"
  if [ "${SLOT_B}" -gt "${SLOT_A}" ]; then
    pass "head slot advanced ${SLOT_A} -> ${SLOT_B}"
  else
    fail "head slot stuck at ${SLOT_A}"
    hint "the chain is not producing blocks; check the Engine API:"
    hint "  docker compose logs --tail=80 lighthouse-bn | grep -i 'execution\\|engine\\|jwt'"
  fi
else
  fail "chain never reached slot 1"
  hint "genesis may still be in the future; check MIN_GENESIS_TIME:"
  hint "  docker compose exec reth cat /shared/metadata/devnet.env"
fi

# -----------------------------------------------------------------------------
step 3 "validator is active"
# -----------------------------------------------------------------------------
ACTIVE="$(curl -fsS --max-time 20 \
  "${BEACON}/eth/v1/beacon/states/head/validators?status=active_ongoing" 2>/dev/null \
  | jq -r '.data | length // 0')"
VC_ENABLED="$(curl -fsS --max-time 10 "${VC_METRICS}/metrics" 2>/dev/null \
  | awk '/^vc_beacon_attester_count\{task="current_epoch"\}/{value=$2} END{print value}')"
if [ "${ACTIVE:-0}" -gt 0 ] 2>/dev/null && [ "${VC_ENABLED:-0}" != "0" ] && [ -n "${VC_ENABLED:-}" ]; then
  pass "${ACTIVE} active validators on chain, ${VC_ENABLED%.*} enabled in the VC"
else
  fail "no active validator (chain=${ACTIVE:-?}, vc=${VC_ENABLED:-?})"
  hint "docker compose logs --tail=80 lighthouse-vc"
  hint "check the keystores were generated: docker compose exec reth ls /shared/validator-keys/keys | head"
fi

# -----------------------------------------------------------------------------
step 4 "rbuilder receives payload attribute events"
# -----------------------------------------------------------------------------
if docker compose exec -T rbuilder \
     grep -q "Payload attributes received from CL client" /logs/rbuilder.log 2>/dev/null; then
  LAST="$(docker compose exec -T rbuilder \
            grep "Payload attributes received from CL client" /logs/rbuilder.log \
            | tail -1 | tr -d '\r')"
  pass "rbuilder is consuming payload_attributes"
  info "${LAST:0:160}"
else
  fail "rbuilder has not logged a payload attributes event"
  hint "rbuilder subscribes to \$CL_NODE_URL/eth/v1/events?topics=payload_attributes"
  hint "  curl -sN '${BEACON}/eth/v1/events?topics=payload_attributes' | head -5"
  hint "Lighthouse only emits these every slot when started with --always-prepare-payload"
fi

# -----------------------------------------------------------------------------
step 5 "rbuilder sees a transaction from reth's mempool (IPC path)"
# -----------------------------------------------------------------------------
MEMPOOL_TX=""
if [ "${QUICK}" = "1" ]; then
  info "skipped (--quick)"
else
  SEND_OUT="$(docker compose exec -T txgen python -u /app/send.py tx --endpoint reth 2>/dev/null)"
  MEMPOOL_TX="$(echo "${SEND_OUT}" | jq -r '.tx_hash // empty')"
  if [ -z "${MEMPOOL_TX}" ]; then
    fail "could not submit a transaction to reth"
    info "${SEND_OUT}"
  else
    info "sent ${MEMPOOL_TX} to reth only (not to rbuilder's RPC)"
    FOUND=0
    for _ in $(seq 1 40); do
      if docker compose exec -T rbuilder \
           grep -rqil "${MEMPOOL_TX#0x}" /experiments/traces 2>/dev/null; then
        FOUND=1; break
      fi
      sleep 3
    done
    if [ "${FOUND}" = "1" ]; then
      pass "transaction appeared in rbuilder's order-flow trace, so it arrived over IPC"
    else
      fail "transaction never showed up in rbuilder's order flow"
      hint "check the IPC socket is shared and readable:"
      hint "  docker compose exec rbuilder ls -l /shared/reth.ipc"
      hint "  docker compose logs --tail=50 rbuilder | grep -i ipc"
      hint "also check the trace decoder is running: docker compose logs --tail=20 trace-decoder"
    fi
  fi
fi

# -----------------------------------------------------------------------------
step 6 "rbuilder accepts a bundle"
# -----------------------------------------------------------------------------
BUNDLE_OUT="$(docker compose exec -T txgen python -u /app/send.py bundle --txs 2 2>/dev/null)"
BUNDLE_RESULT="$(echo "${BUNDLE_OUT}" | jq -r '.response.result // empty' 2>/dev/null)"
BUNDLE_ERROR="$(echo "${BUNDLE_OUT}" | jq -r '.response.error // empty' 2>/dev/null)"
BUNDLE_TX="$(echo "${BUNDLE_OUT}" | jq -r '.tx_hashes[0] // empty' 2>/dev/null)"
# rbuilder's eth_sendBundle handler is fire-and-forget: it queues the order and
# replies {"jsonrpc":"2.0","result":null,"id":1}. A null result is therefore
# SUCCESS, and only a JSON-RPC "error" member means rejection. (rbuilder also
# logs "Bundle hash is not set" when the optional metadata bundle hash is
# absent - rpc_server.rs warns and carries on, so it is not a failure either.)
if [ -z "${BUNDLE_ERROR}" ] && echo "${BUNDLE_OUT}" | jq -e 'has("response")' >/dev/null 2>&1; then
  pass "eth_sendBundle accepted (result: ${BUNDLE_RESULT:-null - expected, the call is fire-and-forget})"
else
  fail "eth_sendBundle was rejected"
  info "${BUNDLE_OUT}"
  hint "curl -s -X POST -H 'content-type: application/json' \\"
  hint "  --data '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_sendBundle\",\"params\":[{\"txs\":[],\"blockNumber\":\"0x1\"}]}' \\"
  hint "  ${RBUILDER_RPC}"
fi

# also exercise the mev_sendBundle adapter, reported separately (non-fatal)
MEV_OUT="$(docker compose exec -T txgen python -u /app/send.py mev-bundle 2>/dev/null)"
# Same fire-and-forget contract as eth_sendBundle above: the shim forwards
# rbuilder's reply verbatim, so a null result means accepted. Testing with
# `jq -e '.response.result'` would report every success as a rejection,
# because jq -e exits 1 when the selected value is null.
if [ -z "$(echo "${MEV_OUT}" | jq -r '.response.error // empty' 2>/dev/null)" ] \
   && echo "${MEV_OUT}" | jq -e 'has("response")' >/dev/null 2>&1; then
  info "mev_sendBundle adapter accepted a bundle too"
else
  info "note: mev_sendBundle adapter did not accept a bundle (not a required check)"
  info "${MEV_OUT}"
fi

# -----------------------------------------------------------------------------
step 7 "local relay received a builder submission"
# -----------------------------------------------------------------------------
# Unlike proposer_payload_delivered, this endpoint refuses an unfiltered query:
#   {"code":400,"message":"need to query for specific slot or block_hash or
#    block_number or builder_pubkey"}
# so a plain ?limit=N always looks like "no submissions". Walk back over recent
# slots instead and ask for each one explicitly.
RECEIVED_COUNT=0
BUILDER_PK=""
for _ in $(seq 1 30); do
  HEAD_SLOT="$(curl -fsS --max-time 10 "${BEACON}/eth/v1/beacon/headers/head" 2>/dev/null \
                | jq -r '.data.header.message.slot // empty')"
  [ -z "${HEAD_SLOT}" ] && { sleep "${SLOT_SECS:-3}"; continue; }
  for back in $(seq 0 15); do
    SLOT=$((HEAD_SLOT - back))
    [ "${SLOT}" -lt 0 ] && break
    BODY="$(curl -fsS --max-time 10 \
      "${RELAY}/relay/v1/data/bidtraces/builder_blocks_received?slot=${SLOT}" 2>/dev/null)"
    N="$(echo "${BODY}" | jq -r 'if type=="array" then length else 0 end' 2>/dev/null)"
    if [ "${N:-0}" -gt 0 ] 2>/dev/null; then
      RECEIVED_COUNT="${N}"
      BUILDER_PK="$(echo "${BODY}" | jq -r '.[0].builder_pubkey // "?"')"
      FOUND_SLOT="${SLOT}"
      break
    fi
  done
  [ "${RECEIVED_COUNT:-0}" -gt 0 ] 2>/dev/null && break
  sleep "${SLOT_SECS:-3}"
done
if [ "${RECEIVED_COUNT:-0}" -gt 0 ] 2>/dev/null; then
  pass "${RECEIVED_COUNT} builder submission(s) in slot ${FOUND_SLOT}, builder ${BUILDER_PK:0:20}..."
else
  fail "the relay has no builder submissions"
  hint "docker compose logs --tail=100 rbuilder | grep -i 'relay\\|submit\\|bid'"
  hint "docker compose logs --tail=100 relay-api | grep -i 'submitNewBlock\\|error'"
  hint "a common cause is the relay not knowing the proposer for the slot:"
  hint "  docker compose logs --tail=50 relay-housekeeper"
fi

# -----------------------------------------------------------------------------
step 8 "a block built by rbuilder was delivered to the proposer"
# -----------------------------------------------------------------------------
DELIVERED_COUNT=0
for _ in $(seq 1 45); do
  DELIVERED_COUNT="$(curl -fsS --max-time 10 \
    "${RELAY}/relay/v1/data/bidtraces/proposer_payload_delivered?limit=20" 2>/dev/null \
    | jq -r 'length // 0')"
  [ "${DELIVERED_COUNT:-0}" -gt 0 ] 2>/dev/null && break
  sleep "${SLOT_SECS:-3}"
done
if [ "${DELIVERED_COUNT:-0}" -gt 0 ] 2>/dev/null; then
  LATEST="$(curl -fsS "${RELAY}/relay/v1/data/bidtraces/proposer_payload_delivered?limit=1")"
  D_BLOCK="$(echo "${LATEST}" | jq -r '.[0].block_number')"
  D_HASH="$(echo "${LATEST}" | jq -r '.[0].block_hash')"
  D_VALUE="$(echo "${LATEST}" | jq -r '.[0].value')"
  ONCHAIN_HASH="$(rpc "${RETH}" eth_getBlockByNumber "[\"$(printf '0x%x' "${D_BLOCK}")\",false]" \
                   | jq -r '.result.hash // empty')"
  if [ "${ONCHAIN_HASH}" = "${D_HASH}" ]; then
    pass "${DELIVERED_COUNT} delivered payload(s); block ${D_BLOCK} (${D_VALUE} wei) is canonical"
  else
    pass "${DELIVERED_COUNT} delivered payload(s) recorded"
    info "note: latest delivered block ${D_BLOCK} is not the canonical head hash (reorg or lag)"
  fi
else
  fail "no payload was delivered to the proposer"
  hint "the proposer path is VC -> BN --builder -> mev-boost -> relay:"
  hint "  docker compose logs --tail=60 mev-boost"
  hint "  docker compose logs --tail=60 lighthouse-vc | grep -i builder"
  hint "the VC must run with --builder-proposals (and here --prefer-builder-proposals)"
fi

# -----------------------------------------------------------------------------
step 9 "submitted transaction landed on chain"
# -----------------------------------------------------------------------------
TARGET_TX="${MEMPOOL_TX:-${BUNDLE_TX:-}}"
if [ "${QUICK}" = "1" ] && [ -z "${TARGET_TX}" ]; then
  info "skipped (--quick)"
elif [ -z "${TARGET_TX}" ]; then
  fail "no transaction hash to check (earlier submissions failed)"
else
  RECEIPT=""
  for _ in $(seq 1 45); do
    RECEIPT="$(rpc "${RETH}" eth_getTransactionReceipt "[\"${TARGET_TX}\"]" | jq -r '.result // empty')"
    [ -n "${RECEIPT}" ] && [ "${RECEIPT}" != "null" ] && break
    sleep 3
  done
  if [ -n "${RECEIPT}" ] && [ "${RECEIPT}" != "null" ]; then
    R_BLOCK=$(( $(echo "${RECEIPT}" | jq -r '.blockNumber') ))
    R_STATUS="$(echo "${RECEIPT}" | jq -r '.status')"
    pass "tx ${TARGET_TX:0:18}... included in block ${R_BLOCK} (status ${R_STATUS})"
  else
    fail "tx ${TARGET_TX:0:18}... never landed"
    hint "was it priced below the base fee, or did the block come from reth's local"
    hint "payload builder instead of rbuilder? compare:"
    hint "  scripts/relay-blocks.sh"
  fi
fi

# -----------------------------------------------------------------------------
step 10 "logs and traces are on persistent volumes"
# -----------------------------------------------------------------------------
LOG_OK=0; TRACE_OK=0; DECODED_OK=0
docker compose exec -T rbuilder test -s /logs/rbuilder.log >/dev/null 2>&1 && LOG_OK=1
TRACE_N="$(docker compose exec -T rbuilder sh -c 'ls -1 /shared/rbuilder/traces/*.bin 2>/dev/null | wc -l' 2>/dev/null | tr -d ' \r')"
DECODED_N="$(docker compose exec -T rbuilder sh -c 'ls -1 /experiments/traces/*.txt 2>/dev/null | wc -l' 2>/dev/null | tr -d ' \r')"
SLOT_N="$(docker compose exec -T rbuilder sh -c 'ls -1 /experiments/slots/*.jsonl 2>/dev/null | wc -l' 2>/dev/null | tr -d ' \r')"
WORK_N="$(docker compose exec -T rbuilder sh -c 'ls -1 /experiments/workload/*.jsonl 2>/dev/null | wc -l' 2>/dev/null | tr -d ' \r')"
[ "${TRACE_N:-0}" -gt 0 ] 2>/dev/null && TRACE_OK=1
[ "${DECODED_N:-0}" -gt 0 ] 2>/dev/null && DECODED_OK=1

if [ "${LOG_OK}" = "1" ] && [ "${TRACE_OK}" = "1" ]; then
  pass "rbuilder.log present, ${TRACE_N} trace file(s), ${DECODED_N} decoded, ${SLOT_N} slot record file(s), ${WORK_N} workload file(s)"
  [ "${DECODED_OK}" = "0" ] && info "note: no decoded traces yet (the decoder runs one block behind)"
else
  fail "expected artefacts missing (log=${LOG_OK} traces=${TRACE_N:-0})"
  hint "orderflow_tracing_store_path must be set and writable:"
  hint "  docker compose exec rbuilder ls -ld /shared/rbuilder/traces"
  hint "  docker compose exec rbuilder grep orderflow /shared/rbuilder/rbuilder.runtime.toml"
fi

# -----------------------------------------------------------------------------
echo
echo "=============================================================="
printf ' %spassed: %d%s   %sfailed: %d%s\n' "${GREEN}" "${PASSED}" "${RESET}" \
  "$([ "${FAILED}" -gt 0 ] && echo "${RED}" || echo "${GREEN}")" "${FAILED}" "${RESET}"
if [ "${FAILED}" -gt 0 ]; then
  echo " failed checks:"
  for f in "${FAILURES[@]}"; do echo "   - ${f}"; done
fi
echo "=============================================================="
[ "${FAILED}" -eq 0 ] || exit 1
exit 0
