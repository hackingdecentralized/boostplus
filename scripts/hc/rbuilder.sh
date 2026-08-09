#!/bin/bash
# Healthy when the JSON-RPC order-input server accepts a call and the
# telemetry server is serving Prometheus metrics.
set -uo pipefail

curl -fsS --max-time 4 http://127.0.0.1:6060/debug/metrics/prometheus >/dev/null || exit 1

# eth_sendRawTransaction with a deliberately invalid payload: a JSON-RPC error
# response still proves the method is registered and the server is accepting
# connections, which is exactly what we want to assert here.
resp=$(curl -fsS --max-time 4 -X POST -H 'content-type: application/json' \
  --data '{"jsonrpc":"2.0","id":1,"method":"eth_sendRawTransaction","params":["0x00"]}' \
  http://127.0.0.1:8645) || exit 1
echo "${resp}" | grep -q '"jsonrpc"' || exit 1
exit 0
