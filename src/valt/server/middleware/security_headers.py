"""Response security policy, applied to every HTTP response.

A pure ASGI middleware: it rewrites the headers of `http.response.start` and
never buffers a body. It sits outside the FastAPI app, so responses produced
by the app's own middleware (CORS preflight, the rate limiter's 429, the
server-error 500) carry the policy too.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Iterable

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# The dashboard loads only same-origin scripts and styles; Bootstrap's
# embedded SVG icons need data: images.
DEFAULT_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
    "object-src 'none'; frame-ancestors 'none'"
)

HSTS = "max-age=31536000"

BASE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}

_INLINE_SCRIPT_RE = re.compile(r"<script>(.*?)</script>", re.DOTALL)


def inline_script_hashes(pages: Iterable[str]) -> list[str]:
    """Return CSP sha256 sources for every inline <script> in the given HTML."""
    hashes: list[str] = []
    for html in pages:
        for body in _INLINE_SCRIPT_RE.findall(html):
            digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode("ascii")
            source = f"'sha256-{digest}'"
            if source not in hashes:
                hashes.append(source)
    return hashes


def docs_csp(script_hashes: Iterable[str]) -> str:
    """Policy for FastAPI's opt-in /docs and /redoc pages.

    Those pages load Swagger UI and ReDoc from jsDelivr, fonts from Google
    Fonts and a favicon from the FastAPI site, and bootstrap Swagger UI with
    an inline script. Scripts are limited to jsDelivr plus the hashes of the
    inline scripts FastAPI generates. ReDoc injects its styles at runtime and
    runs its search in a blob: worker.
    """
    scripts = " ".join(["'self'", "https://cdn.jsdelivr.net", *script_hashes])
    return (
        f"default-src 'none'; script-src {scripts}; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
        "img-src 'self' data: https://fastapi.tiangolo.com; font-src 'self' https://fonts.gstatic.com; "
        "connect-src 'self'; worker-src blob:; form-action 'self'; base-uri 'none'; "
        "object-src 'none'; frame-ancestors 'none'"
    )


class SecurityHeadersMiddleware:
    """Set the response policy headers, replacing any value the app set.

    Strict-Transport-Security is sent only when the request scheme is https,
    which behind a proxy means the trusted proxy layer has already applied
    X-Forwarded-Proto.
    """

    def __init__(self, app: ASGIApp, docs_paths: Iterable[str] = (), docs_policy: str = "") -> None:
        self.app = app
        self.docs_paths = frozenset(docs_paths)
        self.docs_policy = docs_policy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        policy = self.docs_policy if scope["path"] in self.docs_paths else DEFAULT_CSP
        https = scope.get("scheme") == "https"

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=list(message.get("headers", [])))
                headers["Content-Security-Policy"] = policy
                for name, value in BASE_HEADERS.items():
                    headers[name] = value
                if https:
                    headers["Strict-Transport-Security"] = HSTS
                message = {**message, "headers": headers.raw}
            await send(message)

        await self.app(scope, receive, send_with_headers)
