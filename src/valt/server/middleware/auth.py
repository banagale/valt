from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import bcrypt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.concurrency import run_in_threadpool

from valt.server.database import get_api_key_session_factory
from valt.server.models import ApiKey, Tenant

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
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_api_key_session_factory),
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

    active_tenant = select(Tenant.id).where(Tenant.id == ApiKey.tenant_id, Tenant.is_active.is_(True)).exists()
    async with session_factory() as db:
        result = await db.execute(
            select(ApiKey).where(ApiKey.key_id == key_id, ApiKey.is_active.is_(True), active_tenant)
        )
        api_key = result.scalar_one_or_none()

        if api_key is None:
            logger.warning("API key lookup failed for key_id=%s", key_id)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or revoked API key",
            )

        secret_bytes = secret.encode()
        if len(secret_bytes) > 72 or not await run_in_threadpool(
            bcrypt.checkpw, secret_bytes, api_key.key_hash.encode()
        ):
            logger.warning("API key secret verification failed for key_id=%s", key_id)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or revoked API key",
            )

        # Revocation can race verification. Only authenticate if the update still matches.
        usage_result = await db.execute(
            update(ApiKey)
            .where(
                ApiKey.id == api_key.id, ApiKey.is_active.is_(True), ApiKey.key_hash == api_key.key_hash, active_tenant
            )
            .values(last_used_at=func.greatest(ApiKey.last_used_at, datetime.now(UTC)))
            .returning(ApiKey.tenant_id)
        )
        tenant_id = usage_result.scalar_one_or_none()
        if tenant_id is None:
            logger.warning("API key changed during verification for key_id=%s", key_id)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or revoked API key",
            )
        await db.commit()

    logger.info("Authenticated API key_id=%s for tenant=%s", key_id, tenant_id)

    return AuthContext(
        tenant_id=tenant_id,
        key_id=key_id,
    )
