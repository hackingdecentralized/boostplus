#!/usr/bin/env bash
# Read single values out of .env WITHOUT sourcing it.
#
# `set -a; . ./.env` looks convenient but is wrong here: a shell parses
#     DEVNET_VALIDATOR_MNEMONIC=sleep moment list remain ...
# as "run `moment` with DEVNET_VALIDATOR_MNEMONIC=sleep in its environment",
# and
#     RBUILDER_LIVE_BUILDERS=["mgp-ordering", "mp-ordering"]
# as a glob plus a command. Docker Compose's own .env parser is not a shell and
# handles both fine, so the file is valid — it is only `source` that breaks.
# Sourcing an arbitrary env file also runs whatever is in it.
#
# The host scripts only ever need PORT_* and a couple of scalars, so read those
# by name instead.
#
#   env_get PORT_RELAY_API 9062

env_get() {
  local key="$1" default="${2-}" value=""
  if [ -f .env ]; then
    # last assignment wins, matching how compose resolves duplicates
    value="$(sed -n "s/^[[:space:]]*${key}=//p" .env 2>/dev/null | tail -1)"
    value="${value%%#*}"                    # strip trailing comment
    value="${value%"${value##*[![:space:]]}"}"   # strip trailing whitespace
    value="${value#\"}"; value="${value%\"}"     # strip surrounding "
    value="${value#\'}"; value="${value%\'}"     # strip surrounding '
  fi
  printf '%s' "${value:-${default}}"
}
