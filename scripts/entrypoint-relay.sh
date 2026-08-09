#!/bin/sh
# =============================================================================
#  mev-boost-relay entrypoint (api | housekeeper | website).
#
#  mev-boost-relay only knows the fork versions of the public networks. For a
#  private chain it supports NETWORK=custom, which reads every fork version and
#  the genesis validators root from environment variables
#  (common/types.go: NewEthNetworkDetails -> case EthNetworkCustom).
#
#  Those values do not exist until the genesis generator has run, so this
#  wrapper waits for /shared/metadata/devnet.env and exports them.
#
#  Base image is alpine, so /bin/sh + busybox are available; nothing else is
#  assumed.
# =============================================================================
set -eu

ROLE="${1:?usage: entrypoint-relay.sh <api|housekeeper|website>}"
shift || true

DEVNET_ENV=/shared/metadata/devnet.env
LOG_FILE="/logs/relay-${ROLE}.log"

echo "[relay-${ROLE}] waiting for ${DEVNET_ENV} ..."
i=0
while [ ! -f "${DEVNET_ENV}" ]; do
  i=$((i + 1))
  if [ "${i}" -gt 300 ]; then
    echo "[relay-${ROLE}] FATAL: ${DEVNET_ENV} never appeared" >&2
    exit 1
  fi
  sleep 1
done

# shellcheck disable=SC1090
. "${DEVNET_ENV}"

export NETWORK=custom
export GENESIS_FORK_VERSION
export BELLATRIX_FORK_VERSION
export CAPELLA_FORK_VERSION
export DENEB_FORK_VERSION
export ELECTRA_FORK_VERSION
export FULU_FORK_VERSION
export GENESIS_VALIDATORS_ROOT

# The relay reads the slot duration from SEC_PER_SLOT and falls back to the
# mainnet 12s. This devnet runs 3s slots, and with the wrong value the relay
# computes slot start times on a 12s clock: getHeader then arrives with a large
# negative msIntoSlot (e.g. -231938 for slot 29) and the relay answers
#     "no bid found" -> 204
# for every slot, so no builder block can ever be delivered.
# SEC_PER_SLOT is the env var name in the 0.34.5 binary; SECONDS_PER_SLOT there
# is the beacon /eth/v1/config/spec JSON field, not an env var.
export SEC_PER_SLOT="${SECONDS_PER_SLOT}"

echo "[relay-${ROLE}] NETWORK=custom"
echo "[relay-${ROLE}]   GENESIS_FORK_VERSION    = ${GENESIS_FORK_VERSION}"
echo "[relay-${ROLE}]   ELECTRA_FORK_VERSION    = ${ELECTRA_FORK_VERSION}"
echo "[relay-${ROLE}]   GENESIS_VALIDATORS_ROOT = ${GENESIS_VALIDATORS_ROOT}"
echo "[relay-${ROLE}]   SEC_PER_SLOT            = ${SEC_PER_SLOT}"

case "${ROLE}" in
  api|housekeeper|website) : ;;
  *) echo "[relay] FATAL: unknown role '${ROLE}'" >&2; exit 1 ;;
esac

mkdir -p /logs 2>/dev/null || true

# Duplicate output to both the container log and a file on the logs volume,
# while keeping the relay as PID 1 so signals and the exit code propagate.
FIFO="/tmp/relay-${ROLE}.fifo"
rm -f "${FIFO}"
mkfifo "${FIFO}"
tee -a "${LOG_FILE}" < "${FIFO}" &

echo "[relay-${ROLE}] exec /app/mev-boost-relay ${ROLE} $*"
exec /app/mev-boost-relay "${ROLE}" "$@" > "${FIFO}" 2>&1
