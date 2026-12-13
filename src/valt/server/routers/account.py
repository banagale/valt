"""Account management endpoints."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.database import get_db
from valt.server.middleware.jwt_auth import CurrentUser, get_current_user
from valt.server.models import ApiKey, DeletedTenant, Tenant, User
from valt.server.routers.auth import require_same_origin
from valt.server.schemas import Email, NewPassword
from valt.server.services.passwords import hash_password_in_thread, verify_password_in_thread

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/account", tags=["account"])


# ---------------------------------------------------------------------------
# Response / request schemas (local to this module)
# ---------------------------------------------------------------------------


class TenantInfo(BaseModel):
    name: str
    slug: str

    model_config = {"from_attributes": True}


class AccountResponse(BaseModel):
    id: str
    email: str
    is_active: bool
    is_verified: bool
    created_at: datetime
    tenant: TenantInfo

    model_config = {"from_attributes": True}


class AccountUpdateRequest(BaseModel):
    email: Email | None = None
    password: NewPassword | None = None
    current_password: str


class DeleteAccountResponse(BaseModel):
    message: str


class ExportTenant(BaseModel):
    model_config = {"extra": "forbid"}

    name: str
    slug: str


class ExportAccount(BaseModel):
    model_config = {"extra": "forbid"}

    id: str
    email: str
    is_active: bool
    is_verified: bool
    created_at: datetime
    tenant: ExportTenant


class ExportResponse(BaseModel):
    model_config = {"extra": "forbid"}

    account: ExportAccount
    exported_at: datetime


# ---------------------------------------------------------------------------
# GET /api/v1/account
# ---------------------------------------------------------------------------


@router.get("", response_model=AccountResponse)
async def get_account(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AccountResponse:
    """Return the current user's profile and tenant info."""
    result = await db.execute(select(User).where(User.id == current_user.user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    result = await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    return AccountResponse(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        is_verified=user.is_verified,
        created_at=user.created_at,
        tenant=TenantInfo(
            name=tenant.name,
            slug=tenant.slug,
        ),
    )


# ---------------------------------------------------------------------------
# PATCH /api/v1/account
# ---------------------------------------------------------------------------


@router.patch("", response_model=AccountResponse)
async def update_account(
    body: AccountUpdateRequest,
    _csrf: None = Depends(require_same_origin),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AccountResponse:
    """Update email or password. current_password is always required.

    A password change signs out every session, including this one.
    """
    result = await db.execute(select(User).where(User.id == current_user.user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Verify current password before any changes
    if not await verify_password_in_thread(body.current_password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Current password is incorrect",
        )

    updates: dict = {}

    if body.email is not None and body.email != user.email:
        # Check for email collision
        result = await db.execute(select(User).where(User.email == body.email))
        if result.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email already in use",
            )
        updates["email"] = body.email
        logger.info("Account email update: user=%s", current_user.user_id)

    if body.password is not None:
        updates["hashed_password"] = await hash_password_in_thread(body.password)
        # Revoke every session, the caller's included; no replacement is issued.
        updates["token_version"] = User.token_version + 1
        logger.info("Account password update: user=%s", current_user.user_id)

    if updates:
        await db.execute(update(User).where(User.id == current_user.user_id).values(**updates))
        await db.commit()
        await db.refresh(user)

    result = await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    return AccountResponse(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        is_verified=user.is_verified,
        created_at=user.created_at,
        tenant=TenantInfo(
            name=tenant.name,
            slug=tenant.slug,
        ),
    )


# ---------------------------------------------------------------------------
# DELETE /api/v1/account
# ---------------------------------------------------------------------------


@router.delete("", response_model=DeleteAccountResponse)
async def delete_account(
    _csrf: None = Depends(require_same_origin),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DeleteAccountResponse:
    """Deactivate the account and record the deletion request for operator purge."""
    user_id = current_user.user_id
    result = await db.execute(select(User.id).where(User.id == user_id, User.is_active.is_(True)).with_for_update())
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")

    await db.execute(update(User).where(User.id == user_id).values(is_active=False))
    result = await db.execute(
        update(Tenant).where(Tenant.owner_id == user_id).values(is_active=False).returning(Tenant.id, Tenant.slug)
    )
    tenants = result.all()
    tenant_ids = [tenant.id for tenant in tenants]
    await db.execute(update(ApiKey).where(ApiKey.tenant_id.in_(tenant_ids)).values(is_active=False))

    # Start a fresh grace period even if there are requests from before deactivation was implemented.
    await db.execute(
        delete(DeletedTenant).where(DeletedTenant.original_tenant_id.in_(tenant_ids), DeletedTenant.purged_at.is_(None))
    )
    now = datetime.now(UTC)
    db.add_all(
        [
            DeletedTenant(original_tenant_id=tenant.id, slug=tenant.slug, owner_id=user_id, deletion_requested_at=now)
            for tenant in tenants
        ]
    )
    await db.commit()

    logger.info("Account deactivated: user=%s tenants=%d", user_id, len(tenants))
    return DeleteAccountResponse(
        message="Account deactivated. Its data is permanently deleted after the operator's grace period."
    )


# ---------------------------------------------------------------------------
# GET /api/v1/account/export
# ---------------------------------------------------------------------------


@router.get("/export", response_model=ExportResponse)
async def export_account(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ExportResponse:
    """Return account and tenant metadata as JSON."""
    result = await db.execute(select(User).where(User.id == current_user.user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    tenant_result = await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    tenant = tenant_result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    account_data = ExportAccount(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        is_verified=user.is_verified,
        created_at=user.created_at,
        tenant=ExportTenant(
            name=tenant.name,
            slug=tenant.slug,
        ),
    )

    logger.info("Account data export: user=%s tenant=%s", current_user.user_id, tenant.id)

    return ExportResponse(
        account=account_data,
        exported_at=datetime.now(UTC),
    )
