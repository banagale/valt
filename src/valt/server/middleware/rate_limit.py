"""Per-endpoint rate limiting middleware."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response


@dataclass
class RateBucket:
    tokens: float
    last_refill: float = field(default_factory=time.monotonic)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Token bucket rate limiter per client IP per endpoint group."""

    # Rate limits: (max_tokens, refill_per_second)
    LIMITS = {
        "/api/v1/auth/register": (5, 5 / 60),    # 5 per minute
        "/api/v1/auth/login": (10, 10 / 60),      # 10 per minute
        "/api/v1/sync/push": (60, 1),             # 60 per minute
        "/api/v1/sync/pull": (120, 2),            # 120 per minute
        "/api/v1/search": (30, 0.5),              # 30 per minute
    }

    def __init__(self, app):
        super().__init__(app)
        self.buckets: dict[str, RateBucket] = {}

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path

        # Find matching rate limit
        limit = None
        for prefix, config in self.LIMITS.items():
            if path.startswith(prefix):
                limit = config
                break

        if limit is None:
            return await call_next(request)

        max_tokens, refill_rate = limit
        client_ip = request.client.host if request.client else "unknown"
        key = f"{client_ip}:{path}"

        bucket = self.buckets.get(key)
        if bucket is None:
            bucket = RateBucket(tokens=float(max_tokens))
            self.buckets[key] = bucket
        now = time.monotonic()
        elapsed = now - bucket.last_refill
        bucket.tokens = min(max_tokens, bucket.tokens + elapsed * refill_rate)
        bucket.last_refill = now

        if bucket.tokens < 1:
            raise HTTPException(status_code=429, detail="Rate limit exceeded")

        bucket.tokens -= 1
        response = await call_next(request)
        return response
