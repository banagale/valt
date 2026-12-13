from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

import jwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.config import get_settings
from valt.server.database import get_db
from valt.server.models import Tenant, User

logger = logging.getLogger(__name__)

COOKIE_NAME = "valt_session"

# Sessions are signed with one fixed algorithm. Decoding names it explicitly,
# so a token claiming any other algorithm (including "none") is refused.
SESSION_ALGORITHM = "HS256"
REQUIRED_CLAIMS = ["sub", "tenant_id", "exp", "token_version"]


# Where the accepted session token came from. Browsers attach the cookie to
# cross-site requests on their own; they never add a Bearer header.
Credential = Literal["cookie", "bearer"]


@dataclass
class CurrentUser:
    """Resolved identity from JWT session auth."""

    user_id: str
    tenant_id: str
    email: str
    credential: Credential = "cookie"


class InvalidSession(Exception):
    """A session token that does not authorize a request."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def create_access_token(user_id: str, tenant_id: str, token_version: int) -> str:
    """Create a JWT access token for the given user and tenant.

    ``token_version`` is the user's current ``users.token_version``. Bumping it
    (on a password change) revokes every token issued before.
    """
    settings = get_settings()
    expire = datetime.now(UTC) + timedelta(hours=settings.JWT_TOKEN_EXPIRE_HOURS)
    payload = {
        "sub": user_id,
        "tenant_id": tenant_id,
        "token_version": token_version,
        "exp": expire,
    }
    return jwt.encode(payload, settings.API_SECRET_KEY, algorithm=SESSION_ALGORITHM)


def decode_access_token(token: str) -> dict[str, object]:
    """Decode and validate a JWT access token. Raises jwt.InvalidTokenError on failure."""
    settings = get_settings()
    return jwt.decode(
        token,
        settings.API_SECRET_KEY,
        algorithms=[SESSION_ALGORITHM],
        options={"require": REQUIRED_CLAIMS},
    )


async def resolve_session(db: AsyncSession, token: str, credential: Credential = "cookie") -> CurrentUser:
    """Resolve a session token to its user, or raise InvalidSession.

    Checks the signature and claims, that the user and tenant exist and are
    active, that the user owns the tenant, and that the token's version
    matches the user's current one.
    """
    try:
        payload = decode_access_token(token)
    except jwt.InvalidTokenError as exc:
        logger.warning("JWT decode failed: %s", exc)
        raise InvalidSession(status.HTTP_401_UNAUTHORIZED, "Invalid or expired session") from exc

    # PyJWT validates that the required subject claim is a string.
    user_id = cast(str, payload["sub"])
    tenant_id = payload["tenant_id"]
    token_version = payload["token_version"]

    if not user_id or not isinstance(tenant_id, str) or not tenant_id or not isinstance(token_version, int):
        raise InvalidSession(status.HTTP_401_UNAUTHORIZED, "Invalid token payload")

    # Verify user exists and is active
    result = await db.execute(select(User).where(User.id == user_id, User.is_active.is_(True)))
    user = result.scalar_one_or_none()

    if user is None:
        raise InvalidSession(status.HTTP_401_UNAUTHORIZED, "User not found or inactive")

    if user.token_version != token_version:
        raise InvalidSession(status.HTTP_401_UNAUTHORIZED, "Invalid or expired session")

    # Verify tenant exists, is active, and belongs to this user
    tenant_result = await db.execute(select(Tenant).where(Tenant.id == tenant_id, Tenant.is_active.is_(True)))
    tenant = tenant_result.scalar_one_or_none()

    if tenant is None:
        raise InvalidSession(status.HTTP_401_UNAUTHORIZED, "Tenant not found or inactive")

    if tenant.owner_id != user_id:
        logger.warning(
            "JWT tenant ownership mismatch: user=%s tenant=%s owner=%s",
            user_id,
            tenant_id,
            tenant.owner_id,
        )
        raise InvalidSession(status.HTTP_403_FORBIDDEN, "Not authorized for this tenant")

    return CurrentUser(
        user_id=user_id,
        tenant_id=tenant_id,
        email=user.email,
        credential=credential,
    )


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> CurrentUser:
    """FastAPI dependency: authenticate via JWT Bearer header or httponly cookie.

    A non-API-key Bearer header wins over the cookie; if it is invalid the
    request fails rather than falling back to the cookie.
    """
    token: str | None = None
    credential: Credential = "bearer"

    # Check Authorization header first (API/SDK usage)
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer ") and not auth_header[7:].startswith("vlt_"):
        token = auth_header[7:]

    # Fall back to cookie (dashboard/browser usage)
    if not token:
        token = request.cookies.get(COOKIE_NAME)
        credential = "cookie"

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    try:
        return await resolve_session(db, token, credential)
    except InvalidSession as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
