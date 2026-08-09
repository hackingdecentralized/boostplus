#!/bin/bash
# The validator client has no unauthenticated API, so health is measured on
# the Prometheus endpoint, which only serves once the VC is fully up and has
# loaded its keystores.
set -uo pipefail
source /scripts/hc/_http.sh

resp=$(http_get 127.0.0.1 5064 /metrics) || exit 1
status_line="${resp%%$'\n'*}"
[[ "${status_line}" == *" 200 "* ]] || exit 1

# Lighthouse v8 exposes the number of validators with duties through
# vc_beacon_attester_count. Older releases used
# vc_validators_enabled_count, which no longer exists and made a healthy VC
# appear unhealthy forever. Avoid grep -q in a pipe here: the metrics body is
# large enough for an early-closing reader to SIGPIPE the writer under
# `set -o pipefail`.
grep -E '^vc_beacon_attester_count\{task="current_epoch"\} [1-9][0-9]*$' \
  <<< "${resp}" >/dev/null || exit 1
exit 0
