"""HTTP transport layer: request helper with error mapping."""

from __future__ import annotations

from typing import Any

import httpx

from valt.client.exceptions import (
    ValtAuthError,
    ValtConflictError,
    ValtConnectionError,
    ValtError,
    ValtForbiddenError,
    ValtNotFoundError,
    ValtPlanLimitError,
    ValtRateLimitError,
    ValtServerError,
    ValtStaleCursorError,
    ValtValidationError,
)


def request(
    client: httpx.Client,
    method: str,
    url: str,
    **kwargs: Any,
) -> httpx.Response:
    """Make an HTTP request and map errors to :class:`ValtError` subclasses."""
    try:
        resp = client.request(method, url, **kwargs)
    except httpx.ConnectError as exc:
        raise ValtConnectionError("Could not connect to Valt server") from exc
    except httpx.TimeoutException as exc:
        raise ValtConnectionError("Request timed out") from exc

    # Only 2xx is success. 3xx redirects are unexpected from an API.
    if 200 <= resp.status_code < 300:
        return resp

    request_id = resp.headers.get("x-request-id")

    # Parse response body for machine-readable error context.
    body: dict[str, Any] = {}
    if resp.headers.get("content-type", "").startswith("application/json"):
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            body = {}

    error_code = str(body.get("error") or body.get("error_code") or "")
    detail = body.get("detail", resp.text)
    msg = f"{resp.status_code}: {detail}"

    _common_kwargs: dict[str, Any] = {
        "status_code": resp.status_code,
        "request_id": request_id,
        "error_code": error_code or None,
        "body": body or None,
    }

    match resp.status_code:
        case 401:
            raise ValtAuthError(msg, **_common_kwargs)
        case 402:
            raise ValtPlanLimitError(
                msg,
                limit=str(body.get("limit", "")),
                current=int(body.get("current", 0)),
                max_allowed=int(body.get("max", 0)),
                **_common_kwargs,
            )
        case 403:
            raise ValtForbiddenError(msg, **_common_kwargs)
        case 404:
            raise ValtNotFoundError(msg, **_common_kwargs)
        case 409:
            if error_code in {"stale_cursor", "cursor_stale", "cursor_expired"}:
                raise ValtStaleCursorError(msg, **_common_kwargs)
            raise ValtConflictError(msg, **_common_kwargs)
        case 410:
            raise ValtStaleCursorError(msg, **_common_kwargs)
        case 422:
            raise ValtValidationError(msg, **_common_kwargs)
        case 429:
            retry_after_raw = resp.headers.get("retry-after", "0")
            try:
                retry_after: int | None = int(retry_after_raw) or None
            except ValueError:
                retry_after = None
            raise ValtRateLimitError(msg, retry_after=retry_after, **_common_kwargs)
        case s if s >= 500:
            raise ValtServerError(msg, **_common_kwargs)
        case _:
            raise ValtError(msg, **_common_kwargs)
