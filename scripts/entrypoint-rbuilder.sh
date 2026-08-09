#!/bin/bash
# =============================================================================
#  rbuilder entrypoint.
#
#  1. waits for the artefacts rbuilder cannot start without
#     (genesis JSON, reth database, reth IPC socket, beacon API, relay API),
#  2. renders configs/rbuilder/*.tmpl with envsubst so the active building
#     algorithms can be chosen from the environment,
#  3. execs `rbuilder run` as PID 1 while tee-ing the log to /logs.
# =============================================================================
set -euo pipefail

log() { echo "[rbuilder-entrypoint] $*"; }
die() { echo "[rbuilder-entrypoint] FATAL: $*" >&2; exit 1; }

CONFIG_TEMPLATE="${RBUILDER_CONFIG_TEMPLATE:-rbuilder.toml.tmpl}"
BACKTEST_TEMPLATE="${RBUILDER_BACKTEST_TEMPLATE:-backtest.toml.tmpl}"
RUNTIME_DIR=/shared/rbuilder
RUNTIME_CONFIG="${RUNTIME_DIR}/rbuilder.runtime.toml"
BACKTEST_CONFIG="${RUNTIME_DIR}/backtest.runtime.toml"
LOG_FILE=/logs/rbuilder.log

mkdir -p "${RUNTIME_DIR}/traces" "${RUNTIME_DIR}/mempool-data" /logs /experiments

# -----------------------------------------------------------------------------
# 1. Wait for dependencies. Compose healthchecks already gate most of this,
#    but the IPC socket in particular appears slightly after reth's RPC does.
# -----------------------------------------------------------------------------
wait_for_file() {
  local path="$1" what="$2" tries=0
  log "waiting for ${what} (${path}) ..."
  until [ -e "${path}" ]; do
    tries=$((tries + 1))
    [ "${tries}" -gt 300 ] && die "${what} never appeared at ${path}"
    sleep 1
  done
  log "  found ${what}"
}

wait_for_http() {
  local url="$1" what="$2" tries=0
  log "waiting for ${what} (${url}) ..."
  until curl -fsS --max-time 3 "${url}" >/dev/null 2>&1; do
    tries=$((tries + 1))
    [ "${tries}" -gt 300 ] && die "${what} never became reachable at ${url}"
    sleep 1
  done
  log "  ${what} is up"
}

wait_for_file /shared/genesis.json          "EL genesis"
wait_for_file /shared/metadata/devnet.env   "devnet metadata"
wait_for_file /shared/reth/db               "reth database directory"
wait_for_file /shared/reth.ipc              "reth IPC socket"
wait_for_http "${RBUILDER_CL_NODE_URL}/eth/v1/node/syncing"          "beacon API"
wait_for_http "${RBUILDER_RELAY_URL}/eth/v1/builder/status"          "local relay"

# shellcheck disable=SC1091
. /shared/metadata/devnet.env
log "chain id ${CHAIN_ID}, slot ${SECONDS_PER_SLOT}s, CL genesis ${CL_GENESIS_TIMESTAMP}"

# -----------------------------------------------------------------------------
# 2. Render the configuration.
# -----------------------------------------------------------------------------
if [ -n "${RBUILDER_MAX_BID_ETH:-}" ]; then
  export RBUILDER_MAX_BID_LINE="max_bid_eth = \"${RBUILDER_MAX_BID_ETH}\""
else
  export RBUILDER_MAX_BID_LINE=""
fi

# Explicit variable list so nothing else in the template is accidentally
# expanded (TOML has no other `$` usage, but being explicit is cheaper than
# debugging a mangled config later).
SUBST_VARS='${RBUILDER_LOG_LEVEL} ${RBUILDER_CL_NODE_URL} ${RBUILDER_EXTRA_DATA} ${RBUILDER_LIVE_BUILDERS} ${RBUILDER_TRACE_MAX_BLOCKS} ${RBUILDER_RELAY_URL} ${RBUILDER_MAX_BID_LINE}'

[ -f "/config/${CONFIG_TEMPLATE}" ]   || die "template /config/${CONFIG_TEMPLATE} not found"
[ -f "/config/${BACKTEST_TEMPLATE}" ] || die "template /config/${BACKTEST_TEMPLATE} not found"

envsubst "${SUBST_VARS}" < "/config/${CONFIG_TEMPLATE}"   > "${RUNTIME_CONFIG}"
envsubst "${SUBST_VARS}" < "/config/${BACKTEST_TEMPLATE}" > "${BACKTEST_CONFIG}"

log "rendered ${RUNTIME_CONFIG} from ${CONFIG_TEMPLATE}"
log "  live_builders = ${RBUILDER_LIVE_BUILDERS}"
log "  relay         = ${RBUILDER_RELAY_URL}"
log "rendered ${BACKTEST_CONFIG} from ${BACKTEST_TEMPLATE}"

# Refuse to run against anything that is not the local relay.
case "${RBUILDER_RELAY_URL}" in
  *boost-relay.flashbots.net*|*ultrasound.money*|*agnostic-relay.net*|*bloxroute*|*aestus*|*titanrelay*|*eden-network*)
    die "refusing to start: RBUILDER_RELAY_URL points at a public relay"
    ;;
esac

# Fail fast on a malformed config rather than after the builder has attached
# to the reth database.
if ! rbuilder config "${RUNTIME_CONFIG}" > /tmp/rbuilder-config-dump.txt 2>&1; then
  cat /tmp/rbuilder-config-dump.txt >&2
  die "rbuilder rejected the rendered configuration"
fi
log "configuration validated"

# -----------------------------------------------------------------------------
# 3. Run.
# -----------------------------------------------------------------------------
FIFO=/tmp/rbuilder.fifo
rm -f "${FIFO}"
mkfifo "${FIFO}"
tee -a "${LOG_FILE}" < "${FIFO}" &

log "exec rbuilder run ${RUNTIME_CONFIG}"
exec rbuilder run "${RUNTIME_CONFIG}" > "${FIFO}" 2>&1
