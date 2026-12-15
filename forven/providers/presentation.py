"""Public provider status never needs a private URL path or raw exception text."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx


def valid_provider_address(address: str) -> bool:
    """For new settings only. Loading a legacy address must remain lossless."""
    if (
        any(c.isspace() or ord(c) < 32 or c in "\\*?#•" for c in address)
        or "[redacted]" in address.lower()
    ):
        return False
    try:
        parsed = urlsplit(address)
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and parsed.port != 0
        )
    except ValueError:
        return False


def public_provider_address(address: str | None) -> str | None:
    """Only return reusable addresses. Never emit editable mask text or a shortened URL."""
    if not address or not valid_provider_address(address):
        return None
    path = urlsplit(address).path.rstrip("/")
    # Arbitrary proxy paths can include credentials. Known API paths are safe to display.
    if path in {"", "/v1", "/api/anthropic", "/api/paas/v4", "/api/coding/paas/v4"}:
        return address
    return None


def provider_auth_error(error: object) -> str:
    """Pass through a small vocabulary of benign auth errors, never a provider response."""
    message = str(error).strip()
    if message in {"refresh denied", "no token for this provider"}:
        return message
    return "Could not refresh the provider credentials. Sign in again and retry."


def provider_connection_error(error: Exception) -> str:
    """Keep useful status codes, without URLs, headers or private provider messages."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"Provider returned HTTP {error.response.status_code}. Check the server address and credentials."
    if isinstance(error, httpx.TimeoutException):
        return "The provider timed out. Check the connection and retry."
    return "Could not verify the provider. Check the server address, credentials and connection."
