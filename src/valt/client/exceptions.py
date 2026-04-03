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
    """Cursor is too old; tombstone window has passed.

    Client must full-resync with ``cursor=0``.
    """


class ValtPlanLimitError(ValtError):
    """402: Plan limit exceeded."""

    def __init__(
        self,
        message: str,
        limit: str = "",
        current: int = 0,
        max_allowed: int = 0,
        **kwargs: object,
    ) -> None:
        self.limit = limit
        self.current = current
        self.max_allowed = max_allowed
        super().__init__(message, **kwargs)  # type: ignore[arg-type]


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


class ValtConnectionError(ValtError):
    """Network connectivity failure."""

    @property
    def retryable(self) -> bool:
        return True
