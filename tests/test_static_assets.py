"""Offline checks for the dashboard's vendored assets and template references.

The dashboard must load with no third-party network access under a
`script-src 'self'; style-src 'self'` policy. These tests pin the vendored
files to their recorded digests, check the templates reference them with
matching `integrity` values, and keep CDN URLs, inline scripts and inline
event handlers out of the templates.

Background: base.html once shipped wrong SRI hashes, so browsers silently
blocked htmx and the create-key form appeared to do nothing. Checking each
`integrity` against the bytes actually served catches that class of bug.
"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

import pytest
from httpx import AsyncClient

SERVER_DIR = Path(__file__).resolve().parent.parent / "src" / "valt" / "server"
STATIC_DIR = SERVER_DIR / "static"
VENDOR_DIR = STATIC_DIR / "vendor"
TEMPLATES_DIR = SERVER_DIR / "templates"

# Vendored file -> (SHA-384 of the vendored bytes, content type prefix).
VENDORED = {
    "bootstrap/5.3.3/bootstrap.min.css": (
        "sha384-un12JRiVsz3H9CiaZz9ZxHWas5vq7JenmH2k1pz3DFjeU1CbbXaGNMJygfpyvg6o",
        "text/css",
    ),
    "bootstrap/5.3.3/bootstrap.bundle.min.js": (
        "sha384-00cMvym/WJfVMpmxu2PeSOdfPyvcpTuIKc/XVop3ChDNDqiBdQtg/Zv9DzkRV9uh",
        "text/javascript",
    ),
    "htmx/1.9.12/htmx.min.js": (
        "sha384-ujb1lZYygJmzgSwoxRggbCHcjc0rB2XoQrxeTUQyRjrOnlCoYta87iKBWq3EsdM2",
        "text/javascript",
    ),
}

# Upstream release digests (the former CDN SRI pins) and the source-map
# trailer stripped from each file. Re-appending the trailer must reproduce
# the upstream bytes exactly.
UPSTREAM = {
    "bootstrap/5.3.3/bootstrap.min.css": (
        "sha384-QWTKZyjpPEjISv5WaRU9OFeRpok6YctnYmDr5pNlyT2bRjXh0JMhjY6hW+ALEwIH",
        b"\n/*# sourceMappingURL=bootstrap.min.css.map */",
    ),
    "bootstrap/5.3.3/bootstrap.bundle.min.js": (
        "sha384-YvpcrYf0tY3lHB60NNkmXc5s9fDVZLESaAA55NDzOxhy9GkcIdslK1eN7N6jIeHz",
        b"\n//# sourceMappingURL=bootstrap.bundle.min.js.map",
    ),
    "htmx/1.9.12/htmx.min.js": (
        "sha384-ujb1lZYygJmzgSwoxRggbCHcjc0rB2XoQrxeTUQyRjrOnlCoYta87iKBWq3EsdM2",
        b"",
    ),
}

LICENSES = {
    "bootstrap/5.3.3/LICENSE": "The MIT License (MIT)",
    "htmx/1.9.12/LICENSE": "Zero-Clause BSD",
}

_URL_ATTR_RE = re.compile(
    r"""\b(?:src|href|action|hx-(?:get|post|put|patch|delete))\s*=\s*['"](?P<url>[^'"]*)['"]""", re.IGNORECASE
)
_SCRIPT_RE = re.compile(r"<script\b(?P<attrs>[^>]*)>", re.IGNORECASE)
_INTEGRITY_TAG_RE = re.compile(
    r"""<(?:script|link)\b[^>]*?(?:src|href)=['"](?P<url>[^'"]+)['"][^>]*?integrity=['"](?P<integrity>[^'"]+)['"]""",
    re.IGNORECASE | re.DOTALL,
)
_EVENT_ATTR_RE = re.compile(r"""\s(?:on[a-z]+|hx-on[:\w-]*)\s*=""", re.IGNORECASE)


def _sri(content: bytes) -> str:
    return "sha384-" + base64.b64encode(hashlib.sha384(content).digest()).decode("ascii")


def _templates() -> list[Path]:
    paths = sorted(TEMPLATES_DIR.rglob("*.html"))
    assert paths, "no templates found"
    return paths


@pytest.mark.parametrize("name", sorted(VENDORED))
def test_vendored_file_matches_recorded_digest(name: str) -> None:
    content = (VENDOR_DIR / name).read_bytes()
    assert _sri(content) == VENDORED[name][0]
    assert b"sourceMappingURL" not in content


@pytest.mark.parametrize("name", sorted(UPSTREAM))
def test_vendored_file_is_the_upstream_release(name: str) -> None:
    """Vendored bytes plus the stripped trailer equal the upstream release file."""
    expected, trailer = UPSTREAM[name]
    assert _sri((VENDOR_DIR / name).read_bytes() + trailer) == expected


@pytest.mark.parametrize("name", sorted(LICENSES))
def test_vendored_license_present(name: str) -> None:
    assert (VENDOR_DIR / name).read_text().startswith(LICENSES[name])


def test_vendor_readme_records_every_file() -> None:
    readme = (VENDOR_DIR / "README.md").read_text()
    for name, (digest, _) in VENDORED.items():
        assert Path(name).name in readme
        assert digest in readme
    for digest, _ in UPSTREAM.values():
        assert digest in readme


def test_vendor_tree_has_no_unlisted_files() -> None:
    shipped = {p.relative_to(VENDOR_DIR).as_posix() for p in VENDOR_DIR.rglob("*") if p.is_file()}
    assert shipped == set(VENDORED) | set(LICENSES) | {"README.md"}


@pytest.mark.parametrize("name", sorted(VENDORED))
async def test_vendored_file_served_with_content_type(client: AsyncClient, name: str) -> None:
    resp = await client.get(f"/static/vendor/{name}")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith(VENDORED[name][1])
    assert _sri(resp.content) == VENDORED[name][0]


async def test_dashboard_script_served(client: AsyncClient) -> None:
    resp = await client.get("/static/dashboard.js")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/javascript")


def test_template_integrity_matches_served_file() -> None:
    html = (TEMPLATES_DIR / "base.html").read_text()
    pairs = {m.group("url"): m.group("integrity") for m in _INTEGRITY_TAG_RE.finditer(html)}
    assert pairs == {f"/static/vendor/{name}": digest for name, (digest, _) in VENDORED.items()}
    for url, integrity in pairs.items():
        assert _sri((STATIC_DIR / url.removeprefix("/static/")).read_bytes()) == integrity


@pytest.mark.parametrize("path", _templates(), ids=lambda p: p.relative_to(TEMPLATES_DIR).as_posix())
def test_template_references_only_relative_urls(path: Path) -> None:
    html = path.read_text()
    for match in _URL_ATTR_RE.finditer(html):
        url = match.group("url")
        assert url.startswith("/") and not url.startswith("//"), f"{path.name}: non-relative URL {url!r}"
        if url.startswith("/static/"):
            assert (STATIC_DIR / url.removeprefix("/static/")).is_file(), f"{path.name}: missing {url}"
    assert "://" not in html, f"{path.name} names an absolute URL"


@pytest.mark.parametrize("path", _templates(), ids=lambda p: p.relative_to(TEMPLATES_DIR).as_posix())
def test_template_has_no_inline_script_or_event_handler(path: Path) -> None:
    html = path.read_text()
    for match in _SCRIPT_RE.finditer(html):
        assert "src=" in match.group("attrs"), f"{path.name}: inline <script>"
    assert not _EVENT_ATTR_RE.search(html), f"{path.name}: inline event handler attribute"
    assert "style=" not in html, f"{path.name}: inline style attribute"
    assert "<style" not in html, f"{path.name}: inline <style> element"


def test_htmx_configured_without_eval() -> None:
    html = (TEMPLATES_DIR / "base.html").read_text()
    assert """content='{"allowEval":false,"allowScriptTags":false,"includeIndicatorStyles":false}'""" in html
