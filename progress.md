# Implementation Progress

Last updated: 2026-04-02

## Completed
- [x] Step 1: Read existing code (auth, schemas, tenant service, models, database, main)
- [x] Step 2: Create tenant_schema.py service helper
- [x] Step 3: Create sync router (push, pull, status endpoints)
- [x] Step 4: Create search router (full-text search endpoint)
- [x] Step 5: Update main.py to include new routers
- [x] Step 6: Fix lint errors (unused imports, ternary suggestion)
- [x] Step 7: Verify all imports resolve and tests pass
- [x] Step 8: Create rate_limit.py middleware (token bucket, per-IP per-endpoint)
- [x] Step 9: Create request_id.py middleware (X-Request-ID passthrough/generation)
- [x] Step 10: Update main.py with rate limit, request ID, and security header middleware
- [x] Step 11: Create .github/workflows/ci.yml (lint+test and migration-smoke jobs)

- [x] Step 12: Add stripe_customer_id to Tenant model
- [x] Step 13: Create billing_config.py with plan definitions and PlanLimits dataclass
- [x] Step 14: Create plan_limits.py with check_push_limits enforcement
- [x] Step 15: Create billing router (checkout, portal, subscription, webhook)
- [x] Step 16: Update main.py and conftest.py to include billing router
- [x] Step 17: Add plan limit check to sync_push (before advisory lock)
- [x] Step 18: Create scripts/stripe_setup.py for Stripe product/price creation
- [x] Step 19: Write billing tests (15 tests, all passing)

## In Progress
- (none)

## Blocked
- (none)

## Files Modified
- src/valt/server/services/tenant_schema.py (new file)
- src/valt/server/routers/sync.py (new file, then modified for plan limits)
- src/valt/server/routers/search.py (new file)
- src/valt/server/main.py (added router imports and includes; added middleware; added billing router)
- src/valt/server/middleware/rate_limit.py (new file)
- src/valt/server/middleware/request_id.py (new file)
- .github/workflows/ci.yml (new file)
- src/valt/server/models.py (added stripe_customer_id to Tenant)
- src/valt/server/services/billing_config.py (new file)
- src/valt/server/services/plan_limits.py (new file)
- src/valt/server/routers/billing.py (new file)
- scripts/stripe_setup.py (new file)
- tests/test_billing.py (new file)
- tests/conftest.py (added billing router to test app)

## Notes
- All raw SQL uses f-strings for schema names, which is safe because schema_name is validated at tenant creation to only contain [a-z0-9_]
- Advisory lock uses SHA-256 hash of tenant_id truncated to int64
- The metadata parameter in SQL bindings uses JSONB cast via SQLAlchemy's text() binding
- Middleware registration order in FastAPI/Starlette is last-registered = outermost. Security headers use @app.middleware decorator (runs outermost), then RequestID, RateLimit, CORS inward.
- Stripe billing: self-hosted mode (no Stripe keys) returns 503 on mutation endpoints, GET /subscription still works showing has_billing: false
- Webhook endpoint uses no auth, verified by Stripe signature
- Plan limit check runs before advisory lock acquisition in sync_push
