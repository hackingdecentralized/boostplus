#!/bin/sh
# =============================================================================
#  mev-boost entrypoint.
#
#  mev-boost defaults to `-mainnet`. cli/main.go:setupGenesis() switches to a
#  custom network as soon as the genesis-fork-version flag IsSet, and the flag
#  is wired to the GENESIS_FORK_VERSION environment variable
#  (cli/flags.go: cli.EnvVars("GENESIS_FORK_VERSION")). GENESIS_TIMESTAMP and
#  SLOT_SEC are read the same way.
#
#  Those values only exist once genesis has been generated, hence this wrapper.
#
#  RELAYS is set in docker-compose.yml and points exclusively at the local
#  relay container. No public relay is ever contacted.
# =============================================================================
set -eu

DEVNET_ENV=/shared/metadata/devnet.env
LOG_FILE=/logs/mev-boost.log

echo "[mev-boost] waiting for ${DEVNET_ENV} ..."
i=0
while [ ! -f "${DEVNET_ENV}" ]; do
  i=$((i + 1))
  if [ "${i}" -gt 300 ]; then
    echo "[mev-boost] FATAL: ${DEVNET_ENV} never appeared" >&2
    exit 1
  fi
  sleep 1
done

# shellcheck disable=SC1090
. "${DEVNET_ENV}"

export GENESIS_FORK_VERSION
export GENESIS_TIMESTAMP="${CL_GENESIS_TIMESTAMP}"
export SLOT_SEC="${SECONDS_PER_SLOT}"

echo "[mev-boost] GENESIS_FORK_VERSION=${GENESIS_FORK_VERSION}"
echo "[mev-boost] GENESIS_TIMESTAMP=${GENESIS_TIMESTAMP} (CL genesis)"
echo "[mev-boost] SLOT_SEC=${SLOT_SEC}"
echo "[mev-boost] RELAYS=${RELAYS}"

case "${RELAYS}" in
  *boost-relay.flashbots.net*|*ultrasound.money*|*agnostic-relay.net*|*bloxroute*|*eden-network*|*aestus*|*titanrelay*)
    echo "[mev-boost] FATAL: refusing to start, RELAYS points at a public relay" >&2
    exit 1
    ;;
esac

mkdir -p /logs 2>/dev/null || true

FIFO=/tmp/mev-boost.fifo
rm -f "${FIFO}"
mkfifo "${FIFO}"
tee -a "${LOG_FILE}" < "${FIFO}" &

exec /app/mev-boost "$@" > "${FIFO}" 2>&1
