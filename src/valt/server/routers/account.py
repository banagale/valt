"""Account management endpoints."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.database import get_db
from valt.server.middleware.jwt_auth import CurrentUser, get_current_user
from valt.server.models import DeletedTenant, Tenant, User
from valt.server.routers.auth import require_same_origin
from valt.server.schemas import NewPassword
from valt.server.services.passwords import hash_password, verify_password

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/account", tags=["account"])


# ---------------------------------------------------------------------------
# Response / request schemas (local to this module)
# ---------------------------------------------------------------------------


class TenantInfo(BaseModel):
    name: str
    slug: str
    plan: str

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
    email: EmailStr | None = None
    password: NewPassword | None = None
    current_password: str


class DeleteAccountResponse(BaseModel):
    message: str


class ExportResponse(BaseModel):
    account: AccountResponse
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
            plan=tenant.plan,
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
    """Update email or password. current_password is always required."""
    result = await db.execute(select(User).where(User.id == current_user.user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Verify current password before any changes
    if not verify_password(body.current_password, user.hashed_password):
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
        updates["hashed_password"] = hash_password(body.password)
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
            plan=tenant.plan,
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
    """Request account deletion. Schedules purge 30 days from now."""
    result = await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    now = datetime.now(UTC)
    purge_due = now + timedelta(days=30)

    deletion_record = DeletedTenant(
        original_tenant_id=tenant.id,
        slug=tenant.slug,
        owner_id=current_user.user_id,
        deletion_requested_at=now,
        purge_due_at=purge_due,
    )
    db.add(deletion_record)
    await db.commit()

    logger.info(
        "Account deletion requested: user=%s tenant=%s purge_due=%s",
        current_user.user_id,
        tenant.id,
        purge_due.isoformat(),
    )

    return DeleteAccountResponse(message="Account scheduled for deletion")


# ---------------------------------------------------------------------------
# GET /api/v1/account/export
# ---------------------------------------------------------------------------


@router.get("/export", response_model=ExportResponse)
async def export_account(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ExportResponse:
    """GDPR data export: returns account and tenant info."""
    result = await db.execute(select(User).where(User.id == current_user.user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    result = await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    account_data = AccountResponse(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        is_verified=user.is_verified,
        created_at=user.created_at,
        tenant=TenantInfo(
            name=tenant.name,
            slug=tenant.slug,
            plan=tenant.plan,
        ),
    )

    logger.info("Account data export: user=%s tenant=%s", current_user.user_id, tenant.id)

    return ExportResponse(
        account=account_data,
        exported_at=datetime.now(UTC),
    )
