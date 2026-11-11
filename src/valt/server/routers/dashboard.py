from __future__ import annotations

import logging
import secrets
from pathlib import Path
from uuid import UUID

import bcrypt
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from jose import JWTError
from sqlalchemy import select, update
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.config import get_settings
from valt.server.database import get_db
from valt.server.middleware.jwt_auth import (
    COOKIE_NAME,
    CurrentUser,
    create_access_token,
    decode_access_token,
)
from valt.server.models import ApiKey, Device, Tenant, User
from valt.server.routers.auth import _set_session_cookie, _slugify, require_same_origin
from valt.server.services.passwords import hash_password, password_problem, verify_password
from valt.server.services.tenant import create_tenant
from valt.server.services.tenant_schema import validate_schema_name

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/cloud", tags=["dashboard"])

_TEMPLATES_DIR = Path(__file__).parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_optional_user(
    request: Request,
    db: AsyncSession,
) -> CurrentUser | None:
    """Return the current user from cookie, or None if not authenticated."""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    try:
        payload = decode_access_token(token)
    except JWTError:
        return None

    user_id = payload.get("sub")
    tenant_id = payload.get("tenant_id")
    if not user_id or not tenant_id:
        return None

    # Re-validate that the JWT's tenant_id still belongs to this user AND
    # that both user and tenant are active. Without this re-check, sessions
    # outlive tenant ownership changes / deactivations: a JWT issued before
    # the tenant was disabled would continue to authorize dashboard actions
    # against that tenant's data.
    result = await db.execute(
        select(User, Tenant)
        .join(Tenant, Tenant.owner_id == User.id)
        .where(
            User.id == user_id,
            User.is_active.is_(True),
            Tenant.id == tenant_id,
            Tenant.is_active.is_(True),
        )
    )
    row = result.one_or_none()
    if row is None:
        return None
    user, _tenant = row

    return CurrentUser(user_id=user_id, tenant_id=tenant_id, email=user.email)


def _login_redirect() -> RedirectResponse:
    return RedirectResponse(url="/cloud/login", status_code=302)


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str | None = None) -> HTMLResponse:
    """Render the login page."""
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "cloud/login.html",
        {
            "error": error,
            "enable_registration": settings.ENABLE_REGISTRATION,
        },
    )


@router.post("/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    _csrf: None = Depends(require_same_origin),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Handle login form submission."""
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()

    if user is None or not verify_password(password, user.hashed_password):
        logger.info("Failed login attempt for email=%s", email)
        settings = get_settings()
        return templates.TemplateResponse(
        request,
        "cloud/login.html",
        {
                "error": "Invalid email or password.",
                "enable_registration": settings.ENABLE_REGISTRATION,
            },
            status_code=401,
        )

    if not user.is_active:
        settings = get_settings()
        return templates.TemplateResponse(
        request,
        "cloud/login.html",
        {
                "error": "Account is deactivated.",
                "enable_registration": settings.ENABLE_REGISTRATION,
            },
            status_code=403,
        )

    result = await db.execute(
        select(Tenant).where(Tenant.owner_id == user.id, Tenant.is_active.is_(True))
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        settings = get_settings()
        return templates.TemplateResponse(
        request,
        "cloud/login.html",
        {
                "error": "No active tenant found for account.",
                "enable_registration": settings.ENABLE_REGISTRATION,
            },
            status_code=500,
        )

    token = create_access_token(user_id=user.id, tenant_id=tenant.id)
    response = RedirectResponse(url="/cloud/settings", status_code=302)
    _set_session_cookie(response, token)
    logger.info("Dashboard login: user=%s", user.id)
    return response


# ---------------------------------------------------------------------------
# Register
# ---------------------------------------------------------------------------


@router.get("/register", response_class=HTMLResponse)
async def register_page(request: Request) -> HTMLResponse:
    """Render the registration page."""
    settings = get_settings()
    if not settings.ENABLE_REGISTRATION:
        return RedirectResponse(url="/cloud/login", status_code=302)
    return templates.TemplateResponse(
        request,
        "cloud/register.html",
        {"error": None},
    )


@router.post("/register", response_class=HTMLResponse)
async def register_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    _csrf: None = Depends(require_same_origin),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Handle registration form submission."""
    settings = get_settings()
    if not settings.ENABLE_REGISTRATION:
        return RedirectResponse(url="/cloud/login", status_code=302)

    def _error(msg: str) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "cloud/register.html",
            {"error": msg},
            status_code=400,
        )

    problem = password_problem(password)
    if problem is not None:
        return _error(problem)

    if password != confirm_password:
        return _error("Passwords do not match.")

    result = await db.execute(select(User).where(User.email == email))
    if result.scalar_one_or_none() is not None:
        return _error("Email is already registered.")

    hashed = hash_password(password)
    user = User(email=email, hashed_password=hashed)
    db.add(user)
    await db.flush()

    slug = _slugify(email.split("@")[0])
    slug = f"{slug}-{secrets.token_hex(4)}"
    tenant = await create_tenant(db, user_id=user.id, name=email.split("@")[0], slug=slug)
    await db.commit()

    logger.info("Dashboard registration: user=%s tenant=%s", user.id, tenant.id)

    token = create_access_token(user_id=user.id, tenant_id=tenant.id)
    response = RedirectResponse(url="/cloud/settings", status_code=302)
    _set_session_cookie(response, token)
    return response


# ---------------------------------------------------------------------------
# Logout
# ---------------------------------------------------------------------------


@router.post("/logout")
async def logout(
    request: Request,
    _csrf: None = Depends(require_same_origin),
) -> RedirectResponse:
    """Clear session cookie and redirect to login."""
    response = RedirectResponse(url="/cloud/login", status_code=302)
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return response


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the settings page (auth required)."""
    current_user = await _get_optional_user(request, db)
    if current_user is None:
        return _login_redirect()

    result = await db.execute(
        select(ApiKey).where(
            ApiKey.tenant_id == current_user.tenant_id,
            ApiKey.is_active.is_(True),
        )
    )
    api_keys = result.scalars().all()

    return templates.TemplateResponse(
        request,
        "cloud/settings.html",
        {
            "current_user": current_user,
            "api_keys": api_keys,
            "new_key": None,
        },
    )


@router.post("/settings/api-keys", response_class=HTMLResponse)
async def create_api_key(
    request: Request,
    name: str = Form(...),
    _csrf: None = Depends(require_same_origin),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """htmx endpoint: create a new API key and return updated key list HTML."""
    current_user = await _get_optional_user(request, db)
    if current_user is None:
        return HTMLResponse(content="<p>Not authenticated</p>", status_code=401)

    key_id = secrets.token_hex(8)
    secret = secrets.token_hex(12)
    full_key = f"vlt_{key_id}_{secret}"
    key_hash = bcrypt.hashpw(secret.encode(), bcrypt.gensalt(rounds=12)).decode()

    api_key = ApiKey(
        tenant_id=current_user.tenant_id,
        key_id=key_id,
        key_hash=key_hash,
        name=name.strip() or "Unnamed",
    )
    db.add(api_key)
    await db.commit()
    await db.refresh(api_key)

    logger.info(
        "Dashboard API key created: key_id=%s tenant=%s",
        key_id,
        current_user.tenant_id,
    )

    result = await db.execute(
        select(ApiKey).where(
            ApiKey.tenant_id == current_user.tenant_id,
            ApiKey.is_active.is_(True),
        )
    )
    api_keys = result.scalars().all()

    return templates.TemplateResponse(
        request,
        "partials/api_keys_section.html",
        {
            "api_keys": api_keys,
            "new_key": {"full_key": full_key, "name": api_key.name},
        },
    )


@router.delete("/settings/api-keys/{key_uuid}", response_class=HTMLResponse)
async def revoke_api_key(
    key_uuid: UUID,
    request: Request,
    _csrf: None = Depends(require_same_origin),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """htmx endpoint: revoke an API key and return updated key list HTML."""
    current_user = await _get_optional_user(request, db)
    if current_user is None:
        return HTMLResponse(content="<p>Not authenticated</p>", status_code=401)

    result = await db.execute(
        select(ApiKey).where(
            ApiKey.id == str(key_uuid),
            ApiKey.tenant_id == current_user.tenant_id,
        )
    )
    api_key = result.scalar_one_or_none()

    if api_key is None:
        return HTMLResponse(content="<p>Key not found</p>", status_code=404)

    # Carry the tenant scope into the UPDATE statement itself, not just the
    # SELECT above. This protects against future refactors that drop the
    # SELECT and against time-of-check / time-of-use windows where a key's
    # tenant_id could be reassigned between SELECT and UPDATE.
    await db.execute(
        update(ApiKey)
        .where(
            ApiKey.id == str(key_uuid),
            ApiKey.tenant_id == current_user.tenant_id,
        )
        .values(is_active=False)
    )
    await db.commit()

    logger.info(
        "Dashboard API key revoked: key_id=%s tenant=%s",
        api_key.key_id,
        current_user.tenant_id,
    )

    result = await db.execute(
        select(ApiKey).where(
            ApiKey.tenant_id == current_user.tenant_id,
            ApiKey.is_active.is_(True),
        )
    )
    api_keys = result.scalars().all()

    return templates.TemplateResponse(
        request,
        "partials/api_keys_section.html",
        {
            "api_keys": api_keys,
            "new_key": None,
        },
    )


# ---------------------------------------------------------------------------
# Billing
# ---------------------------------------------------------------------------


@router.get("/billing", response_class=HTMLResponse)
async def billing_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the billing page (auth required)."""
    current_user = await _get_optional_user(request, db)
    if current_user is None:
        return _login_redirect()

    settings = get_settings()

    result = await db.execute(
        select(Tenant).where(Tenant.id == current_user.tenant_id)
    )
    tenant = result.scalar_one_or_none()
    plan = tenant.plan if tenant else "free"

    return templates.TemplateResponse(
        request,
        "cloud/billing.html",
        {
            "current_user": current_user,
            "plan": plan,
            "self_hosted": settings.SELF_HOSTED,
            "stripe_enabled": bool(settings.STRIPE_SECRET_KEY),
        },
    )


# ---------------------------------------------------------------------------
# Sync Status
# ---------------------------------------------------------------------------


@router.get("/sync", response_class=HTMLResponse)
async def sync_status_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the sync status page (auth required)."""
    current_user = await _get_optional_user(request, db)
    if current_user is None:
        return _login_redirect()

    # Fetch tenant to get schema name
    result = await db.execute(
        select(Tenant).where(Tenant.id == current_user.tenant_id)
    )
    tenant = result.scalar_one_or_none()

    sync_stats = {
        "total_entries": 0,
        "entries_by_producer": {},
        "entries_by_kind": {},
        "highest_change_seq": 0,
    }
    devices: list = []

    if tenant:
        schema = validate_schema_name(tenant.schema_name)
        try:
            total_result = await db.execute(
                sa_text(f'SELECT COUNT(*) FROM "{schema}".entries WHERE is_deleted = false')
            )
            sync_stats["total_entries"] = total_result.scalar() or 0

            by_producer = await db.execute(
                sa_text(
                    f'SELECT producer, COUNT(*) FROM "{schema}".entries'
                    f' WHERE is_deleted = false GROUP BY producer ORDER BY producer'
                )
            )
            sync_stats["entries_by_producer"] = {
                row[0]: row[1] for row in by_producer.fetchall()
            }

            by_kind = await db.execute(
                sa_text(
                    f'SELECT kind, COUNT(*) FROM "{schema}".entries'
                    f' WHERE is_deleted = false GROUP BY kind ORDER BY kind'
                )
            )
            sync_stats["entries_by_kind"] = {
                row[0]: row[1] for row in by_kind.fetchall()
            }

            max_seq = await db.execute(
                sa_text(f'SELECT COALESCE(MAX(change_seq), 0) FROM "{schema}".entries')
            )
            sync_stats["highest_change_seq"] = max_seq.scalar() or 0

        except Exception as exc:
            logger.warning("Sync stats query failed: %s", exc)

        # Fetch devices
        device_result = await db.execute(
            select(Device).where(Device.tenant_id == current_user.tenant_id)
        )
        devices = list(device_result.scalars().all())

    return templates.TemplateResponse(
        request,
        "cloud/sync_status.html",
        {
            "current_user": current_user,
            "sync_stats": sync_stats,
            "devices": devices,
        },
    )
