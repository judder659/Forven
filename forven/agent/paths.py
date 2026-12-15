"""Encode an object identifier as exactly one REST path segment."""

from urllib.parse import quote


def route_id(value: str) -> str:
    """Reject ambiguous path components before a client can normalize the URL."""
    key = str(value or "").strip()
    if not key or key in {".", ".."} or "/" in key or "\\" in key or not key.isprintable():
        raise ValueError("Supply a single ID from the corresponding Forven list, without a path.")
    return quote(key, safe="")
