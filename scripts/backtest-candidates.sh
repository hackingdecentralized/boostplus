#!/usr/bin/env bash
# =============================================================================
#  Which blocks can actually be replayed?
#
#    scripts/backtest-candidates.sh            # top candidates
#    scripts/backtest-candidates.sh --all      # every block with orders
#    scripts/backtest-candidates.sh --limit 50
#
#  A block is replayable when BOTH are true:
#
#    1. the workload generator recorded orders that targeted it
#       -> otherwise `local-backtest ingest` bails with
#          "no recorded orders target block N. Nothing to replay."
#    2. ideally, the local relay has a delivered-payload record for it
#       -> otherwise the bid trace is synthesised and replay is best-effort
#
#  Use a delivered block from this list for reviewer runs.
# =============================================================================
set -uo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=scripts/lib/envfile.sh
. "$(dirname "$0")/lib/envfile.sh"
RELAY="http://127.0.0.1:${PORT_RELAY_API:-$(env_get PORT_RELAY_API 9062)}"
RETH="http://127.0.0.1:${PORT_RETH_HTTP:-$(env_get PORT_RETH_HTTP 8545)}"
LIMIT=200
SHOW=10

while [ $# -gt 0 ]; do
  case "$1" in
    --all)   SHOW=100000 ;;
    --limit) LIMIT="$2"; shift ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

command -v jq >/dev/null 2>&1 || { echo "jq is required" >&2; exit 2; }

# Distinguish "the devnet was never started" from "started, but no order flow
# yet" — the fixes are completely different and the message should say which.
if [ -z "$(docker compose ps -q 2>/dev/null)" ]; then
  echo "The devnet is not running, so there is nothing to replay yet."
  echo
  echo "  make preflight     # 30s: check Docker, RAM, disk, ports"
  echo "  make up            # first build 10-30 min, then starts the devnet"
  echo "  make smoke-test    # verify it end to end"
  echo "  make candidates    # then come back here"
  exit 0
fi

# Read through rbuilder rather than txgen: bounded runs intentionally stop
# txgen at the target height, while rbuilder remains online and mounts the same
# /experiments volume for replay.
HEAD_HEX="$(curl -fsS --max-time 5 -X POST -H 'content-type: application/json' \
  --data '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}' \
  "${RETH}" 2>/dev/null | jq -r '.result // empty' 2>/dev/null)"
if [ -z "${HEAD_HEX}" ]; then
  echo "Could not read the canonical head from reth at ${RETH}."
  echo "  make status"
  exit 1
fi
if ! [[ "${HEAD_HEX}" =~ ^0x[0-9a-fA-F]+$ ]]; then
  echo "Reth returned an invalid block number: ${HEAD_HEX}" >&2
  exit 1
fi
HEAD_BLOCK=$((HEAD_HEX))

# --- orders per canonical target block, from the workload records ------------
ORDERS_JSON="$(docker compose exec -T rbuilder \
  sh -c 'cat /experiments/workload/*.jsonl 2>/dev/null' 2>/dev/null \
  | jq -s -c --argjson head "${HEAD_BLOCK}" \
             '[ .[]
                | select((.kind=="tx" or .kind=="bundle")
                         and (.target_block <= $head))
                | .target_block ]
              | group_by(.) | map({block: .[0], orders: length})' 2>/dev/null)"

if [ -z "${ORDERS_JSON}" ] || [ "${ORDERS_JSON}" = "[]" ] || [ "${ORDERS_JSON}" = "null" ]; then
  echo "No workload orders recorded yet."
  echo
  echo "  Is the devnet up and producing blocks?"
  echo "    make status"
  echo "    docker compose logs --tail=20 txgen"
  echo
  echo "  The generator waits for reth, rbuilder's RPC and the chain before it"
  echo "  submits anything. Give it a minute after 'make up'."
  exit 0
fi

# --- blocks the relay delivered ----------------------------------------------
DELIVERED_JSON="$(curl -fsS --max-time 10 \
  "${RELAY}/relay/v1/data/bidtraces/proposer_payload_delivered?limit=${LIMIT}" 2>/dev/null \
  | jq -c '[ .[] | {block: (.block_number|tonumber), value: .value, num_tx: .num_tx} ]' 2>/dev/null)"
[ -z "${DELIVERED_JSON}" ] && DELIVERED_JSON="[]"

DELIVERED_COUNT="$(echo "${DELIVERED_JSON}" | jq 'length')"
if [ "${DELIVERED_COUNT}" = "0" ]; then
  echo "WARNING: the relay has delivered no payloads yet, so nothing here was"
  echo "         built by rbuilder. Replays will use a SYNTHETIC bid trace."
  echo "         Check:  make relay-blocks   /   docker compose logs --tail=40 rbuilder"
  echo
fi

echo "Replayable blocks (orders recorded AND, ideally, delivered by the relay)"
echo
printf '%-10s %-9s %-11s %-22s %s\n' BLOCK ORDERS DELIVERED VALUE_ETH SUGGESTED_COMMAND

jq -n -r --argjson o "${ORDERS_JSON}" --argjson d "${DELIVERED_JSON}" --argjson show "${SHOW}" '
  ($d | map({key: (.block|tostring), value: .}) | from_entries) as $dmap
  | $o
  | map(. + {delivered: ($dmap[(.block|tostring)] != null),
             value: ($dmap[(.block|tostring)].value // null)})
  # delivered blocks first, then most order flow, then newest
  | sort_by([(if .delivered then 0 else 1 end), -.orders, -.block])
  | .[:$show][]
  | [ (.block|tostring),
      (.orders|tostring),
      (if .delivered then "yes" else "no" end),
      (if .value then ((.value|tonumber)/1e18|tostring) else "-" end),
      ("make backtest BLOCK=" + (.block|tostring)) ]
  | @tsv' \
| while IFS=$'\t' read -r block orders delivered value cmd; do
    printf '%-10s %-9s %-11s %-22s %s\n' "$block" "$orders" "$delivered" "$value" "$cmd"
  done

echo
echo "DELIVERED=no means the block came from reth's own payload builder, not"
echo "rbuilder. Its bid trace is synthesised, so prefer DELIVERED=yes."
