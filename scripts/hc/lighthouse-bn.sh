#!/bin/bash
# Healthy when the beacon API answers and the node is not in an error state.
# Before genesis Lighthouse still answers /eth/v1/node/syncing, which is what
# we want: dependent services may start, they just will not see slots yet.
set -uo pipefail
source /scripts/hc/_http.sh

resp=$(http_get 127.0.0.1 5052 /eth/v1/node/syncing) || exit 1
echo "${resp}" | head -1 | grep -q ' 200 ' || exit 1
echo "${resp}" | grep -q '"head_slot"' || exit 1
exit 0
