#!/bin/bash
# =============================================================================
#  Continuously decode rbuilder order-flow traces into readable text.
#
#  rbuilder writes one gzip-compressed bincode file per block into
#  orderflow_tracing_store_path, named "<block>-<parent_hash>.bin"
#  (order_flow_tracer_manager.rs: filename_for). The upstream
#  `orderflow-report-decoder` binary is the only thing that can read them, so
#  this loop runs it over every new file and drops the output next to the
#  experiment records.
#
#  IMPORTANT: these traces contain order ids, bundle replacement keys,
#  transaction HASHES and simulation summaries (profit / gas / sim duration).
#  They do NOT contain signed transactions, so they cannot by themselves drive
#  a replay.
# =============================================================================
set -uo pipefail

TRACE_DIR="${TRACE_DIR:-/shared/rbuilder/traces}"
DECODED_DIR="${DECODED_DIR:-/experiments/traces}"
POLL_SECONDS="${POLL_SECONDS:-5}"
# rbuilder caps the .bin files itself (orderflow_tracing_max_blocks), but the
# decoded .txt files are ours to manage. Without a cap they grow without bound
# on a long-running devnet. Keep the newest N, matching rbuilder's own cap.
MAX_DECODED="${MAX_DECODED:-2000}"

mkdir -p "${DECODED_DIR}"

prune_decoded() {
  local count
  count=$(ls -1 "${DECODED_DIR}"/*.txt 2>/dev/null | wc -l | tr -d ' ')
  [ "${count:-0}" -le "${MAX_DECODED}" ] && return 0
  # Oldest-first by mtime; drop the excess.
  ls -1tr "${DECODED_DIR}"/*.txt 2>/dev/null \
    | head -n "$(( count - MAX_DECODED ))" \
    | while read -r stale; do rm -f "${stale}"; done
  echo "[trace-decoder] pruned decoded traces down to ${MAX_DECODED}"
}

echo "[trace-decoder] watching ${TRACE_DIR} -> ${DECODED_DIR} every ${POLL_SECONDS}s"

while true; do
  if [ -d "${TRACE_DIR}" ]; then
    for trace in "${TRACE_DIR}"/*.bin; do
      [ -e "${trace}" ] || continue
      base="$(basename "${trace}" .bin)"
      out="${DECODED_DIR}/${base}.txt"
      [ -f "${out}" ] && continue

      # rbuilder may still be writing the file; only decode once it is stable.
      size_a=$(stat -c %s "${trace}" 2>/dev/null || echo 0)
      sleep 1
      size_b=$(stat -c %s "${trace}" 2>/dev/null || echo 0)
      [ "${size_a}" != "${size_b}" ] && continue
      [ "${size_b}" = "0" ] && continue

      if orderflow-report-decoder "${trace}" > "${out}.partial" 2>"${out}.err"; then
        mv "${out}.partial" "${out}"
        rm -f "${out}.err"
        echo "[trace-decoder] decoded ${base} ($(wc -l < "${out}") lines)"
      else
        echo "[trace-decoder] failed to decode ${base}: $(head -c 400 "${out}.err")" >&2
        rm -f "${out}.partial"
      fi
    done
  fi
  prune_decoded
  sleep "${POLL_SECONDS}"
done
