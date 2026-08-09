#!/usr/bin/env bash
# =============================================================================
#  Offline stand-in for `backtest-fetch fetch`.
#
#    scripts/fetch-blocks.sh <block-number>
#    scripts/fetch-blocks.sh 200 260 --range
#    scripts/fetch-blocks.sh 200 260 --range --ignore-errors
#
#  Same pipeline as rbuilder's own backtest-fetch, with two substitutions:
#    * mempool orders come from MempoolDumpsterDatasource (rbuilder's own code)
#      reading the parquet files scripts/gen-mempool-data.sh produced;
#    * the bid trace comes from the LOCAL relay's data API instead of the
#      hardcoded public relay list.
#
#  Stock backtest-fetch cannot be pointed at the local relay because its relay
#  list is compiled in and not exposed through its CLI or configuration.
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."

if [ $# -eq 0 ]; then
  echo "usage: scripts/fetch-blocks.sh <BLOCK>... [--range] [--ignore-errors]" >&2
  exit 2
fi

exec docker compose exec -T rbuilder \
  local-backtest fetch \
    --config /shared/rbuilder/backtest.runtime.toml \
    --eth-rpc-url http://reth:8545 \
    --relay-url http://relay-api:9062 \
    "$@"
