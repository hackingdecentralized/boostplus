#!/bin/bash
# Healthy when reth answers a real JSON-RPC call on the HTTP port AND the IPC
# socket rbuilder needs actually exists.
set -uo pipefail
source /scripts/hc/_http.sh

resp=$(http_post_json 127.0.0.1 8545 / '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}') || exit 1
echo "${resp}" | grep -q '"result"' || exit 1

# rbuilder subscribes to the mempool over this socket; without it the builder
# starts but silently never sees a mempool transaction.
[ -S /shared/reth.ipc ] || exit 1

exit 0
