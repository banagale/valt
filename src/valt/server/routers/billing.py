"""Stripe billing endpoints for Valt."""

from __future__ import annotations

import logging
from typing import Any

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from valt.server.config import get_settings
from valt.server.database import get_db
from valt.server.middleware.jwt_auth import CurrentUser, get_current_user
from valt.server.models import Tenant
from valt.server.routers.auth import require_same_origin
from valt.server.services.billing_config import get_plan, get_plan_limits

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/billing", tags=["billing"])


def _require_stripe_configured() -> None:
    """Raise 503 if Stripe keys are not configured (self-hosted mode)."""
    settings = get_settings()
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Billing is not configured on this instance",
        )


def _get_stripe_api_key() -> str:
    """Return the Stripe secret key from settings."""
    settings = get_settings()
    return settings.STRIPE_SECRET_KEY


# ---------------------------------------------------------------------------
# POST /checkout - Create a Stripe Checkout session
# ---------------------------------------------------------------------------


@router.post("/checkout")
async def create_checkout_session(
    request: Request,
    _csrf: None = Depends(require_same_origin),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create a Stripe Checkout session for upgrading to Pro."""
    _require_stripe_configured()

    result = await db.execute(
        select(Tenant).where(Tenant.id == current_user.tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    if tenant.plan == "pro":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Already on Pro plan",
        )

    pro_plan = get_plan("pro")
    price_id = pro_plan.get("stripe_price_id")
    if not price_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Pro plan price not configured",
        )

    settings = get_settings()
    origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
    base_url = origins[0] if origins else "http://localhost:3000"

    # Create or reuse Stripe customer
    customer_id = tenant.stripe_customer_id
    if not customer_id:
        customer = await run_in_threadpool(
            stripe.Customer.create,
            email=current_user.email,
            metadata={"tenant_id": tenant.id, "valt_plan": "pro"},
            api_key=_get_stripe_api_key(),
        )
        customer_id = customer.id
        await db.execute(
            update(Tenant)
            .where(Tenant.id == tenant.id)
            .values(stripe_customer_id=customer_id)
        )
        await db.commit()

    session = await run_in_threadpool(
        stripe.checkout.Session.create,
        customer=customer_id,
        mode="subscription",
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=f"{base_url}/settings/billing?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base_url}/settings/billing?cancelled=true",
        metadata={"tenant_id": tenant.id},
        api_key=_get_stripe_api_key(),
    )

    logger.info(
        "Checkout session created: tenant=%s session=%s",
        tenant.id,
        session.id,
    )

    return {"checkout_url": session.url}


# ---------------------------------------------------------------------------
# POST /portal - Create a Stripe Customer Portal session
# ---------------------------------------------------------------------------


@router.post("/portal")
async def create_portal_session(
    request: Request,
    _csrf: None = Depends(require_same_origin),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create a Stripe Customer Portal session for managing subscription."""
    _require_stripe_configured()

    result = await db.execute(
        select(Tenant).where(Tenant.id == current_user.tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    if not tenant.stripe_customer_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No billing account found. Subscribe to a plan first.",
        )

    settings = get_settings()
    origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
    base_url = origins[0] if origins else "http://localhost:3000"

    session = await run_in_threadpool(
        stripe.billing_portal.Session.create,
        customer=tenant.stripe_customer_id,
        return_url=f"{base_url}/settings/billing",
        api_key=_get_stripe_api_key(),
    )

    logger.info(
        "Portal session created: tenant=%s customer=%s",
        tenant.id,
        tenant.stripe_customer_id,
    )

    return {"portal_url": session.url}


# ---------------------------------------------------------------------------
# GET /subscription - Current subscription info
# ---------------------------------------------------------------------------


@router.get("/subscription")
async def get_subscription(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return current plan info, limits, and usage for the tenant."""
    result = await db.execute(
        select(Tenant).where(Tenant.id == current_user.tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    limits = get_plan_limits(tenant.plan)

    return {
        "plan": tenant.plan,
        "plan_name": limits.name,
        "limits": {
            "max_entries": limits.max_entries,
            "max_producers": limits.max_producers,
            "max_api_keys": limits.max_api_keys,
            "max_storage_bytes": limits.max_storage_bytes,
            "tombstone_retention_days": limits.tombstone_retention_days,
        },
        "usage": {
            "entries": tenant.entry_count,
            "storage_bytes": tenant.storage_bytes,
        },
        "stripe_customer_id": tenant.stripe_customer_id,
        "has_billing": bool(get_settings().STRIPE_SECRET_KEY),
    }


# ---------------------------------------------------------------------------
# POST /webhook - Stripe webhook handler
# ---------------------------------------------------------------------------


@router.post("/webhook")
async def stripe_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Handle Stripe webhook events. No auth required (verified by signature)."""
    settings = get_settings()
    if not settings.STRIPE_SECRET_KEY or not settings.STRIPE_WEBHOOK_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook not configured",
        )

    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")

    if not sig_header:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing stripe-signature header",
        )

    try:
        event = stripe.Webhook.construct_event(
            payload,
            sig_header,
            settings.STRIPE_WEBHOOK_SECRET,
        )
    except stripe.SignatureVerificationError as exc:
        logger.warning("Webhook signature verification failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid signature",
        ) from exc

    event_type = event["type"]
    logger.info("Stripe webhook received: type=%s id=%s", event_type, event["id"])

    if event_type == "checkout.session.completed":
        await _handle_checkout_completed(event, db)
    elif event_type == "customer.subscription.updated":
        await _handle_subscription_updated(event, db)
    elif event_type == "customer.subscription.deleted":
        await _handle_subscription_deleted(event, db)
    elif event_type == "invoice.payment_failed":
        await _handle_payment_failed(event, db)
    else:
        logger.debug("Unhandled webhook event type: %s", event_type)

    return {"status": "ok"}


def _event_object(event: Any) -> dict[str, Any]:
    """Return event.data.object as a plain dict.

    stripe.Webhook.construct_event returns StripeObject instances, which
    support item access but have no dict-style ``.get`` (stripe >= 15).
    """
    obj = event["data"]["object"]
    if hasattr(obj, "to_dict"):
        return dict(obj.to_dict())
    return dict(obj)


async def _handle_checkout_completed(event: dict, db: AsyncSession) -> None:
    """Handle checkout.session.completed: upgrade tenant to pro."""
    session = _event_object(event)
    tenant_id = (session.get("metadata") or {}).get("tenant_id")
    customer_id = session.get("customer")

    if not tenant_id:
        logger.warning("Checkout completed but no tenant_id in metadata")
        return

    await db.execute(
        update(Tenant)
        .where(Tenant.id == tenant_id)
        .values(plan="pro", stripe_customer_id=customer_id)
    )
    await db.commit()
    logger.info("Tenant upgraded to pro: tenant=%s customer=%s", tenant_id, customer_id)


async def _handle_subscription_updated(event: dict, db: AsyncSession) -> None:
    """Handle customer.subscription.updated: sync plan status."""
    subscription = _event_object(event)
    customer_id = subscription.get("customer")
    sub_status = subscription.get("status")

    if not customer_id:
        return

    result = await db.execute(
        select(Tenant).where(Tenant.stripe_customer_id == customer_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        logger.warning("Subscription updated for unknown customer: %s", customer_id)
        return

    # If subscription is active, ensure pro plan
    if sub_status in ("active", "trialing"):
        if tenant.plan != "pro":
            await db.execute(
                update(Tenant).where(Tenant.id == tenant.id).values(plan="pro")
            )
            await db.commit()
            logger.info("Tenant plan synced to pro: tenant=%s", tenant.id)
    elif sub_status in ("past_due", "unpaid"):
        logger.warning(
            "Subscription payment issue: tenant=%s status=%s",
            tenant.id,
            sub_status,
        )


async def _handle_subscription_deleted(event: dict, db: AsyncSession) -> None:
    """Handle customer.subscription.deleted: downgrade tenant to free."""
    subscription = _event_object(event)
    customer_id = subscription.get("customer")

    if not customer_id:
        return

    result = await db.execute(
        select(Tenant).where(Tenant.stripe_customer_id == customer_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        logger.warning("Subscription deleted for unknown customer: %s", customer_id)
        return

    await db.execute(
        update(Tenant).where(Tenant.id == tenant.id).values(plan="free")
    )
    await db.commit()
    logger.info("Tenant downgraded to free: tenant=%s", tenant.id)


async def _handle_payment_failed(event: dict, db: AsyncSession) -> None:
    """Handle invoice.payment_failed: log the failure."""
    invoice = _event_object(event)
    customer_id = invoice.get("customer")

    result = await db.execute(
        select(Tenant).where(Tenant.stripe_customer_id == customer_id)
    )
    tenant = result.scalar_one_or_none()
    tenant_id = tenant.id if tenant else "unknown"

    logger.warning(
        "Payment failed: tenant=%s customer=%s invoice=%s",
        tenant_id,
        customer_id,
        invoice.get("id"),
    )
