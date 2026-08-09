#!/usr/bin/env bash
# =============================================================================
#  Pre-flight check. Run this BEFORE `make up`.
#
#    scripts/preflight.sh
#
#  The first build takes 10-30 minutes. Everything below is something that
#  would otherwise fail partway through that, or after it, and every check is
#  cheap. Exits non-zero if anything would actually stop you.
#
#    FAIL  will stop the build or the devnet
#    WARN  will probably still work, but is worth knowing
# =============================================================================
set -uo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=scripts/lib/envfile.sh
. "$(dirname "$0")/lib/envfile.sh"

RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; BOLD=$'\033[1m'; RESET=$'\033[0m'
[ -t 1 ] || { RED=""; GREEN=""; YELLOW=""; BOLD=""; RESET=""; }

FAILED=0; WARNED=0
ok()   { printf '  %sPASS%s  %s\n' "${GREEN}" "${RESET}" "$1"; }
fail() { FAILED=$((FAILED+1)); printf '  %sFAIL%s  %s\n' "${RED}" "${RESET}" "$1"; }
warn() { WARNED=$((WARNED+1)); printf '  %sWARN%s  %s\n' "${YELLOW}" "${RESET}" "$1"; }
hint() { printf '        %s\n' "$1"; }

# version_ge A B  ->  true when A >= B
version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }

echo "${BOLD}pre-flight check${RESET}"
echo

# -----------------------------------------------------------------------------
echo "${BOLD}host tools${RESET}"
# -----------------------------------------------------------------------------
for t in docker make bash curl jq; do
  if command -v "$t" >/dev/null 2>&1; then
    ok "$t found"
  else
    fail "$t not found"
    [ "$t" = "jq" ] && hint "brew install jq   |   apt-get install jq"
  fi
done

# -----------------------------------------------------------------------------
echo
echo "${BOLD}docker${RESET}"
# -----------------------------------------------------------------------------
if ! docker info >/dev/null 2>&1; then
  fail "the Docker daemon is not reachable"
  hint "start Docker Desktop, or: sudo systemctl start docker"
  echo
  echo "Nothing else can be checked until the daemon is up."
  exit 1
fi
ok "daemon reachable"

DOCKER_V="$(docker info --format '{{.ServerVersion}}' 2>/dev/null)"
if version_ge "${DOCKER_V%%-*}" "24.0.0"; then
  ok "engine ${DOCKER_V} (>= 24)"
else
  fail "engine ${DOCKER_V} is older than 24"
fi

COMPOSE_V="$(docker compose version --short 2>/dev/null)"
if [ -z "${COMPOSE_V}" ]; then
  fail "docker compose v2 not available"
  hint "'docker-compose' (v1, with a hyphen) will not work: this project uses"
  hint "depends_on conditions and BuildKit cache mounts that v1 does not support"
elif version_ge "${COMPOSE_V%%-*}" "2.20.0"; then
  ok "compose ${COMPOSE_V} (>= 2.20)"
else
  fail "compose ${COMPOSE_V} is older than 2.20"
  hint "needed for depends_on: condition: service_completed_successfully"
fi

if docker buildx version >/dev/null 2>&1; then
  ok "buildx / BuildKit present"
else
  fail "buildx not present; the rbuilder image uses BuildKit cache mounts"
fi

ARCH="$(docker info --format '{{.Architecture}}' 2>/dev/null)"
case "${ARCH}" in
  x86_64|amd64|aarch64|arm64) ok "architecture ${ARCH}" ;;
  *) fail "architecture ${ARCH} — the pinned images publish only amd64 and arm64" ;;
esac

# -----------------------------------------------------------------------------
echo
echo "${BOLD}resources${RESET}"
# -----------------------------------------------------------------------------
NCPU="$(docker info --format '{{.NCPU}}' 2>/dev/null)"
if [ "${NCPU:-0}" -ge 8 ] 2>/dev/null; then
  ok "${NCPU} CPUs available to Docker"
elif [ "${NCPU:-0}" -ge 4 ] 2>/dev/null; then
  warn "${NCPU} CPUs available to Docker — the build will be slow but will work"
else
  warn "${NCPU:-?} CPUs available to Docker — expect a very slow first build"
fi

MEM_BYTES="$(docker info --format '{{.MemTotal}}' 2>/dev/null)"
MEM_GIB="$(awk "BEGIN{printf \"%.1f\", ${MEM_BYTES:-0}/1073741824}")"
# Observed: the full rbuilder + reth build completes with 7.65 GiB on arm64.
# Below ~6 GiB the Rust link step is the thing that gets OOM-killed.
if awk "BEGIN{exit !(${MEM_GIB} >= 12)}"; then
  ok "${MEM_GIB} GiB RAM available to Docker"
elif awk "BEGIN{exit !(${MEM_GIB} >= 7)}"; then
  ok "${MEM_GIB} GiB RAM available to Docker (a full build has been observed to complete at 7.6 GiB)"
elif awk "BEGIN{exit !(${MEM_GIB} >= 5)}"; then
  warn "${MEM_GIB} GiB RAM available to Docker — the Rust link step may be OOM-killed"
  hint "Docker Desktop: Settings -> Resources -> Memory, raise to 8 GiB or more"
  hint "or add CARGO_BUILD_JOBS=2 to the builder stage of Dockerfile.rbuilder"
else
  fail "${MEM_GIB} GiB RAM available to Docker — too little to compile rbuilder"
  hint "Docker Desktop: Settings -> Resources -> Memory, raise to 8 GiB or more"
fi

DISK_AVAIL_G="$(docker run --rm alpine:3.21 sh -c \
  'df -BG / 2>/dev/null | awk "NR==2{gsub(/G/,\"\",\$4); print \$4}"' 2>/dev/null)"
if [ -n "${DISK_AVAIL_G}" ] && [ "${DISK_AVAIL_G}" -ge 40 ] 2>/dev/null; then
  ok "${DISK_AVAIL_G} GB free on Docker's filesystem"
elif [ -n "${DISK_AVAIL_G}" ] && [ "${DISK_AVAIL_G}" -ge 20 ] 2>/dev/null; then
  warn "${DISK_AVAIL_G} GB free on Docker's filesystem — 40 GB is recommended"
  hint "reclaim with: docker system prune -a --volumes   (destroys other projects' data too)"
elif [ -n "${DISK_AVAIL_G}" ]; then
  fail "${DISK_AVAIL_G} GB free on Docker's filesystem — the build needs ~40 GB"
else
  warn "could not determine free disk space"
fi

# -----------------------------------------------------------------------------
echo
echo "${BOLD}host ports (all published on 127.0.0.1 only)${RESET}"
# -----------------------------------------------------------------------------
PORTS="${PORT_RETH_HTTP:-8545}:reth-http ${PORT_RETH_WS:-8546}:reth-ws \
${PORT_RETH_METRICS:-9001}:reth-metrics ${PORT_LIGHTHOUSE_BN_HTTP:-5052}:beacon-http \
${PORT_LIGHTHOUSE_BN_METRICS:-5054}:beacon-metrics ${PORT_LIGHTHOUSE_VC_METRICS:-5064}:vc-metrics \
${PORT_RELAY_API:-9062}:relay-api ${PORT_RELAY_HOUSEKEEPER:-9064}:relay-housekeeper \
${PORT_MEV_BOOST:-18550}:mev-boost ${PORT_RBUILDER_RPC:-8645}:rbuilder-rpc \
${PORT_RBUILDER_TELEMETRY:-6060}:rbuilder-telemetry \
${PORT_RBUILDER_TELEMETRY_REDACTED:-6070}:rbuilder-redacted \
${PORT_ORDERFLOW_SHIM:-8646}:orderflow-shim ${PORT_POSTGRES:-5432}:postgres \
${PORT_REDIS:-6379}:redis"

BUSY=""
for entry in ${PORTS}; do
  p="${entry%%:*}"; name="${entry##*:}"
  if (exec 3<>"/dev/tcp/127.0.0.1/${p}") 2>/dev/null; then
    exec 3<&- 2>/dev/null || true
    BUSY="${BUSY} ${p}(${name})"
  fi
done
if [ -z "${BUSY}" ]; then
  ok "all 15 published ports are free"
else
  fail "already in use:${BUSY}"
  hint "postgres (5432) and redis (6379) are the usual culprits on a dev machine"
  hint "either stop the other service, or override in .env, e.g. PORT_POSTGRES=15432"
fi

# -----------------------------------------------------------------------------
echo
echo "${BOLD}workspace${RESET}"
# -----------------------------------------------------------------------------
if docker volume ls --format '{{.Name}}' 2>/dev/null | grep -q '^boostplus-devnet'; then
  warn "an existing devnet is already present; 'make up' resumes it rather than"
  hint "starting fresh. Use 'make clean' first if you want a new genesis."
else
  ok "no existing devnet — 'make up' will create a fresh chain"
fi

if [ -f docker-compose.yml ] && [ -f Dockerfile.rbuilder ] && [ -d local-backtest ]; then
  ok "repository looks complete"
else
  fail "run this from the repository root"
fi

# -----------------------------------------------------------------------------
echo
echo "=============================================================="
if [ "${FAILED}" -gt 0 ]; then
  printf ' %sFAILED: %d%s   warnings: %d\n' "${RED}" "${FAILED}" "${RESET}" "${WARNED}"
  echo " Fix the FAIL lines before running 'make up'."
  echo "=============================================================="
  exit 1
fi
printf ' %sready%s   warnings: %d\n' "${GREEN}" "${RESET}" "${WARNED}"
echo " Next:  make up STOP_AT_BLOCK=100   (first build: 10-30 min)"
echo "=============================================================="
exit 0
