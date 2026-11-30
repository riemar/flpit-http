from __future__ import annotations


class HttpRequestError(Exception):
    """The request failed: connection, TLS, protocol or I/O error (.NET HttpRequestException)."""


class HttpTimeoutError(HttpRequestError, TimeoutError):
    """HttpClient.timeout elapsed before the response (or, when buffering, its body) was complete."""


class HttpStatusError(HttpRequestError):
    """Raised by ensure_success() and the get_* helpers for a non-2xx status."""

    def __init__(self, status_code: int, reason: str, url: str) -> None:
        super().__init__(f"{status_code} {reason} for {url}")
        self.status_code = status_code
        self.reason = reason
        self.url = url


class InvalidHeaderError(ValueError):
    """A header name or value was rejected before anything was sent (.NET FormatException)."""
