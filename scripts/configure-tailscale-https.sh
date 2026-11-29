#!/usr/bin/env bash
set -euo pipefail

# Configure Tailscale Serve to terminate HTTPS for the node's MagicDNS name and
# proxy traffic to the local Valt HTTP listener.
#
# Environment:
#   VALT_LOCAL_URL         Local Valt listener (default http://127.0.0.1:8443).
#                          Set it when the host port is remapped.
#   TAILSCALE_HTTPS_PORT   Tailnet HTTPS port to serve on (default 443).
#   SERVE_TIMEOUT_SECONDS  How long to wait for `tailscale serve` (default 12).
#
# Exit codes: 0 ready, 1 error, 73 the HTTPS port already serves something
# else (nothing changed), 78 Serve is not enabled for the tailnet.

TAILSCALE_HTTPS_PORT="${TAILSCALE_HTTPS_PORT:-443}"
VALT_LOCAL_URL="${VALT_LOCAL_URL:-http://127.0.0.1:8443}"
SERVE_TIMEOUT_SECONDS="${SERVE_TIMEOUT_SECONDS:-12}"

# Fallback locations for Homebrew and the macOS app CLI. Appended, so a
# tailscale binary already on PATH wins.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/Applications/Tailscale.app/Contents/MacOS"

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

# `tailscale serve --https=<port>` replaces whatever the node already serves on
# that port, so check first. Prints "free", "same" or "busy <current config>".
serve_state="$(
  tailscale serve status --json | python3 -c '
import json
import sys

host, port, target = sys.argv[1], sys.argv[2], sys.argv[3]
raw = sys.stdin.read().strip()
try:
    config = json.loads(raw) if raw else {}
except ValueError:
    if "no serve config" not in raw.lower():
        raise
    config = {}
config = config or {}
tcp = (config.get("TCP") or {}).get(port) or {}
handlers = ((config.get("Web") or {}).get(f"{host}:{port}") or {}).get("Handlers") or {}
if not tcp and not handlers:
    print("free")
elif tcp.get("HTTPS") and handlers == {"/": {"Proxy": target}}:
    print("same")
else:
    print("busy " + json.dumps({"TCP": tcp, "Handlers": handlers}, sort_keys=True))
' "$tailscale_dns_name" "$TAILSCALE_HTTPS_PORT" "$VALT_LOCAL_URL"
)"

case "$serve_state" in
  same)
    printf 'Tailscale HTTPS already proxies %s:%s -> %s; leaving it unchanged\n' \
      "$tailscale_dns_name" "$TAILSCALE_HTTPS_PORT" "$VALT_LOCAL_URL"
    ;;
  busy*)
    printf 'ERROR: tailnet port %s on %s already serves something else:\n  %s\n' \
      "$TAILSCALE_HTTPS_PORT" "$tailscale_dns_name" "${serve_state#busy }" >&2
    printf 'Nothing was changed. Pick a free port with TAILSCALE_HTTPS_PORT, or remove the\n' >&2
    printf 'existing handler first (tailscale serve --https=%s off).\n' "$TAILSCALE_HTTPS_PORT" >&2
    exit 73
    ;;
  free)
    printf 'Configuring Tailscale HTTPS for %s:%s -> %s\n' \
      "$tailscale_dns_name" "$TAILSCALE_HTTPS_PORT" "$VALT_LOCAL_URL"

    tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/valt-tailscale-serve.XXXXXX")"
    cleanup() {
      /bin/rm -rf "$tmp_dir"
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
      if grep -q "Serve is not enabled" "$serve_out"; then
        exit 78
      fi
      exit "$serve_status"
    fi

    cat "$serve_out"
    ;;
  *)
    fail "could not read the current Tailscale Serve configuration"
    ;;
esac

tailscale serve status

port_suffix=""
if [[ "$TAILSCALE_HTTPS_PORT" != "443" ]]; then
  port_suffix=":${TAILSCALE_HTTPS_PORT}"
fi

health_url="https://${tailscale_dns_name}${port_suffix}/api/v1/health"
printf 'Validating %s\n' "$health_url"
curl -fsS "$health_url"
printf '\nTailscale HTTPS is ready: %s\n' "$health_url"
