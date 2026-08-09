#!/usr/bin/env bash
# Submit one transaction to rbuilder (and, by default, to reth's mempool too).
#
#   scripts/send-test-tx.sh
#   scripts/send-test-tx.sh --value 1000000000000000000 --priority-gwei 50
#   scripts/send-test-tx.sh --endpoint rbuilder
#
# Prints JSON: tx_hash, sender, nonce, target_block, endpoints, responses.
# The submission is also appended to /experiments/workload/manual-*.jsonl so
# `make backtest` can replay it.
set -euo pipefail
cd "$(dirname "$0")/.."

exec docker compose exec -T txgen python -u /app/send.py tx "$@"
