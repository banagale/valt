"""HTTP transport layer: request helper with error mapping."""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from valt.client.exceptions import (
    ValtAuthError,
    ValtConflictError,
    ValtConnectionError,
    ValtError,
    ValtForbiddenError,
    ValtNotFoundError,
    ValtRateLimitError,
    ValtResponseError,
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
        raise ValtConnectionError(f"Could not connect to Valt server at {client.base_url} ({exc})") from exc
    except httpx.TimeoutException as exc:
        raise ValtConnectionError(f"Request to {client.base_url} timed out") from exc
    except (httpx.UnsupportedProtocol, httpx.InvalidURL) as exc:
        raise ValtConnectionError(
            f"Invalid server URL {str(client.base_url)!r}: use http:// or https://, e.g. https://valt.example.com"
        ) from exc
    except httpx.RequestError as exc:
        raise ValtConnectionError(f"Request to {client.base_url} failed ({exc})") from exc
    except (TypeError, ValueError) as exc:
        raise ValtValidationError("Could not encode the Valt request") from exc

    # Only 2xx is success. 3xx redirects are unexpected from an API.
    if 200 <= resp.status_code < 300:
        return resp

    request_id = resp.headers.get("x-request-id")

    # Parse response body for machine-readable error context.
    body: dict[str, Any] = {}
    if resp.headers.get("content-type", "").lower().startswith("application/json"):
        try:
            decoded = resp.json()
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(decoded, dict):
                body = decoded

    error_code = str(body.get("error") or body.get("error_code") or "")
    msg = f"{resp.status_code}: {_format_detail(body, resp)}"

    _common_kwargs: dict[str, Any] = {
        "status_code": resp.status_code,
        "request_id": request_id,
        "error_code": error_code or None,
        "body": body or None,
    }

    match resp.status_code:
        case 401:
            raise ValtAuthError(msg, **_common_kwargs)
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


def parse_response[Model: BaseModel](resp: httpx.Response, model: type[Model]) -> Model:
    """Decode a successful response and validate it against the endpoint's model."""
    try:
        body = resp.json()
    except (ValueError, RecursionError) as exc:
        raise ValtResponseError(
            f"{resp.status_code}: Server returned invalid JSON",
            status_code=resp.status_code,
            request_id=resp.headers.get("x-request-id"),
        ) from exc
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise ValtResponseError(
            f"{resp.status_code}: Server response does not match {model.__name__}",
            status_code=resp.status_code,
            request_id=resp.headers.get("x-request-id"),
        ) from exc


def _format_detail(body: dict[str, Any], resp: httpx.Response) -> str:
    """Turn an error response into one readable line."""
    detail = body.get("detail") if body else None
    if isinstance(detail, list):
        # FastAPI/pydantic validation errors: [{"loc": [...], "msg": "..."}, ...]
        parts = []
        for err in detail:
            if isinstance(err, dict):
                location = err.get("loc")
                loc = ".".join(str(x) for x in location if x != "body") if isinstance(location, list) else ""
                parts.append(f"{loc}: {err.get('msg', err)}" if loc else str(err.get("msg", err)))
            else:
                parts.append(str(err))
        return "; ".join(parts)
    if detail is not None:
        return str(detail)
    if not body:
        content_type = resp.headers.get("content-type", "")
        if "html" in content_type or resp.text.lstrip().startswith("<"):
            return f"{resp.reason_phrase} (non-JSON response; is {resp.request.url.copy_with(path='/')} a Valt server?)"
        text = resp.text.strip()
        return text[:200] + ("..." if len(text) > 200 else "") if text else resp.reason_phrase
    return str(body)[:200]
