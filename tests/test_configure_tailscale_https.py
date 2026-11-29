"""Tests for scripts/configure-tailscale-https.sh.

The script runs against stub ``tailscale`` and ``curl`` executables placed first
on PATH, so no test touches a real tailnet or Serve configuration.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "configure-tailscale-https.sh"
DNS_NAME = "valt.tail1234.ts.net"
LOCAL_URL = "http://127.0.0.1:8443"

STUB_TAILSCALE = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
case "$1 $2" in
  "status --self=true")
    printf '{"Self": {"DNSName": "%s."}}\n' "$STUB_DNS_NAME"
    ;;
  "serve status")
    if [[ "${3:-}" == "--json" ]]; then cat "$STUB_SERVE_JSON"; exit 0; fi
    if [[ -n "${STUB_STATUS_ERROR:-}" ]]; then echo "status failed" >&2; exit 3; fi
    echo "(serve status)"
    ;;
  "serve --yes")
    if [[ -n "${STUB_SERVE_DISABLED:-}" ]]; then
      echo "Serve is not enabled on your tailnet. To enable, visit: https://login.example.test/f/serve"
      exec sleep 5
    fi
    if [[ -n "${STUB_SERVE_ERROR:-}" ]]; then
      echo "error: something went wrong" >&2
      exit 3
    fi
    echo "Available within your tailnet"
    ;;
  *)
    echo "unexpected tailscale call: $*" >&2
    exit 64
    ;;
esac
"""

STUB_CURL = r"""#!/usr/bin/env bash
printf 'curl %s\n' "$*" >> "$STUB_LOG"
if [[ -n "${STUB_CURL_FAIL:-}" ]]; then
  echo "curl: (22) The requested URL returned error: 502" >&2
  exit 22
fi
printf '{"status":"ok"}'
"""


def _web(port: str, proxy: str) -> dict:
    return {
        "TCP": {port: {"HTTPS": True}},
        "Web": {f"{DNS_NAME}:{port}": {"Handlers": {"/": {"Proxy": proxy}}}},
    }


def _assert_script_keeps_stubs_first() -> None:
    """Refuse to run a script that puts directories ahead of the caller's PATH.

    Such a script would find a real tailscale binary before the stub and change
    the Serve configuration of the machine running the tests.
    """
    for line in SCRIPT.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith(("PATH=", "export PATH=")):
            assert stripped.startswith('export PATH="$PATH:'), f"script must only append to PATH, found: {stripped}"


def _run(tmp_path: Path, serve_config: dict, **env_overrides: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    _assert_script_keeps_stubs_first()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("tailscale", STUB_TAILSCALE), ("curl", STUB_CURL)):
        stub = bin_dir / name
        stub.write_text(body)
        stub.chmod(0o755)

    serve_json = tmp_path / "serve.json"
    serve_json.write_text(json.dumps(serve_config))
    log = tmp_path / "calls.log"
    log.touch()

    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "STUB_LOG": str(log),
        "STUB_DNS_NAME": DNS_NAME,
        "STUB_SERVE_JSON": str(serve_json),
        "SERVE_TIMEOUT_SECONDS": "1",
        **env_overrides,
    }
    # Guard: the stubs must shadow any real tailscale or curl on this machine.
    assert shutil.which("tailscale", path=env["PATH"]) == str(bin_dir / "tailscale")
    assert shutil.which("curl", path=env["PATH"]) == str(bin_dir / "curl")

    result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    return result, log.read_text().splitlines()


def _serve_writes(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("serve --yes")]


def _health_checks(calls: list[str]) -> list[str]:
    """URLs the helper health-checked; every check must carry a time limit."""
    checks = [c for c in calls if c.startswith("curl ")]
    for check in checks:
        assert "--connect-timeout" in check and "--max-time" in check, check
    return [c.split()[-1] for c in checks]


def test_free_port_configures_serve_and_validates_health(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, {})

    assert result.returncode == 0, result.stderr
    assert _serve_writes(calls) == [f"serve --yes --bg --https=443 {LOCAL_URL}"]
    assert _health_checks(calls) == [f"https://{DNS_NAME}/api/v1/health"]
    assert "Tailscale HTTPS is ready" in result.stdout


def test_existing_identical_handler_is_left_unchanged(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, _web("443", LOCAL_URL))

    assert result.returncode == 0, result.stderr
    assert _serve_writes(calls) == []
    assert "leaving it unchanged" in result.stdout
    assert _health_checks(calls) == [f"https://{DNS_NAME}/api/v1/health"]


@pytest.mark.parametrize(
    "serve_config",
    [
        pytest.param(_web("443", "http://127.0.0.1:8000"), id="other-https-proxy"),
        pytest.param({"TCP": {"443": {"TCPForward": "127.0.0.1:5433"}}}, id="tcp-forward"),
    ],
)
def test_port_serving_something_else_is_refused(tmp_path: Path, serve_config: dict) -> None:
    result, calls = _run(tmp_path, serve_config)

    assert result.returncode == 73
    assert _serve_writes(calls) == []
    assert _health_checks(calls) == []
    assert "already serves something else" in result.stderr
    assert "Nothing was changed" in result.stderr


def test_serve_not_enabled_exits_78(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, {}, STUB_SERVE_DISABLED="1")

    assert result.returncode == 78
    assert "Serve is not enabled" in result.stderr
    assert _health_checks(calls) == []


def test_custom_port_and_local_url(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        _web("443", "http://127.0.0.1:8000"),
        TAILSCALE_HTTPS_PORT="9444",
        VALT_LOCAL_URL="http://127.0.0.1:9443",
    )

    assert result.returncode == 0, result.stderr
    assert _serve_writes(calls) == ["serve --yes --bg --https=9444 http://127.0.0.1:9443"]
    assert _health_checks(calls) == [f"https://{DNS_NAME}:9444/api/v1/health"]


@pytest.mark.parametrize("port", ["0", "0443", "0x1bb", "65536", "443a", "-1"])
def test_non_canonical_port_is_rejected_before_any_tailscale_call(tmp_path: Path, port: str) -> None:
    # Tailscale reads --https numerically (0 means its default, 443), so an alias
    # must never reach the conflict check or the write.
    result, calls = _run(tmp_path, _web("443", "http://127.0.0.1:8000"), TAILSCALE_HTTPS_PORT=port)

    assert result.returncode == 1
    assert "TAILSCALE_HTTPS_PORT must be a decimal port" in result.stderr
    assert calls == []


def test_non_url_local_target_is_rejected(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, {}, VALT_LOCAL_URL="127.0.0.1:8443")

    assert result.returncode == 1
    assert "VALT_LOCAL_URL must be an http:// or https:// URL" in result.stderr
    assert calls == []


def test_failed_health_check_exits_1(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, {}, STUB_CURL_FAIL="1")

    assert result.returncode == 1
    assert "health check failed" in result.stderr
    assert _serve_writes(calls) == [f"serve --yes --bg --https=443 {LOCAL_URL}"]


def test_other_serve_failure_exits_1(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, {}, STUB_SERVE_ERROR="1")

    assert result.returncode == 1
    assert "tailscale serve exited with status 3" in result.stderr
    assert _health_checks(calls) == []


def test_failed_status_display_exits_1(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, _web("443", LOCAL_URL), STUB_STATUS_ERROR="1")

    assert result.returncode == 1
    assert "could not read Tailscale Serve status" in result.stderr
    assert _health_checks(calls) == []
