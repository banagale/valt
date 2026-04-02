from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request, status
from passlib.hash import bcrypt
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.database import get_db
from valt.server.models import ApiKey

logger = logging.getLogger(__name__)


@dataclass
class AuthContext:
    """Resolved identity from API key authentication."""

    tenant_id: str
    key_id: str
    user_id: str | None = None


def _parse_api_key(authorization: str) -> tuple[str, str]:
    """Parse 'Bearer vlt_<key_id>_<secret>' and return (key_id, secret).

    Raises ValueError if the format is invalid.
    """
    if not authorization.startswith("Bearer "):
        raise ValueError("Authorization header must start with 'Bearer '")

    token = authorization[len("Bearer ") :]
    parts = token.split("_")

    # Expected: ["vlt", "<key_id>", "<secret>"]
    if len(parts) != 3 or parts[0] != "vlt":
        raise ValueError("Invalid API key format. Expected vlt_<key_id>_<secret>")

    return parts[1], parts[2]


async def get_api_key_auth(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> AuthContext:
    """FastAPI dependency: authenticate via API key in Authorization header."""
    authorization = request.headers.get("Authorization")
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
        )

    try:
        key_id, secret = _parse_api_key(authorization)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc

    # Look up the API key by key_id
    result = await db.execute(
        select(ApiKey).where(ApiKey.key_id == key_id, ApiKey.is_active.is_(True))
    )
    api_key = result.scalar_one_or_none()

    if api_key is None:
        logger.warning("API key lookup failed for key_id=%s", key_id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key",
        )

    # Verify the secret against the stored bcrypt hash
    if not bcrypt.verify(secret, api_key.key_hash):
        logger.warning("API key secret verification failed for key_id=%s", key_id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key",
        )

    # Update last_used_at
    await db.execute(
        update(ApiKey)
        .where(ApiKey.id == api_key.id)
        .values(last_used_at=datetime.now(UTC))
    )
    await db.commit()

    logger.info("Authenticated API key_id=%s for tenant=%s", key_id, api_key.tenant_id)

    return AuthContext(
        tenant_id=api_key.tenant_id,
        key_id=key_id,
    )
