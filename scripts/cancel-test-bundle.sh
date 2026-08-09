#!/usr/bin/env bash
# Cancel a previously submitted replaceable bundle.
#   scripts/cancel-test-bundle.sh --uuid <UUID> --nonce <N>
# The nonce must be higher than the one used for the bundle being cancelled.
set -euo pipefail
cd "$(dirname "$0")/.."
exec docker compose exec -T txgen python -u /app/send.py cancel "$@"
