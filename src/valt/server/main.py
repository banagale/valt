from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html, get_swagger_ui_oauth2_redirect_html
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import valt
from valt.server.config import get_settings, parse_trusted_proxy_ips, validate_secret_key
from valt.server.middleware.push_body_limit import PushBodyLimitMiddleware
from valt.server.middleware.rate_limit import RateLimitMiddleware
from valt.server.middleware.request_id import RequestIDMiddleware
from valt.server.middleware.security_headers import SecurityHeadersMiddleware, docs_csp, inline_script_hashes
from valt.server.monitoring import init_sentry
from valt.server.routers import account, auth, dashboard, health, search, sync

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Application lifespan context manager."""
    settings = get_settings()

    # Configure logging
    log_level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    init_sentry()
    logger.info("Valt server starting, version=%s", valt.__version__)

    # Best-effort self-check for a silent dashboard-session footgun where
    # the cookie is marked Secure but the deployment is plain HTTP.
    # Browsers drop Secure cookies on HTTP, so login appears to succeed
    # (302 + Set-Cookie) but every subsequent request bounces to /login.
    #
    # Coverage caveat: this check only fires when ALLOWED_ORIGINS contains
    # at least one explicit `http://` origin. If ALLOWED_ORIGINS is empty
    # or contains only HTTPS origins, the heuristic cannot detect a plain-
    # HTTP deployment and stays silent. The deployment guide
    # (docs/deployment.md "Direct LAN exposure") covers the empty-origin
    # case explicitly. A future improvement is to derive the deployment
    # scheme from a dedicated PUBLIC_BASE_URL setting (TBD).
    if settings.SESSION_COOKIE_SECURE and settings.ALLOWED_ORIGINS:
        origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",")]
        http_origins = [o for o in origins if o.startswith("http://")]
        if http_origins:
            logger.warning(
                "SESSION_COOKIE_SECURE=true but ALLOWED_ORIGINS contains HTTP "
                "origins (%s). The dashboard session cookie will be marked "
                "Secure, which browsers refuse to send over HTTP. Dashboard "
                "logins will silently fail to establish a session. Set "
                "SESSION_COOKIE_SECURE=false for HTTP self-hosted deployments.",
                http_origins,
            )

    yield
    logger.info("Valt server shutting down")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()

    # Refuse to start with a missing, short, or publicly known JWT secret:
    # anyone who knows the key can forge a dashboard session.
    validate_secret_key(settings.API_SECRET_KEY)
    # Refuse to start with a wildcard or malformed proxy trust entry.
    parse_trusted_proxy_ips(settings.TRUSTED_PROXY_IPS)

    app = FastAPI(
        title="Valt",
        version=valt.__version__,
        docs_url="/docs" if settings.ENABLE_DOCS else None,
        redoc_url="/redoc" if settings.ENABLE_DOCS else None,
        openapi_url="/openapi.json" if settings.ENABLE_DOCS else None,
        lifespan=lifespan,
    )

    # Register from innermost to outermost. Security headers are added outside
    # the app by build_asgi_app(), so every rejection response gets them.
    app.add_middleware(PushBodyLimitMiddleware, max_bytes=settings.SYNC_MAX_REQUEST_BYTES)
    origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RateLimitMiddleware)

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception) -> Response:
        detail = "Internal Server Error"
        if request.url.path.startswith("/api/v1/"):
            return JSONResponse({"detail": detail}, status_code=500)
        return PlainTextResponse(detail, status_code=500)

    # The dashboard is the only browser entry point.
    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/cloud/login", status_code=302)

    # Include routers
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(account.router)
    app.include_router(sync.router)
    app.include_router(search.router)
    app.include_router(dashboard.router)

    # Static files (dashboard CSS and JS, vendored assets). The directory
    # ships in the package; the server never creates it.
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    return app


def _docs_pages(app: FastAPI) -> list[str]:
    """Render the HTML FastAPI serves at /docs and its OAuth2 redirect page.

    Mirrors FastAPI's own docs routes (with no root_path) so the docs policy
    can allow exactly their inline scripts by hash.
    """
    if not (app.docs_url and app.openapi_url):
        return []
    pages = [
        get_swagger_ui_html(
            openapi_url=app.openapi_url,
            title=f"{app.title} - Swagger UI",
            oauth2_redirect_url=app.swagger_ui_oauth2_redirect_url,
            init_oauth=app.swagger_ui_init_oauth,
            swagger_ui_parameters=app.swagger_ui_parameters,
        )
    ]
    if app.swagger_ui_oauth2_redirect_url:
        pages.append(get_swagger_ui_oauth2_redirect_html())
    return [bytes(page.body).decode() for page in pages]


def build_asgi_app(app: FastAPI) -> ASGIApp:
    """Wrap the FastAPI app in the outer layers the server runs behind.

    Order, outermost first: trusted proxy headers (only when
    TRUSTED_PROXY_IPS is set), the response security policy, request IDs,
    then the FastAPI app with its own middleware. The policy sees the scheme the
    proxy layer settled on, and covers every response the app produces.

    Forwarded headers are honoured only from the peers in TRUSTED_PROXY_IPS.
    uvicorn's own proxy handling is turned off (--no-proxy-headers) so this
    is the single forwarding layer.
    """
    trusted = parse_trusted_proxy_ips(get_settings().TRUSTED_PROXY_IPS)
    docs_paths = [
        path
        for path in (
            app.docs_url,
            app.swagger_ui_oauth2_redirect_url if app.docs_url else None,
            app.redoc_url,
        )
        if path
    ]
    asgi: ASGIApp = SecurityHeadersMiddleware(
        RequestIDMiddleware(app),
        docs_paths=docs_paths,
        docs_policy=docs_csp(inline_script_hashes(_docs_pages(app))),
    )
    if trusted:
        # uvicorn types ASGI apps more narrowly than Starlette; the protocol is the same.
        asgi = cast(ASGIApp, ProxyHeadersMiddleware(cast(Any, asgi), trusted_hosts=trusted))
    return asgi


app = build_asgi_app(create_app())
