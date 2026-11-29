#!/usr/bin/env bash
# Smoke-test a PipeBoard Docker image: start it GitHub-only against an unreachable dummy
# API, wait for /health, then check the dashboard and static assets are served.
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
name="pipeboard-smoke-$$"

platform_args=()
default_timeout=30
if [[ -n "${platform}" ]]; then
  platform_args=(--platform "${platform}")
  default_timeout=120
fi
timeout="${SMOKE_TIMEOUT:-${default_timeout}}"

cleanup() {
  docker rm -f "${name}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker run -d --name "${name}" ${platform_args[@]+"${platform_args[@]}"} -p "127.0.0.1:${port}:8000" \
  -e GITHUB_ENABLED=true \
  -e GITHUB_TOKEN=smoke-test-token \
  -e GITHUB_OWNER=smoke-test \
  -e GITHUB_API_BASE=http://127.0.0.1:1 \
  -e ALLOW_INSECURE_API_BASE=true \
  "${image}" >/dev/null

base="http://127.0.0.1:${port}"
for ((i = 1; i <= timeout; i++)); do
  if curl -fsS "${base}/health" >/dev/null 2>&1; then
    break
  fi
  if ((i == timeout)); then
    echo "PipeBoard did not become healthy within ${timeout}s" >&2
    docker logs "${name}" >&2 || true
    exit 1
  fi
  sleep 1
done

arch="$(docker inspect --format '{{.Architecture}}' "${image}")"
health="$(curl -fsS "${base}/health")"
EXPECTED_VERSION="${EXPECTED_VERSION:-}" python3 -c '
import json, os, sys
payload = json.loads(sys.argv[1])
assert payload["status"] == "ok", payload
expected = os.environ["EXPECTED_VERSION"]
assert not expected or payload["version"] == expected, (payload["version"], expected)
' "${health}"

curl -fsS "${base}/" >/dev/null
curl -fsS "${base}/static/app.css" >/dev/null
curl -fsS "${base}/static/vendor/htmx.min.js" >/dev/null

echo "Smoke test passed for ${image} (${arch}): ${health}"
