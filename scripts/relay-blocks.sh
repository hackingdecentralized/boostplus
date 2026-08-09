#!/usr/bin/env bash
# =============================================================================
#  Inspect what the LOCAL relay saw and delivered.
#
#    scripts/relay-blocks.sh                 last 20 delivered payloads
#    scripts/relay-blocks.sh --received      last 20 builder submissions
#    scripts/relay-blocks.sh --slot 1234     everything for one slot
#    scripts/relay-blocks.sh --raw           unformatted JSON
#
#  Uses only the relay's standard data API:
#    GET /relay/v1/data/bidtraces/proposer_payload_delivered
#    GET /relay/v1/data/bidtraces/builder_blocks_received
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=scripts/lib/envfile.sh
. "$(dirname "$0")/lib/envfile.sh"
RELAY_PORT="${PORT_RELAY_API:-9062}"
RELAY="http://127.0.0.1:${RELAY_PORT}"

MODE=delivered
SLOT=""
RAW=0
LIMIT=20

while [ $# -gt 0 ]; do
  case "$1" in
    --received)  MODE=received ;;
    --delivered) MODE=delivered ;;
    --slot)      SLOT="$2"; shift ;;
    --limit)     LIMIT="$2"; shift ;;
    --raw)       RAW=1 ;;
    -h|--help)   sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "${MODE}" = "delivered" ]; then
  ENDPOINT="proposer_payload_delivered"
else
  ENDPOINT="builder_blocks_received"
fi

QUERY="limit=${LIMIT}"
[ -n "${SLOT}" ] && QUERY="slot=${SLOT}"

URL="${RELAY}/relay/v1/data/bidtraces/${ENDPOINT}?${QUERY}"
BODY="$(curl -fsS --max-time 10 "${URL}")" || {
  echo "ERROR: could not reach the local relay at ${RELAY}" >&2
  echo "       is it running?  docker compose ps relay-api" >&2
  exit 1
}

if [ "${RAW}" = "1" ] || ! command -v jq >/dev/null 2>&1; then
  echo "${BODY}"
  exit 0
fi

COUNT="$(echo "${BODY}" | jq 'length')"
echo "relay ${MODE}: ${COUNT} record(s)   (${URL})"
echo

if [ "${COUNT}" = "0" ]; then
  echo "  none yet - the relay has no ${MODE} record."
  echo "  If this stays empty, check in order:"
  echo "    docker compose logs --tail=50 rbuilder     # is it submitting?"
  echo "    docker compose logs --tail=50 relay-api    # is it accepting?"
  exit 0
fi

if [ "${MODE}" = "delivered" ]; then
  printf '%-8s %-10s %-14s %-24s %s\n' SLOT BLOCK NUM_TX VALUE_ETH BLOCK_HASH
  echo "${BODY}" | jq -r '
    sort_by(.slot|tonumber) | reverse | .[] |
    [ .slot, .block_number, .num_tx, ((.value|tonumber)/1e18|tostring), .block_hash ]
    | @tsv' | while IFS=$'\t' read -r slot block numtx value hash; do
      printf '%-8s %-10s %-14s %-24s %s\n' "$slot" "$block" "$numtx" "$value" "$hash"
    done
else
  printf '%-8s %-10s %-14s %-24s %-20s %s\n' SLOT BLOCK NUM_TX VALUE_ETH TIMESTAMP_MS BUILDER_PUBKEY
  echo "${BODY}" | jq -r '
    sort_by(.slot|tonumber) | reverse | .[] |
    [ .slot, .block_number, .num_tx, ((.value|tonumber)/1e18|tostring),
      .timestamp_ms, (.builder_pubkey[0:18] + "...") ]
    | @tsv' | while IFS=$'\t' read -r slot block numtx value ts pubkey; do
      printf '%-8s %-10s %-14s %-24s %-20s %s\n' "$slot" "$block" "$numtx" "$value" "$ts" "$pubkey"
    done
fi
