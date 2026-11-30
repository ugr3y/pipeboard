#!/usr/bin/env bash
# Smoke-test a PipeBoard Docker image in both startup modes. Nothing leaves the machine: the
# providers point at an unreachable local address.
#
#   1. Env-configured: GitHub-only from environment variables. /health reports "running",
#      and the dashboard and static assets are served.
#   2. Setup Mode (no configuration at all): /health reports "setup", / redirects to /setup,
#      and the setup page and static assets are served. Setup is then completed with a
#      dashboard password, and the container is restarted to check that /data/config.json
#      brings it straight back in Running Mode behind Basic Auth.
#   3. Remote Setup Mode (ALLOWED_HOSTS set): a one-time setup token is printed to the logs,
#      and setup requests are rejected without it.
#
# Usage: scripts/smoke-test.sh <image> [platform]
#   platform         e.g. linux/arm64 (runs under QEMU emulation on an amd64 host)
# Environment:
#   EXPECTED_VERSION if set, /health must report exactly this version
#   SMOKE_TIMEOUT    seconds to wait for /health (default 30; 120 under emulation)
#   SMOKE_PORT       host port to bind on 127.0.0.1 (default 8000)
set -euo pipefail

image="${1:?usage: smoke-test.sh <image> [platform]}"
platform="${2:-}"
port="${SMOKE_PORT:-8000}"
base="http://127.0.0.1:${port}"
prefix="pipeboard-smoke-$$"
password="smoke-test-password"
token="smoke-test-token"

platform_args=()
default_timeout=30
if [[ -n "${platform}" ]]; then
  platform_args=(--platform "${platform}")
  default_timeout=120
fi
timeout="${SMOKE_TIMEOUT:-${default_timeout}}"

current=""
cleanup() {
  if [[ -n "${current}" ]]; then
    docker rm -f "${current}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  if [[ -n "${current}" ]]; then
    docker logs "${current}" >&2 || true
  fi
  exit 1
}

# start <name> [docker run args...]: replace the running container with a new one.
start() {
  local name="$1"
  shift
  cleanup
  current="${prefix}-${name}"
  docker run -d --name "${current}" ${platform_args[@]+"${platform_args[@]}"} \
    -p "127.0.0.1:${port}:8000" "$@" "${image}" >/dev/null
  wait_healthy
}

wait_healthy() {
  local i
  for ((i = 1; i <= timeout; i++)); do
    if curl -fsS "${base}/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  fail "PipeBoard did not become healthy within ${timeout}s"
}

# check_health <mode> <comma-separated providers>
check_health() {
  local health
  health="$(curl -fsS "${base}/health")"
  EXPECTED_VERSION="${EXPECTED_VERSION:-}" python3 -c '
import json, os, sys
payload = json.loads(sys.argv[1])
assert payload["status"] == "ok", payload
assert payload["mode"] == sys.argv[2], payload
assert payload["providers"] == [p for p in sys.argv[3].split(",") if p], payload
expected = os.environ["EXPECTED_VERSION"]
assert not expected or payload["version"] == expected, (payload["version"], expected)
' "${health}" "$1" "$2" || fail "unexpected /health: ${health}"
  last_health="${health}"
}

# expect <status> [<redirect path>] -- <curl args...>
expect() {
  local want="$1" want_location="" got status location
  shift
  if [[ "$1" != "--" ]]; then
    want_location="$1"
    shift
  fi
  shift
  got="$(curl -sS -o /dev/null -w '%{http_code} %{redirect_url}' "$@")"
  status="${got%% *}"
  # curl resolves the Location against the request URL, including any -u credentials.
  location="$(sed -E 's#^https?://([^/@]*@)?[^/]*##' <<<"${got#* }")"
  [[ "${status} ${location}" == "${want} ${want_location}" ]] || \
    fail "$* returned '${got}', expected '${want} ${want_location}'"
}

expect_static_assets() {
  expect 200 -- "${base}/static/app.css"
  expect 200 -- "${base}/static/vendor/htmx.min.js"
  expect 200 -- "${base}/static/pipeboard.js"
  expect 200 -- "${base}/static/favicon.svg"
}

# --- 1. Env-configured ---------------------------------------------------------------
start env \
  -e GITHUB_ENABLED=true \
  -e GITHUB_TOKEN="${token}" \
  -e GITHUB_OWNER=smoke-test \
  -e GITHUB_API_BASE=http://127.0.0.1:1 \
  -e ALLOW_INSECURE_API_BASE=true
check_health running github
expect 200 -- "${base}/"
expect 303 / -- "${base}/setup"
expect_static_assets
echo "ok: env-configured container is running"

# --- 2. Setup Mode, setup and restart -----------------------------------------------
start setup
check_health setup ""
expect 303 /setup -- "${base}/"
expect 200 -- "${base}/setup"
expect_static_assets
setup_page="$(curl -fsS "${base}/setup")"
[[ "${setup_page}" == *'id="config-form"'* ]] || fail "/setup does not render the setup form"
[[ "${setup_page}" != *'name="setup_token"'* ]] || fail "loopback setup asks for a setup token"
expect 503 -- -X POST "${base}/api/sync"
echo "ok: unconfigured container starts in Setup Mode"

setup_form=(
  --data-urlencode github_enabled=true
  --data-urlencode "github_token=${token}"
  --data-urlencode github_owner=smoke-test
  --data-urlencode github_owner_type=org
  --data-urlencode github_api_base=https://127.0.0.1:1
  --data-urlencode "dashboard_password=${password}"
)
expect 303 / -- -X POST "${base}/api/setup" "${setup_form[@]}"
check_health running github
expect 401 -- "${base}/"
expect 200 -- -u "admin:${password}" "${base}/"
expect 404 -- -X POST -u "admin:${password}" "${base}/api/setup" "${setup_form[@]}"

docker exec "${current}" python -c '
import json, os, stat, sys
path = "/data/config.json"
mode = stat.S_IMODE(os.stat(path).st_mode)
assert mode == 0o600, oct(mode)
settings = json.load(open(path))["settings"]
assert settings["dashboard_password_hash"].startswith("scrypt$"), settings.keys()
assert sys.argv[1] not in open(path).read(), "plaintext password stored"
' "${password}" || fail "/data/config.json is not stored as expected"

docker restart "${current}" >/dev/null
wait_healthy
check_health running github
expect 401 -- "${base}/"
expect 200 -- -u "admin:${password}" "${base}/"
expect 303 / -- -u "admin:${password}" "${base}/setup"
settings_page="$(curl -fsS -u "admin:${password}" "${base}/settings")"
[[ "${settings_page}" == *'data-saved="github_token"'* ]] || fail "/settings lost the saved token"
[[ "${settings_page}" != *"${token}"* ]] || fail "/settings echoes the saved token"
echo "ok: browser setup persists across a container restart"

# --- 3. Remote Setup Mode ------------------------------------------------------------
start remote -e ALLOWED_HOSTS=pipeboard.smoke.test
check_health setup ""
setup_token="$(docker logs "${current}" 2>&1 | sed -n 's/.*one-time setup token: \([A-Za-z0-9_-]*\).*/\1/p')"
[[ -n "${setup_token}" ]] || fail "no setup token in the container logs"
[[ "$(curl -fsS "${base}/setup")" == *'name="setup_token"'* ]] || \
  fail "remote /setup does not ask for the setup token"
probe=(-X POST "${base}/api/setup/test?provider=github" "${setup_form[@]}")
expect 401 -- "${probe[@]}"
expect 403 -- "${probe[@]}" --data-urlencode setup_token=wrong-token
expect 200 -- "${probe[@]}" --data-urlencode "setup_token=${setup_token}"
echo "ok: remote setup requires the logged setup token"

arch="$(docker inspect --format '{{.Architecture}}' "${image}")"
echo "Smoke test passed for ${image} (${arch}): ${last_health}"
