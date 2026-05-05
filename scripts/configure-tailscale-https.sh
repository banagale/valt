#!/usr/bin/env bash
set -euo pipefail

# Configure Tailscale Serve to terminate HTTPS for the node's MagicDNS name and
# proxy traffic to the local Valt HTTP listener.

TAILSCALE_HTTPS_PORT="${TAILSCALE_HTTPS_PORT:-443}"
VALT_LOCAL_URL="${VALT_LOCAL_URL:-http://127.0.0.1:8443}"
SERVE_TIMEOUT_SECONDS="${SERVE_TIMEOUT_SECONDS:-12}"

export PATH="/opt/homebrew/bin:/usr/local/bin:/Applications/Tailscale.app/Contents/MacOS:$PATH"

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

need() {
  command -v "$1" >/dev/null 2>&1 || fail "$1 is required but was not found on PATH"
}

need tailscale
need curl
need python3

tailscale_dns_name="$(
  tailscale status --self=true --json | python3 -c '
import json
import sys

data = json.load(sys.stdin)
name = (data.get("Self") or {}).get("DNSName") or ""
print(name.rstrip("."))
'
)"

if [[ -z "$tailscale_dns_name" ]]; then
  fail "could not determine this node's Tailscale DNS name; check MagicDNS and tailscale status"
fi

printf 'Configuring Tailscale HTTPS for %s -> %s\n' "$tailscale_dns_name" "$VALT_LOCAL_URL"

tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/valt-tailscale-serve.XXXXXX")"
cleanup() {
  rm -rf "$tmp_dir"
}
trap cleanup EXIT

serve_out="$tmp_dir/tailscale-serve.out"
set +e
tailscale serve --yes --bg --https="$TAILSCALE_HTTPS_PORT" "$VALT_LOCAL_URL" >"$serve_out" 2>&1 &
serve_pid=$!

elapsed=0
while kill -0 "$serve_pid" >/dev/null 2>&1; do
  if (( elapsed >= SERVE_TIMEOUT_SECONDS )); then
    kill "$serve_pid" >/dev/null 2>&1 || true
    wait "$serve_pid" >/dev/null 2>&1 || true
    if grep -q "Serve is not enabled" "$serve_out"; then
      cat "$serve_out" >&2
      exit 78
    fi
    cat "$serve_out" >&2
    fail "tailscale serve did not finish within ${SERVE_TIMEOUT_SECONDS}s"
  fi
  sleep 1
  elapsed=$((elapsed + 1))
done
wait "$serve_pid"
serve_status=$?
set -e

if (( serve_status != 0 )); then
  cat "$serve_out" >&2
  exit "$serve_status"
fi

cat "$serve_out"
tailscale serve status

port_suffix=""
if [[ "$TAILSCALE_HTTPS_PORT" != "443" ]]; then
  port_suffix=":${TAILSCALE_HTTPS_PORT}"
fi

health_url="https://${tailscale_dns_name}${port_suffix}/api/v1/health"
printf 'Validating %s\n' "$health_url"
curl -fsS "$health_url"
printf '\nTailscale HTTPS is ready: %s\n' "$health_url"
