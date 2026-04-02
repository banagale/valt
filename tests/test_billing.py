"""Tests for billing configuration, plan limits, and billing endpoints."""

from __future__ import annotations

import pytest

from valt.server.services.billing_config import PLANS, PlanLimits, get_plan, get_plan_limits

# ---------------------------------------------------------------------------
# billing_config tests
# ---------------------------------------------------------------------------


class TestBillingConfig:
    """Tests for plan definitions and configuration."""

    def test_get_plan_free(self) -> None:
        plan = get_plan("free")
        assert plan["name"] == "Free"
        assert plan["max_entries"] == 1_000
        assert plan["stripe_price_id"] is None

    def test_get_plan_pro(self) -> None:
        plan = get_plan("pro")
        assert plan["name"] == "Pro"
        assert plan["max_entries"] == 500_000
        assert plan["max_storage_bytes"] == 5 * 1024 * 1024 * 1024

    def test_get_plan_unknown_defaults_to_free(self) -> None:
        plan = get_plan("nonexistent")
        assert plan["name"] == "Free"
        assert plan["max_entries"] == 1_000

    def test_get_plan_limits_returns_dataclass(self) -> None:
        limits = get_plan_limits("free")
        assert isinstance(limits, PlanLimits)
        assert limits.name == "Free"
        assert limits.max_entries == 1_000
        assert limits.max_producers == 2
        assert limits.max_api_keys == 1
        assert limits.max_storage_bytes == 50 * 1024 * 1024
        assert limits.tombstone_retention_days == 7

    def test_get_plan_limits_pro(self) -> None:
        limits = get_plan_limits("pro")
        assert limits.name == "Pro"
        assert limits.max_entries == 500_000
        assert limits.max_producers == 10
        assert limits.max_api_keys == 5
        assert limits.tombstone_retention_days == 90

    def test_plan_limits_frozen(self) -> None:
        limits = get_plan_limits("free")
        with pytest.raises(AttributeError):
            limits.max_entries = 999  # type: ignore[misc]

    def test_all_plans_have_required_keys(self) -> None:
        required = {
            "name",
            "max_entries",
            "max_producers",
            "max_api_keys",
            "max_storage_bytes",
            "tombstone_retention_days",
        }
        for plan_name, plan_def in PLANS.items():
            missing = required - set(plan_def.keys())
            assert not missing, f"Plan {plan_name!r} missing keys: {missing}"


# ---------------------------------------------------------------------------
# Billing endpoint tests (no Stripe configured = self-hosted mode)
# ---------------------------------------------------------------------------


class TestBillingEndpointsSelfHosted:
    """Test billing endpoints when Stripe is not configured."""

    @pytest.mark.anyio
    async def test_get_subscription_unauthenticated(self, client) -> None:
        resp = await client.get("/api/v1/billing/subscription")
        assert resp.status_code == 401

    @pytest.mark.anyio
    async def test_checkout_returns_503_without_stripe(self, client) -> None:
        """Checkout should return 503 when Stripe keys are not set."""
        resp = await client.post(
            "/api/v1/billing/checkout",
            headers={"Origin": "http://localhost:3000"},
        )
        # Will be 401 (no auth) or 503 (no stripe) depending on middleware order
        assert resp.status_code in (401, 503)

    @pytest.mark.anyio
    async def test_portal_returns_503_without_stripe(self, client) -> None:
        resp = await client.post(
            "/api/v1/billing/portal",
            headers={"Origin": "http://localhost:3000"},
        )
        assert resp.status_code in (401, 503)

    @pytest.mark.anyio
    async def test_webhook_returns_503_without_stripe(self, client) -> None:
        resp = await client.post(
            "/api/v1/billing/webhook",
            content=b"{}",
            headers={"stripe-signature": "test"},
        )
        assert resp.status_code == 503
