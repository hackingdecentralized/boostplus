#!/bin/bash
# =============================================================================
#  One-shot devnet initialisation.
#  Runs inside ethpandaops/ethereum-genesis-generator, which already ships
#  eth-genesis-state-generator, eth2-val-tools, geth-hdwallet, jq, yq, envsubst.
#
#  Produces, on the `devnet-shared` volume (mounted at /data, seen as /shared
#  by every other service):
#
#    /shared/genesis.json                     EL genesis  (reth + rbuilder)
#    /shared/jwt.hex                          Engine API JWT (reth + lighthouse)
#    /shared/metadata/config.yaml             CL config    (lighthouse --testnet-dir)
#    /shared/metadata/genesis.ssz             CL genesis state
#    /shared/metadata/deposit_contract_block.txt
#    /shared/metadata/genesis_validators_root.txt
#    /shared/metadata/devnet.env              key/value facts for other services
#    /shared/validator-keys/{keys,secrets}    Lighthouse VC keystores
#
#  Idempotent: if genesis already exists with the requested slot duration,
#  nothing is regenerated, so `docker compose up` can be run repeatedly without
#  destroying the chain. An immutable-config mismatch fails with instructions;
#  use `make clean` to start over.
# =============================================================================
set -euo pipefail

log() { echo "[init-devnet] $*"; }
die() { echo "[init-devnet] FATAL: $*" >&2; exit 1; }

DATA_DIR=/data
META_DIR="${DATA_DIR}/metadata"
KEYS_DIR="${DATA_DIR}/validator-keys"
LOG_DIR=/logs

mkdir -p "${DATA_DIR}" "${LOG_DIR}"

# -----------------------------------------------------------------------------
# 0. Fast path: chain already initialised.
# -----------------------------------------------------------------------------
if [ -f "${META_DIR}/genesis.ssz" ] && [ -f "${DATA_DIR}/genesis.json" ] \
   && [ -d "${KEYS_DIR}/keys" ] && [ -f "${META_DIR}/devnet.env" ]; then
  REQUESTED_SLOT_MS="${DEVNET_SLOT_DURATION_MS:-3000}"
  STORED_SLOT_MS="$(awk -F= '$1 == "SLOT_DURATION_MS" { print $2; exit }' "${META_DIR}/devnet.env")"
  [ -n "${STORED_SLOT_MS}" ] \
    || die "existing devnet metadata has no SLOT_DURATION_MS;" \
           "run 'make clean' to regenerate it"
  if [ "${STORED_SLOT_MS}" != "${REQUESTED_SLOT_MS}" ]; then
    die "existing genesis uses ${STORED_SLOT_MS}ms slots, but configuration requests ${REQUESTED_SLOT_MS}ms." \
        "Slot duration is fixed at genesis; preserve any experiment output," \
        "then run 'make clean' and start again"
  fi
  log "existing devnet detected, skipping generation"
  log "  slot duration: ${STORED_SLOT_MS}ms"
  log "  genesis time : $(grep '^CL_GENESIS_TIMESTAMP=' "${META_DIR}/devnet.env" | cut -d= -f2)"
  log "  gvr          : $(cat "${META_DIR}/genesis_validators_root.txt")"
  # Directories that live on other volumes still need to exist.
  mkdir -p "${DATA_DIR}/rbuilder/traces" "${DATA_DIR}/rbuilder/mempool-data"
  chmod -R a+rX "${DATA_DIR}" 2>/dev/null || true
  exit 0
fi

log "no existing devnet found - generating a fresh chain"

# -----------------------------------------------------------------------------
# 0b. Normalise the validator mnemonic.
#
# configs/genesis/cl/mnemonics.yaml already wraps the value in quotes:
#     - mnemonic: "${EL_AND_CL_MNEMONIC}"
# so a value that arrives ALREADY quoted is substituted verbatim and produces
#     - mnemonic: ""sleep moment ... pudding""
# which is not valid YAML. The generator then dies with the unhelpful
#     failed to load validators from mnemonics file: yaml: did not find expected key
# and leaves /shared/metadata half-written (no genesis.ssz, no devnet.env).
#
# docker compose strips quotes when it parses .env, but a value exported
# directly into the shell that runs `make up` is passed through untouched, so
# the quotes can still arrive here. Strip one surrounding layer either way, and
# fail early with a clear message if the result is not a 24-word mnemonic.
# -----------------------------------------------------------------------------
DEVNET_VALIDATOR_MNEMONIC="${DEVNET_VALIDATOR_MNEMONIC#\"}"
DEVNET_VALIDATOR_MNEMONIC="${DEVNET_VALIDATOR_MNEMONIC%\"}"
DEVNET_VALIDATOR_MNEMONIC="${DEVNET_VALIDATOR_MNEMONIC#\'}"
DEVNET_VALIDATOR_MNEMONIC="${DEVNET_VALIDATOR_MNEMONIC%\'}"
export DEVNET_VALIDATOR_MNEMONIC

case "${DEVNET_VALIDATOR_MNEMONIC}" in
  *[\"\']*)
    die "DEVNET_VALIDATOR_MNEMONIC still contains a quote character after" \
        "stripping the outer layer. Set it in .env as a plain 24-word phrase," \
        "e.g. DEVNET_VALIDATOR_MNEMONIC=\"word1 word2 ... word24\"" ;;
esac

MNEMONIC_WORDS="$(printf '%s' "${DEVNET_VALIDATOR_MNEMONIC}" | wc -w | tr -d ' ')"
[ "${MNEMONIC_WORDS}" = "24" ] \
  || die "DEVNET_VALIDATOR_MNEMONIC has ${MNEMONIC_WORDS} words, expected 24." \
         "Genesis generation would fail later with a confusing YAML error"
log "validator mnemonic: ${MNEMONIC_WORDS} words, unquoted - ok"

# -----------------------------------------------------------------------------
# 1. Engine API JWT. Fixed value so runs are reproducible and debuggable.
#    TEST-ONLY SECRET.
# -----------------------------------------------------------------------------
JWT_RAW="${DEVNET_JWT_SECRET:-0x2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a}"
mkdir -p "${DATA_DIR}/jwt"
printf '%s' "${JWT_RAW}" > "${DATA_DIR}/jwt/jwtsecret"
printf '%s' "${JWT_RAW}" > "${DATA_DIR}/jwt.hex"
chmod 0644 "${DATA_DIR}/jwt/jwtsecret" "${DATA_DIR}/jwt.hex"
log "wrote engine JWT to /shared/jwt.hex"

# -----------------------------------------------------------------------------
# 2. Genesis timestamp. MIN_GENESIS_TIME = now, CL genesis = now + delay.
# -----------------------------------------------------------------------------
export DEVNET_GENESIS_TIMESTAMP="${DEVNET_GENESIS_TIMESTAMP:-$(date +%s)}"
GENESIS_DELAY="${DEVNET_GENESIS_DELAY:-30}"
CL_GENESIS_TIMESTAMP=$(( DEVNET_GENESIS_TIMESTAMP + GENESIS_DELAY ))
log "MIN_GENESIS_TIME=${DEVNET_GENESIS_TIMESTAMP} GENESIS_DELAY=${GENESIS_DELAY} -> CL genesis at ${CL_GENESIS_TIMESTAMP}"

# -----------------------------------------------------------------------------
# 3. Generate EL genesis.json, CL config.yaml and CL genesis.ssz.
#    The generator sources /defaults/defaults.env then /config/values.env.
# -----------------------------------------------------------------------------
log "running ethereum-genesis-generator ..."
/work/entrypoint.sh all 2>&1 | tee -a "${LOG_DIR}/devnet-init.log"

[ -f "${META_DIR}/genesis.json" ]  || die "generator did not produce metadata/genesis.json"
[ -f "${META_DIR}/genesis.ssz" ]   || die "generator did not produce metadata/genesis.ssz"
[ -f "${META_DIR}/config.yaml" ]   || die "generator did not produce metadata/config.yaml"
[ -f "${META_DIR}/deposit_contract_block.txt" ] || die "generator did not produce deposit_contract_block.txt"

# rbuilder's TOML and reth's --chain both point at /shared/genesis.json.
cp "${META_DIR}/genesis.json" "${DATA_DIR}/genesis.json"
log "EL genesis copied to /shared/genesis.json"

# -----------------------------------------------------------------------------
# 4. Validator keystores for the Lighthouse validator client.
#    --insecure uses a weak KDF: acceptable (and much faster) for a throwaway
#    local chain, never acceptable anywhere else.
# -----------------------------------------------------------------------------
VALIDATOR_COUNT="${DEVNET_VALIDATOR_COUNT:-64}"
log "generating ${VALIDATOR_COUNT} validator keystores (insecure KDF, test-only) ..."
rm -rf "${KEYS_DIR}"
eth2-val-tools keystores \
  --insecure \
  --prysm-pass "local-test-only" \
  --out-loc "${KEYS_DIR}" \
  --source-mnemonic "${DEVNET_VALIDATOR_MNEMONIC}" \
  --source-min 0 \
  --source-max "${VALIDATOR_COUNT}" 2>&1 | tee -a "${LOG_DIR}/devnet-init.log"

[ -d "${KEYS_DIR}/keys" ]    || die "eth2-val-tools produced no keys/ directory"
[ -d "${KEYS_DIR}/secrets" ] || die "eth2-val-tools produced no secrets/ directory"
KEY_COUNT=$(find "${KEYS_DIR}/keys" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')
[ "${KEY_COUNT}" = "${VALIDATOR_COUNT}" ] \
  || die "expected ${VALIDATOR_COUNT} keystores, found ${KEY_COUNT}"
log "generated ${KEY_COUNT} keystores"

# -----------------------------------------------------------------------------
# 5. Facts other services need at start-up (relay fork versions, mev-boost
#    genesis time, smoke tests, replay tooling).
# -----------------------------------------------------------------------------
GVR=$(cat "${META_DIR}/genesis_validators_root.txt")
read_cfg() { grep -E "^${1}:" "${META_DIR}/config.yaml" | head -1 | awk '{print $2}' | tr -d "'\"" ; }

cat > "${META_DIR}/devnet.env" <<EOF
# Generated by scripts/init-devnet.sh - do not edit by hand.
# Sourced by the relay and mev-boost entrypoints and by the smoke tests.
CHAIN_ID=$(jq -r '.config.chainId' "${DATA_DIR}/genesis.json")
MIN_GENESIS_TIMESTAMP=${DEVNET_GENESIS_TIMESTAMP}
GENESIS_DELAY=${GENESIS_DELAY}
CL_GENESIS_TIMESTAMP=${CL_GENESIS_TIMESTAMP}
SLOT_DURATION_MS=${DEVNET_SLOT_DURATION_MS:-3000}
SECONDS_PER_SLOT=$(( ${DEVNET_SLOT_DURATION_MS:-3000} / 1000 ))
GENESIS_VALIDATORS_ROOT=${GVR}
GENESIS_FORK_VERSION=$(read_cfg GENESIS_FORK_VERSION)
BELLATRIX_FORK_VERSION=$(read_cfg BELLATRIX_FORK_VERSION)
CAPELLA_FORK_VERSION=$(read_cfg CAPELLA_FORK_VERSION)
DENEB_FORK_VERSION=$(read_cfg DENEB_FORK_VERSION)
ELECTRA_FORK_VERSION=$(read_cfg ELECTRA_FORK_VERSION)
FULU_FORK_VERSION=$(read_cfg FULU_FORK_VERSION)
VALIDATOR_COUNT=${VALIDATOR_COUNT}
VALIDATOR_FEE_RECIPIENT=${VALIDATOR_FEE_RECIPIENT:-0x000000000000000000000000000000000000F33D}
RBUILDER_COINBASE_ADDRESS=${RBUILDER_COINBASE_ADDRESS:-0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266}
EOF
chmod 0644 "${META_DIR}/devnet.env"

# -----------------------------------------------------------------------------
# 6. Directories used by other containers.
# -----------------------------------------------------------------------------
mkdir -p "${DATA_DIR}/reth" "${DATA_DIR}/rbuilder/traces" "${DATA_DIR}/rbuilder/mempool-data"
chmod -R a+rX "${DATA_DIR}" 2>/dev/null || true
chmod -R a+rwX "${DATA_DIR}/rbuilder" 2>/dev/null || true

log "=============================================================="
log " devnet initialised"
log "   chain id                : $(jq -r '.config.chainId' "${DATA_DIR}/genesis.json")"
log "   EL forks at genesis     : shanghai=$(jq -r '.config.shanghaiTime' "${DATA_DIR}/genesis.json") cancun=$(jq -r '.config.cancunTime' "${DATA_DIR}/genesis.json") prague=$(jq -r '.config.pragueTime' "${DATA_DIR}/genesis.json") osaka=$(jq -r '.config.osakaTime // "unscheduled"' "${DATA_DIR}/genesis.json")"
log "   CL genesis time         : ${CL_GENESIS_TIMESTAMP}"
log "   genesis_validators_root : ${GVR}"
log "   validators              : ${VALIDATOR_COUNT}"
log "=============================================================="
