"""Per-endpoint rate limiting middleware."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp


@dataclass
class RateBucket:
    tokens: float
    max_tokens: float
    refill_rate: float
    last_refill: float = field(default_factory=time.monotonic)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Token bucket rate limiter per client IP per endpoint group."""

    # Rate limits: (max_tokens, refill_per_second)
    LIMITS = {
        "/api/v1/auth/register": (5, 5 / 60),    # 5 per minute
        "/api/v1/auth/login": (10, 10 / 60),      # 10 per minute
        "/cloud/register": (5, 5 / 60),           # 5 per minute
        "/cloud/login": (10, 10 / 60),            # 10 per minute
        "/api/v1/sync/push": (60, 1),             # 60 per minute
        "/api/v1/sync/pull": (120, 2),            # 120 per minute
        "/api/v1/search": (30, 0.5),              # 30 per minute
    }

    # Dashboard form routes: only the form submission counts, not the page
    # render (a failed login redirects back to GET /cloud/login).
    POST_ONLY = frozenset({"/cloud/register", "/cloud/login"})

    # Seconds between sweeps that drop idle buckets.
    SWEEP_INTERVAL = 60.0

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)
        self.buckets: dict[str, RateBucket] = {}
        self._last_sweep = time.monotonic()

    def _sweep(self, now: float) -> None:
        """Drop buckets that have fully refilled.

        A full bucket behaves exactly like a missing one, so the dict is
        bounded by the clients seen within the longest refill window.
        """
        self._last_sweep = now
        idle = [
            key
            for key, b in self.buckets.items()
            if b.tokens + (now - b.last_refill) * b.refill_rate >= b.max_tokens
        ]
        for key in idle:
            del self.buckets[key]

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path

        # Find matching rate limit
        matched = None
        for prefix, config in self.LIMITS.items():
            if path.startswith(prefix):
                matched = prefix
                limit = config
                break

        if matched is None or (matched in self.POST_ONLY and request.method != "POST"):
            return await call_next(request)

        max_tokens, refill_rate = limit
        client_ip = request.client.host if request.client else "unknown"
        # Key on the matched prefix, never the raw path: a caller must not
        # get a fresh bucket (or grow the dict) by varying the path suffix.
        key = f"{client_ip}:{matched}"

        now = time.monotonic()
        if now - self._last_sweep >= self.SWEEP_INTERVAL:
            self._sweep(now)

        bucket = self.buckets.get(key)
        if bucket is None:
            bucket = RateBucket(
                tokens=float(max_tokens),
                max_tokens=float(max_tokens),
                refill_rate=refill_rate,
                last_refill=now,
            )
            self.buckets[key] = bucket
        elapsed = now - bucket.last_refill
        bucket.tokens = min(max_tokens, bucket.tokens + elapsed * refill_rate)
        bucket.last_refill = now

        if bucket.tokens < 1:
            # Raising HTTPException here would surface as a 500: exceptions
            # raised inside BaseHTTPMiddleware bypass FastAPI's handlers.
            retry_after = max(1, math.ceil((1 - bucket.tokens) / refill_rate))
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded"},
                headers={"Retry-After": str(retry_after)},
            )

        bucket.tokens -= 1
        response = await call_next(request)
        return response
