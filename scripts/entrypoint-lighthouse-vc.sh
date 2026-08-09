#!/usr/bin/env bash
# =============================================================================
#  Lighthouse validator client entrypoint - local devnet
# =============================================================================
#  Why this script exists:
#
#  Lighthouse v8 rejects `--datadir` together with `--validators-dir`:
#      error: the argument '--datadir <DIR>' cannot be used with
#             '--validators-dir <VALIDATORS_DIR>'
#
#  We cannot drop `--datadir` and point `--validators-dir` at the generated
#  keys instead, because the validator client writes `validator_definitions.yml`
#  and `slashing_protection.sqlite` *into* the validators directory, and
#  /shared is mounted read-only here on purpose (the keys are generated once by
#  devnet-init and must not be mutated by a consumer).
#
#  So: keep a writable `--datadir`, and copy the keystores into the directory
#  Lighthouse derives from it (<datadir>/validators). Lighthouse then discovers
#  them on startup and writes its own state alongside. `--secrets-dir` stays on
#  the read-only mount because passwords are only ever read.
#
#  ###########################################################################
#  #  TEST-ONLY VALIDATOR KEYS. NEVER USE THESE ON A PUBLIC NETWORK.         #
#  ###########################################################################
set -euo pipefail

SRC_KEYS="${VC_SRC_KEYS:-/shared/validator-keys/keys}"
VC_DATADIR="${VC_DATADIR:-/vcdata}"
DST_KEYS="${VC_DATADIR}/validators"

log() { echo "[lighthouse-vc-entrypoint] $*"; }

# devnet-init generates the keys; it is a dependency of lighthouse-bn, which is
# a dependency of this service, so they should already be there. Wait anyway
# rather than start with zero validators, which fails silently-ish (the VC runs
# but never proposes).
for _ in $(seq 1 60); do
  [ -d "${SRC_KEYS}" ] && break
  log "waiting for validator keys (${SRC_KEYS}) ..."
  sleep 2
done
if [ ! -d "${SRC_KEYS}" ]; then
  log "ERROR: ${SRC_KEYS} does not exist. Did devnet-init run?"
  exit 1
fi

mkdir -p "${DST_KEYS}"

copied=0
present=0
for keydir in "${SRC_KEYS}"/0x*; do
  [ -d "${keydir}" ] || continue
  pubkey="$(basename "${keydir}")"
  [ -f "${keydir}/voting-keystore.json" ] || continue
  present=$((present + 1))
  if [ ! -f "${DST_KEYS}/${pubkey}/voting-keystore.json" ]; then
    mkdir -p "${DST_KEYS}/${pubkey}"
    cp "${keydir}/voting-keystore.json" "${DST_KEYS}/${pubkey}/voting-keystore.json"
    copied=$((copied + 1))
  fi
done

if [ "${present}" -eq 0 ]; then
  log "ERROR: no voting-keystore.json found under ${SRC_KEYS}"
  exit 1
fi

log "${present} validator keystores (${copied} newly copied into ${DST_KEYS})"
log "exec lighthouse validator_client $*"

exec lighthouse validator_client "$@"
