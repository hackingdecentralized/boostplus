#!/usr/bin/env bash
# Submit one bundle to rbuilder via eth_sendBundle.
#
#   scripts/send-test-bundle.sh
#   scripts/send-test-bundle.sh --txs 3 --reverting
#   scripts/send-test-bundle.sh --replaceable --nonce 1
#   scripts/send-test-bundle.sh --replaceable --uuid <UUID> --nonce 2   # replace
#
# Add MEV=1 to send it as mev_sendBundle through the local adapter instead:
#   MEV=1 scripts/send-test-bundle.sh
#
# Prints JSON: bundle_uuid, tx_hashes, reverting_tx_hashes, target_block.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "${MEV:-0}" = "1" ]; then
  exec docker compose exec -T txgen python -u /app/send.py mev-bundle "$@"
fi
exec docker compose exec -T txgen python -u /app/send.py bundle "$@"
