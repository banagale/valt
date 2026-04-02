"""Plan definitions and billing configuration for Valt."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class PlanLimits:
    """Enforced resource limits for a billing plan."""

    name: str
    max_entries: int
    max_producers: int
    max_api_keys: int
    max_storage_bytes: int
    tombstone_retention_days: int
    stripe_price_id: str | None


PLANS: dict[str, dict] = {
    "free": {
        "name": "Free",
        "max_entries": 1_000,
        "max_producers": 2,
        "max_api_keys": 1,
        "max_storage_bytes": 50 * 1024 * 1024,  # 50 MB
        "tombstone_retention_days": 7,
        "stripe_price_id": None,
    },
    "pro": {
        "name": "Pro",
        "price_monthly": 9,
        "max_entries": 500_000,
        "max_producers": 10,
        "max_api_keys": 5,
        "max_storage_bytes": 5 * 1024 * 1024 * 1024,  # 5 GB
        "tombstone_retention_days": 90,
        "stripe_price_id": "",  # Populated from env at runtime
    },
}


def get_plan(plan_name: str) -> dict:
    """Return plan definition dict. Defaults to free if unknown."""
    plan = PLANS.get(plan_name, PLANS["free"]).copy()
    if plan_name == "pro":
        plan["stripe_price_id"] = os.environ.get("STRIPE_PRO_PRICE_ID", "")
    return plan


def get_plan_limits(plan_name: str) -> PlanLimits:
    """Return a PlanLimits dataclass for the given plan."""
    plan = get_plan(plan_name)
    return PlanLimits(
        name=plan["name"],
        max_entries=plan["max_entries"],
        max_producers=plan["max_producers"],
        max_api_keys=plan["max_api_keys"],
        max_storage_bytes=plan["max_storage_bytes"],
        tombstone_retention_days=plan["tombstone_retention_days"],
        stripe_price_id=plan.get("stripe_price_id"),
    )
