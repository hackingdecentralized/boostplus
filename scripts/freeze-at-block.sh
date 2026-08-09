#!/usr/bin/env bash
# =============================================================================
#  Freeze the devnet after an execution block becomes canonical.
#
#    scripts/freeze-at-block.sh 1000    # absolute height
#    scripts/freeze-at-block.sh +100    # 100 blocks after the current head
#    STOP_WAIT_TIMEOUT=0 scripts/freeze-at-block.sh 1000   # no timeout
#
#  "Freeze" deliberately does NOT mean `docker compose down`: replay needs
#  reth's RPC/database, rbuilder, and the local relay to remain available.
#  Once the target is observed this script stops only:
#
#    * lighthouse-vc  -- prevents the next canonical block proposal
#    * txgen           -- closes the bounded order-flow generation window
#
#  `make resume` starts those two services again.
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=scripts/lib/envfile.sh
. "$(dirname "$0")/lib/envfile.sh"

TARGET_SPEC="${1:-}"
TARGET_BLOCK=""
RELATIVE_BLOCKS=""
WAIT_TIMEOUT="${STOP_WAIT_TIMEOUT:-7200}"
POLL_SECONDS="${STOP_POLL_SECONDS:-0.25}"
SERVICE_TIMEOUT="${STOP_SERVICE_TIMEOUT:-3}"
RETH_PORT="${PORT_RETH_HTTP:-$(env_get PORT_RETH_HTTP 8545)}"
RETH_RPC_URL="${RETH_RPC_URL:-http://127.0.0.1:${RETH_PORT}}"

die() {
  echo "freeze-at-block: $*" >&2
  exit 2
}

case "${TARGET_SPEC}" in
  +*)
    RELATIVE_BLOCKS="${TARGET_SPEC#+}"
    case "${RELATIVE_BLOCKS}" in
      ''|*[!0-9]*) die "relative target must look like +100: ${TARGET_SPEC}" ;;
    esac
    [ "${RELATIVE_BLOCKS}" -gt 0 ] 2>/dev/null \
      || die "relative block count must be greater than zero"
    ;;
  *)
    case "${TARGET_SPEC}" in
      ''|*[!0-9]*) die "target must be a positive integer or +N: ${TARGET_SPEC:-<missing>}" ;;
    esac
    [ "${TARGET_SPEC}" -gt 0 ] 2>/dev/null || die "target must be greater than zero"
    TARGET_BLOCK="${TARGET_SPEC}"
    ;;
esac
case "${WAIT_TIMEOUT}" in
  ''|*[!0-9]*) die "STOP_WAIT_TIMEOUT must be a non-negative integer number of seconds" ;;
esac
case "${SERVICE_TIMEOUT}" in
  ''|*[!0-9]*) die "STOP_SERVICE_TIMEOUT must be a non-negative integer number of seconds" ;;
esac
case "${POLL_SECONDS}" in
  ''|*[!0-9.]*) die "STOP_POLL_SECONDS must be a positive number" ;;
esac
awk "BEGIN { exit !(${POLL_SECONDS} > 0) }" 2>/dev/null \
  || die "STOP_POLL_SECONDS must be greater than zero"

for tool in curl jq docker awk; do
  command -v "${tool}" >/dev/null 2>&1 || die "${tool} is required"
done
docker compose version >/dev/null 2>&1 || die "docker compose v2 is required"

TXGEN_SETTING="${TXGEN_ENABLED:-$(env_get TXGEN_ENABLED true)}"
case "${TXGEN_SETTING}" in
  1|true|TRUE|yes|YES|on|ON) ;;
  *) die "TXGEN_ENABLED=${TXGEN_SETTING} does not generate the order data required for a bounded run" ;;
esac

if [ -z "$(docker compose ps -q reth 2>/dev/null)" ]; then
  die "reth is not running; start the devnet with 'make up' first"
fi

require_producers() {
  local service
  for service in lighthouse-vc txgen; do
    if [ -z "$(docker compose ps -q "${service}" 2>/dev/null)" ]; then
      die "${service} is not running; use 'make resume' before waiting for a target"
    fi
  done
}
require_producers

read_height() {
  local result digits
  result="$(curl -fsS --max-time 3 -X POST \
    -H 'content-type: application/json' \
    --data '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}' \
    "${RETH_RPC_URL}" 2>/dev/null \
    | jq -er '.result | select(type == "string" and startswith("0x"))' 2>/dev/null)" \
    || return 1
  digits="${result#0x}"
  [ -n "${digits}" ] || digits=0
  printf '%s' "$((16#${digits}))"
}

STARTED_AT="$(date +%s)"
LAST_REPORT_AT=0
LAST_REPORTED_HEIGHT=-1
CURRENT=""

trap 'echo; echo "freeze-at-block: interrupted; the devnet was left running" >&2; exit 130' INT TERM

echo "=============================================================="
echo " bounded devnet run"
if [ -n "${RELATIVE_BLOCKS}" ]; then
  echo "   additional blocks : ${RELATIVE_BLOCKS}"
else
  echo "   target block      : ${TARGET_BLOCK}"
fi
echo "   reth RPC     : ${RETH_RPC_URL}"
if [ "${WAIT_TIMEOUT}" = "0" ]; then
  echo "   timeout      : none"
else
  echo "   timeout      : ${WAIT_TIMEOUT}s"
fi
echo "=============================================================="

while :; do
  NOW="$(date +%s)"
  if [ "${WAIT_TIMEOUT}" -gt 0 ] && [ $((NOW - STARTED_AT)) -ge "${WAIT_TIMEOUT}" ]; then
    echo "freeze-at-block: timed out waiting for ${TARGET_BLOCK:-${TARGET_SPEC}}; nothing was stopped" >&2
    echo "  current head: ${CURRENT:-unavailable}" >&2
    echo "  inspect: make status" >&2
    exit 1
  fi

  if ! CURRENT="$(read_height)"; then
    if [ $((NOW - LAST_REPORT_AT)) -ge 10 ]; then
      echo "  waiting for reth RPC ..."
      LAST_REPORT_AT="${NOW}"
    fi
    sleep "${POLL_SECONDS}"
    continue
  fi

  if [ -z "${TARGET_BLOCK}" ]; then
    TARGET_BLOCK=$((CURRENT + RELATIVE_BLOCKS))
    echo "  starting head ${CURRENT}; resolved target ${TARGET_BLOCK}"
  fi

  if [ "${LAST_REPORTED_HEIGHT}" -lt 0 ] && [ "${CURRENT}" -gt "${TARGET_BLOCK}" ]; then
    echo "freeze-at-block: target ${TARGET_BLOCK} has already passed (head ${CURRENT}); nothing was stopped" >&2
    echo "  choose a target above ${CURRENT}, use '+N' for a relative run," >&2
    echo "  or run 'make clean' for a fresh chain" >&2
    exit 1
  fi

  if [ "${CURRENT}" -ge "${TARGET_BLOCK}" ]; then
    break
  fi

  if [ $((NOW - LAST_REPORT_AT)) -ge 30 ] || [ "${LAST_REPORTED_HEIGHT}" -lt 0 ]; then
    require_producers
    echo "  head ${CURRENT} / target ${TARGET_BLOCK}"
    LAST_REPORT_AT="${NOW}"
    LAST_REPORTED_HEIGHT="${CURRENT}"
  fi
  sleep "${POLL_SECONDS}"
done

echo "  observed canonical block ${CURRENT}; freezing proposals and order flow ..."

# Stop the validator first. With 3-second slots this leaves nearly a full slot
# before another proposal can be signed. Stopping txgen second lets it flush its
# JSONL run footer while all of the replay infrastructure remains online.
docker compose stop -t "${SERVICE_TIMEOUT}" lighthouse-vc
docker compose stop -t "${SERVICE_TIMEOUT}" txgen

sleep "${POLL_SECONDS}"
FINAL_HEIGHT="$(read_height || printf '%s' "${CURRENT}")"
ORDER_COUNT="$(docker compose exec -T rbuilder \
  sh -c 'cat /experiments/workload/*.jsonl 2>/dev/null' 2>/dev/null \
  | jq -s -r --argjson target "${TARGET_BLOCK}" \
      '[.[] | select((.kind == "tx" or .kind == "bundle") and .target_block == $target)] | length' \
      2>/dev/null || printf '0')"

echo
echo "=============================================================="
echo " frozen"
echo "   requested block : ${TARGET_BLOCK}"
echo "   final head      : ${FINAL_HEIGHT}"
echo "   target orders   : ${ORDER_COUNT}"
echo "   stopped         : lighthouse-vc, txgen"
echo "   kept online     : reth, rbuilder, relay"
echo "=============================================================="

if [ "${FINAL_HEIGHT}" -gt "${TARGET_BLOCK}" ]; then
  echo "WARNING: block ${FINAL_HEIGHT} landed during shutdown; block ${TARGET_BLOCK}"
  echo "         remains canonical and can still be replayed."
fi
if [ "${ORDER_COUNT}" -eq 0 ] 2>/dev/null; then
  echo "WARNING: no recorded transactions or bundles target block ${TARGET_BLOCK}."
  echo "         Run 'make candidates' and replay a listed block instead."
fi

echo
echo "Next:"
echo "  make candidates"
echo "  make backtest BLOCK=${TARGET_BLOCK}"
echo
echo "Resume block production later with:"
echo "  make resume"
