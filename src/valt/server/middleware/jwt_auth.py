from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import Depends, HTTPException, Request, status
from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.config import get_settings
from valt.server.database import get_db
from valt.server.models import Tenant, User

logger = logging.getLogger(__name__)

COOKIE_NAME = "valt_session"


@dataclass
class CurrentUser:
    """Resolved identity from JWT session auth."""

    user_id: str
    tenant_id: str
    email: str


def create_access_token(user_id: str, tenant_id: str) -> str:
    """Create a JWT access token for the given user and tenant."""
    settings = get_settings()
    expire = datetime.now(UTC) + timedelta(hours=settings.JWT_TOKEN_EXPIRE_HOURS)
    payload = {
        "sub": user_id,
        "tenant_id": tenant_id,
        "exp": expire,
    }
    return jwt.encode(payload, settings.API_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode and validate a JWT access token. Raises JWTError on failure."""
    settings = get_settings()
    return jwt.decode(token, settings.API_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> CurrentUser:
    """FastAPI dependency: authenticate via JWT Bearer header or httponly cookie."""
    token: str | None = None

    # Check Authorization header first (API/SDK usage)
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer ") and not auth_header[7:].startswith("vlt_"):
        token = auth_header[7:]

    # Fall back to cookie (dashboard/browser usage)
    if not token:
        token = request.cookies.get(COOKIE_NAME)

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    try:
        payload = decode_access_token(token)
    except JWTError as exc:
        logger.warning("JWT decode failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
        ) from exc

    user_id = payload.get("sub")
    tenant_id = payload.get("tenant_id")

    if not user_id or not tenant_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
        )

    # Verify user exists and is active
    result = await db.execute(
        select(User).where(User.id == user_id, User.is_active.is_(True))
    )
    user = result.scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )

    # Verify tenant exists, is active, and belongs to this user
    result = await db.execute(
        select(Tenant).where(Tenant.id == tenant_id, Tenant.is_active.is_(True))
    )
    tenant = result.scalar_one_or_none()

    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tenant not found or inactive",
        )

    if tenant.owner_id != user_id:
        logger.warning(
            "JWT tenant ownership mismatch: user=%s tenant=%s owner=%s",
            user_id,
            tenant_id,
            tenant.owner_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized for this tenant",
        )

    return CurrentUser(
        user_id=user_id,
        tenant_id=tenant_id,
        email=user.email,
    )
