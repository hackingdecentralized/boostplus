#!/usr/bin/env bash
# =============================================================================
#  Build mempool-dumpster-format parquet files from locally recorded orders.
#
#    scripts/gen-mempool-data.sh
#    scripts/gen-mempool-data.sh --from-block 200 --to-block 260
#    scripts/gen-mempool-data.sh --include-bundles
#
#  Output lands in the rbuilder container's
#  backtest_fetch_mempool_data_dir (/shared/rbuilder/mempool-data), laid out as
#      <dir>/transactions/<YYYY-MM-DD>.parquet
#  with the two columns rbuilder's MempoolDumpsterDatasource reads:
#      timestamp : timestamp[ms]
#      rawTx     : binary
#
#  Writing these files is also what keeps the devnet offline: rbuilder only
#  downloads a day file from the public mempool dumpster when it is missing.
#
#  Then replay with the offline fetcher:
#      make fetch BLOCKS="200 260"
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."

exec docker compose exec -T txgen python -u /app/mempool_parquet.py \
  --workload-dir /experiments/workload \
  --out-dir /shared/rbuilder/mempool-data \
  "$@"
