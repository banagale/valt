"""Valt SDK exception hierarchy."""

from __future__ import annotations


class ValtError(Exception):
    """Base exception for all Valt SDK errors."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        request_id: str | None = None,
        error_code: str | None = None,
        body: dict[str, object] | None = None,
    ) -> None:
        self.status_code = status_code
        self.request_id = request_id
        self.error_code = error_code
        self.body = body
        super().__init__(message)

    @property
    def retryable(self) -> bool:
        """Whether this error is likely transient and worth retrying."""
        return False


class ValtAuthError(ValtError):
    """401: Invalid or expired API key."""


class ValtForbiddenError(ValtError):
    """403: Permission denied (CSRF, ownership)."""


class ValtNotFoundError(ValtError):
    """404: Resource not found."""


class ValtValidationError(ValtError):
    """422: Request validation failed. ``self.body`` contains field-level errors."""


class ValtConflictError(ValtError):
    """409: Idempotency key reused with different body."""


class ValtStaleCursorError(ValtError):
    """The server cannot resume a pull from this cursor.

    Reconcile pending changes and rebuild the local replica from ``cursor=0``.
    """


class ValtRateLimitError(ValtError):
    """429: Rate limit exceeded."""

    @property
    def retryable(self) -> bool:
        return True

    def __init__(self, message: str, retry_after: int | None = None, **kwargs: object) -> None:
        self.retry_after = retry_after
        super().__init__(message, **kwargs)  # type: ignore[arg-type]


class ValtServerError(ValtError):
    """5xx: Server-side error."""

    @property
    def retryable(self) -> bool:
        return True


class ValtResponseError(ValtError):
    """A successful HTTP response contained invalid JSON or unexpected data."""


class ValtConnectionError(ValtError):
    """Network connectivity failure."""

    @property
    def retryable(self) -> bool:
        return True
