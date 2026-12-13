from __future__ import annotations

import logging
import re
import secrets
from urllib.parse import urlparse
from uuid import UUID

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.config import get_settings
from valt.server.database import get_db
from valt.server.middleware.jwt_auth import COOKIE_NAME, CurrentUser, create_access_token, get_current_user
from valt.server.models import ApiKey, Tenant, User
from valt.server.schemas import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyResponse,
    LoginRequest,
    LoginResponse,
    RegisterRequest,
)
from valt.server.services.passwords import hash_password, verify_password
from valt.server.services.tenant import create_tenant

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _slugify(name: str) -> str:
    """Convert a name to a URL-safe slug."""
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = slug.strip("-")
    return slug or "tenant"


def _set_session_cookie(response: Response, token: str) -> None:
    """Set the authenticated session cookie."""
    settings = get_settings()
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.SESSION_COOKIE_SECURE,
        max_age=settings.JWT_TOKEN_EXPIRE_HOURS * 3600,
        path="/",
    )


async def require_same_origin(request: Request) -> None:
    """CSRF protection for cookie-authenticated mutation routes."""
    settings = get_settings()
    trusted = {
        f"{request.url.scheme}://{request.url.netloc}",
        *[o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()],
    }

    origin = request.headers.get("Origin")
    if origin is None:
        referer = request.headers.get("Referer")
        if referer:
            parsed = urlparse(referer)
            origin = f"{parsed.scheme}://{parsed.netloc}"

    if origin is None or origin not in trusted:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF validation failed")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> LoginResponse:
    """Register a new user account and create their tenant."""
    settings = get_settings()

    if not settings.ENABLE_REGISTRATION:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registration is currently disabled",
        )

    # Check for existing user
    result = await db.execute(select(User).where(User.email == body.email))
    if result.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )

    # Create user
    hashed = hash_password(body.password)
    user = User(email=body.email, hashed_password=hashed, token_version=0)
    db.add(user)
    await db.flush()  # Get user.id assigned

    # Create tenant
    slug = _slugify(body.email.split("@")[0])
    # Ensure slug uniqueness by appending random suffix
    slug = f"{slug}-{secrets.token_hex(4)}"
    tenant = await create_tenant(db, user_id=user.id, name=body.email.split("@")[0], slug=slug)

    await db.commit()

    logger.info("Registered user=%s tenant=%s", user.id, tenant.id)

    # Return JWT + set session cookie
    token = create_access_token(user_id=user.id, tenant_id=tenant.id, token_version=user.token_version)
    _set_session_cookie(response, token)
    return LoginResponse(access_token=token)


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


@router.post("/login")
async def login(
    body: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> LoginResponse:
    """Authenticate and return a JWT (also sets httponly cookie)."""
    result = await db.execute(select(User).where(User.email == body.email))
    user = result.scalar_one_or_none()

    if user is None or not verify_password(body.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated",
        )

    # Get the user's tenant
    result = await db.execute(select(Tenant).where(Tenant.owner_id == user.id, Tenant.is_active.is_(True)))
    tenant = result.scalar_one_or_none()

    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No active tenant found for user",
        )

    token = create_access_token(user_id=user.id, tenant_id=tenant.id, token_version=user.token_version)

    _set_session_cookie(response, token)

    logger.info("User logged in: user=%s tenant=%s", user.id, tenant.id)

    return LoginResponse(access_token=token)


# ---------------------------------------------------------------------------
# API Key Management (JWT auth required)
# ---------------------------------------------------------------------------


@router.post("/api-keys", status_code=status.HTTP_201_CREATED, response_model=ApiKeyCreated)
async def create_api_key(
    body: ApiKeyCreate,
    _csrf: None = Depends(require_same_origin),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ApiKeyCreated:
    """Create a new API key for the current user's tenant."""
    key_id = secrets.token_hex(8)  # 16 hex chars
    secret = secrets.token_hex(12)  # 24 hex chars
    full_key = f"vlt_{key_id}_{secret}"
    key_hash = bcrypt.hashpw(secret.encode(), bcrypt.gensalt(rounds=12)).decode()

    api_key = ApiKey(
        tenant_id=current_user.tenant_id,
        key_id=key_id,
        key_hash=key_hash,
        name=body.name,
    )
    db.add(api_key)
    await db.commit()
    await db.refresh(api_key)

    logger.info(
        "API key created: key_id=%s tenant=%s user=%s",
        key_id,
        current_user.tenant_id,
        current_user.user_id,
    )

    return ApiKeyCreated(
        id=UUID(api_key.id),
        key_id=api_key.key_id,
        name=api_key.name,
        created_at=api_key.created_at,
        last_used_at=api_key.last_used_at,
        full_key=full_key,
    )


@router.get("/api-keys", response_model=list[ApiKeyResponse])
async def list_api_keys(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[ApiKeyResponse]:
    """List all active API keys for the current user's tenant."""
    result = await db.execute(
        select(ApiKey).where(
            ApiKey.tenant_id == current_user.tenant_id,
            ApiKey.is_active.is_(True),
        )
    )
    keys = result.scalars().all()

    return [
        ApiKeyResponse(
            id=UUID(k.id),
            key_id=k.key_id,
            name=k.name,
            created_at=k.created_at,
            last_used_at=k.last_used_at,
        )
        for k in keys
    ]


@router.delete("/api-keys/{key_uuid}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(
    key_uuid: UUID,
    _csrf: None = Depends(require_same_origin),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Revoke an API key (set is_active=False)."""
    result = await db.execute(
        select(ApiKey).where(
            ApiKey.id == str(key_uuid),
            ApiKey.tenant_id == current_user.tenant_id,
        )
    )
    api_key = result.scalar_one_or_none()

    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found",
        )

    await db.execute(update(ApiKey).where(ApiKey.id == str(key_uuid)).values(is_active=False))
    await db.commit()

    logger.info(
        "API key revoked: key_id=%s tenant=%s user=%s",
        api_key.key_id,
        current_user.tenant_id,
        current_user.user_id,
    )
