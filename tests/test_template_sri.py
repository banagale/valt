"""SRI integrity hash regression tests for dashboard CDN <script>/<link> tags.

Bug background (vl-79 / vl-84):

    base.html shipped with WRONG sha384 SRI hashes for both htmx and the
    Bootstrap JS bundle from the very first commit. Browsers silently
    blocked both scripts (SRI mismatch). With htmx never initializing,
    the create-API-key form's hx-post attributes were ignored and the
    browser fell back to a native GET submission, so the new key never
    actually got created. The user-visible symptom: clicking "Create"
    appeared to do nothing.

    No existing test caught it because nothing actually exercised the
    SRI hashes against upstream content.

Two layers of tests live here:

    test_base_html_lists_all_three_cdn_assets
        Cheap parse-only sanity check: there are exactly the three
        integrity-bearing tags we expect. Catches structural drift
        (e.g. a future commit removes the integrity attr or adds a
        fourth CDN asset without test coverage).

    test_sri_hashes_match_upstream_content [marker: network]
        For each <script integrity=...> and <link integrity=...> tag
        in base.html, fetch the URL and recompute sha384. Asserts the
        recomputed hash equals the integrity value in the template.
        Skipped automatically when the network is unavailable so CI
        without egress doesn't false-fail; the test is still RUN by
        default locally and in any CI worker that can reach unpkg /
        cdn.jsdelivr.net.
"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

import httpx
import pytest

BASE_HTML_PATH = (
    Path(__file__).resolve().parent.parent
    / "src" / "valt" / "server" / "templates" / "base.html"
)

# Matches both <script ... integrity="sha384-..."> and <link ... integrity="sha384-...">.
# We extract (src_or_href_url, integrity_value) pairs.
_TAG_RE = re.compile(
    r"""<(?:script|link)\b[^>]*?
        (?:src|href)=['"](?P<url>https?://[^'"]+)['"]
        [^>]*?
        integrity=['"](?P<integrity>sha384-[A-Za-z0-9+/=]+)['"]
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)


def _extract_sri_pairs(html: str) -> list[tuple[str, str]]:
    """Return [(url, integrity), ...] for every CDN asset with an SRI attr."""
    return [(m.group("url"), m.group("integrity")) for m in _TAG_RE.finditer(html)]


def _sha384_b64(content: bytes) -> str:
    """Compute the canonical SRI-shaped sha384 digest of `content`."""
    return "sha384-" + base64.b64encode(hashlib.sha384(content).digest()).decode("ascii")


def test_base_html_lists_all_three_cdn_assets() -> None:
    """Structural pin: base.html has exactly three integrity-bearing CDN tags.

    If a future commit drops one of these (e.g. by self-hosting htmx) or
    adds a fourth asset, this test forces the author to also update the
    network test below — there is no point in adding a CDN asset without
    SRI verification.
    """
    html = BASE_HTML_PATH.read_text()
    pairs = _extract_sri_pairs(html)
    urls = sorted(url for url, _ in pairs)
    assert urls == sorted([
        "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css",
        "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js",
        "https://unpkg.com/htmx.org@1.9.12/dist/htmx.min.js",
    ]), (
        "base.html CDN assets drifted from the expected set. If you added or "
        "removed a CDN <script>/<link>, update this test AND ensure SRI "
        "verification still covers every entry."
    )
    # Every tag must have a non-empty sha384 integrity value.
    for url, integrity in pairs:
        assert integrity.startswith("sha384-") and len(integrity) > len("sha384-"), (
            f"Empty or malformed integrity attribute for {url}: {integrity!r}"
        )


@pytest.mark.network
def test_sri_hashes_match_upstream_content() -> None:
    """Recompute sha384 of every CDN asset and assert it matches base.html.

    This is the test that would have caught vl-79: a wrong-from-day-one
    SRI hash on htmx that silently disabled the dashboard's HTMX form
    intercepts. Browsers enforce SRI by refusing to execute the script,
    no JS exception is raised, and the only visible symptom is "the form
    appears to do nothing." Verifying the hashes against upstream content
    on every test run makes that class of bug impossible to ship.

    Marked `network` so CI workers without egress can skip it via
    `-m "not network"`. Locally it runs by default.
    """
    html = BASE_HTML_PATH.read_text()
    pairs = _extract_sri_pairs(html)
    assert pairs, "no SRI-bearing tags found in base.html — regex broken?"

    mismatches: list[str] = []
    for url, expected in pairs:
        try:
            resp = httpx.get(url, follow_redirects=True, timeout=15.0)
        except httpx.HTTPError as exc:
            pytest.skip(f"network unavailable while fetching {url}: {exc}")
        assert resp.status_code == 200, (
            f"CDN returned {resp.status_code} for {url} — cannot verify SRI"
        )
        actual = _sha384_b64(resp.content)
        if actual != expected:
            mismatches.append(
                f"\n  url:      {url}"
                f"\n  expected: {expected}   (in base.html)"
                f"\n  actual:   {actual}   (recomputed from upstream)"
            )

    assert not mismatches, (
        "SRI hash mismatch — browsers will silently block these assets:"
        + "".join(mismatches)
        + "\n\nIf upstream legitimately changed, recompute with:"
        "\n  curl -sL <url> | openssl dgst -sha384 -binary | openssl base64 -A"
    )
