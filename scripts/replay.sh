#!/usr/bin/env bash
# =============================================================================
#  Local replay / backtest of a block produced on this devnet.
#
#    scripts/replay.sh <BLOCK> [--cutoff-ms N] [--builders "a b"] [--all-orders]
#
#  Two steps, both inside the rbuilder container:
#
#    1. local-backtest ingest
#         reads the landed block from the local reth node, the bid trace from
#         the LOCAL relay data API, and the workload generator's recorded
#         orders (raw signed transactions + full bundle bodies), then writes
#         them into rbuilder's own backtest sqlite store.
#
#    2. backtest-build-block                      <- stock rbuilder binary
#         loads the parent state from the local reth database, rebuilds the
#         block context (timestamp, gas limit, base fee, parent hash, fee
#         recipient) from the stored on-chain block, replays every order that
#         arrived before the cutoff through each configured algorithm and
#         prints value / included orders / gas / failures per algorithm.
#
#  --cutoff-ms is `--block-building-time-ms`: orders whose recorded arrival is
#  later than (bid timestamp - cutoff) are excluded, which is how you vary the
#  amount of order flow the replay is allowed to see.
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."

BLOCK="${1:-}"
if [ -z "${BLOCK}" ]; then
  echo "usage: scripts/replay.sh <BLOCK> [--cutoff-ms N] [--builders \"a b\"] [--all-orders]" >&2
  exit 2
fi
shift

CUTOFF_MS=0
BUILDERS="mgp-ordering mp-ordering parallel default"
ALL_ORDERS=""
SKIP_INGEST=0

while [ $# -gt 0 ]; do
  case "$1" in
    --cutoff-ms)   CUTOFF_MS="$2"; shift ;;
    --builders)    BUILDERS="$2"; shift ;;
    --all-orders)  ALL_ORDERS="--all-orders" ;;
    --skip-ingest) SKIP_INGEST=1 ;;
    -h|--help)     sed -n '2,26p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

BUILDER_FLAGS=""
for b in ${BUILDERS}; do
  BUILDER_FLAGS="${BUILDER_FLAGS} --builders ${b}"
done

CONFIG=/shared/rbuilder/backtest.runtime.toml

echo "=============================================================="
echo " replaying local block ${BLOCK}"
echo "   algorithms : ${BUILDERS}"
echo "   cutoff     : ${CUTOFF_MS} ms before the recorded bid timestamp"
echo "=============================================================="

if [ "${SKIP_INGEST}" = "0" ]; then
  echo
  echo "--- step 1/2: ingest local block into the backtest store ---"
  docker compose exec -T rbuilder \
    local-backtest ingest \
      --config "${CONFIG}" \
      --block "${BLOCK}" \
      --eth-rpc-url http://reth:8545 \
      --relay-url http://relay-api:9062 \
      --orders-dir /experiments/workload \
      ${ALL_ORDERS}
fi

echo
echo "--- step 2/2: replay with rbuilder's own backtest-build-block ---"
RESULT_LOG="$(mktemp -t boostplus-backtest.XXXXXX)"
trap 'rm -f "${RESULT_LOG}"' EXIT
# shellcheck disable=SC2086
docker compose exec -T rbuilder \
  backtest-build-block \
    --config "${CONFIG}" \
    ${BUILDER_FLAGS} \
    --block-building-time-ms "${CUTOFF_MS}" \
    --show-sim \
    --show-orders \
    --show-missing \
    --sim-landed-block \
    "${BLOCK}" 2>&1 | tee "${RESULT_LOG}"

# The upstream CLI can exit zero even when an individual builder reports an
# error. Functional evaluation must fail closed unless every requested builder
# actually produced a block.
MISSING_BUILDERS=""
for b in ${BUILDERS}; do
  if ! grep -Fq "Built block ${BLOCK} with builder: \"${b}\"" "${RESULT_LOG}"; then
    MISSING_BUILDERS="${MISSING_BUILDERS} ${b}"
  fi
done

if [ -n "${MISSING_BUILDERS}" ]; then
  echo >&2
  echo "backtest failed: no built block was produced by:${MISSING_BUILDERS}" >&2
  exit 1
fi
