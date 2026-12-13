from __future__ import annotations

import logging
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
from valt.server.models import ApiKey
from valt.server.schemas import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyResponse,
    LoginRequest,
    LoginResponse,
    RegisterRequest,
)
from valt.server.services import identity

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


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


async def get_current_user_for_mutation(
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """get_current_user for unsafe API routes, with CSRF protection for cookie sessions.

    A cookie-authenticated request must come from a trusted Origin or
    Referer. A Bearer JWT is exempt: browsers never attach one on their own,
    so a cross-site page cannot make the request carry it.
    """
    if current_user.credential == "cookie":
        await require_same_origin(request)
    return current_user


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> LoginResponse:
    """Register a new user account and create their tenant.

    Open until the first account exists, then only while REGISTRATION_ENABLED is true.
    """
    try:
        user, tenant = await identity.register_user(db, body.email, body.password)
    except identity.RegistrationClosed as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registration is currently disabled",
        ) from exc
    except identity.EmailAlreadyRegistered as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        ) from exc
    except identity.InvalidRegistration as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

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
    user = await identity.authenticate(db, body.email, body.password)

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated",
        )

    tenant = await identity.active_tenant(db, user)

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
    response: Response,
    current_user: CurrentUser = Depends(get_current_user_for_mutation),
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

    # The response carries the only copy of the full key.
    response.headers["Cache-Control"] = "no-store"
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
    current_user: CurrentUser = Depends(get_current_user_for_mutation),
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
