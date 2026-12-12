"""Error hierarchy shared by all layers (see design doc, Layers and key interfaces)."""

from __future__ import annotations


class MailhubError(Exception):
    """Base class for all application errors."""


class ValidationError(MailhubError):
    pass


class EmptyScopeError(ValidationError):
    """Raised when a query would run with no accounts selected."""


class NotFound(MailhubError):
    pass


class Conflict(MailhubError):
    def __init__(self, message: str, etag: str | None = None) -> None:
        super().__init__(message)
        self.etag = etag


class AuthExpired(MailhubError):
    pass


class ProviderUnavailable(MailhubError):
    pass


class RateLimited(MailhubError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class Rejected(MailhubError):
    """The provider refused an operation for good (e.g. unknown folder, recipient refused)."""


class SecretStoreError(MailhubError):
    pass
