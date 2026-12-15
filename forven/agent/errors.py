"""Actionable errors shared by the stdlib agent and the stdio server."""

import json
from typing import Any

CONNECTION_HINT = "Start Forven and check that FORVEN_API_URL points to its API."
TIMEOUT_HINT = "Check Diagnostics and existing runs before retrying. The request may still be running."


def _access_key(status: int, body: str) -> str | None:
    """Resolve only the API's documented challenges, never arbitrary error text."""
    if status not in (401, 503):
        return None
    try:
        payload = json.loads(body[:1000])
    except (ValueError, RecursionError):
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, str):
        return None
    return {
        (401, "invalid or missing api key"): "FORVEN_API_KEY",
        (401, "invalid or missing operator key"): "FORVEN_OPERATOR_KEY",
        (503, "api key not configured"): "FORVEN_API_KEY",
        (503, "operator key not configured"): "FORVEN_OPERATOR_KEY",
    }.get((status, detail.strip().lower()))


def access_denied(status: int, body: str) -> bool:
    """A missing server-side key cannot recover by resubmitting a request."""
    return status in (401, 403) or _access_key(status, body) is not None


def http_hint(status: int, body: str = "") -> str:
    key = _access_key(status, body)
    if status == 401:
        return f"Check the configured {key or 'FORVEN_API_KEY'} in the client and retry."
    if status == 503 and key:
        return f"Ask the operator to configure {key} on the server and restart Forven."
    if status == 403:
        return "Check API access and operator permissions before retrying."
    if status == 404:
        return "Check the identifier and that the backend supports this operation."
    if status >= 500:
        return "Check Diagnostics and the API log before retrying."
    return "Check the request and the API response detail before retrying."


def backtest_failure(payload: Any) -> dict[str, Any] | None:
    """Keep explicit failures intact instead of inventing a zero-trade result."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Missing backtest response. Check Diagnostics and existing runs."}
    if payload.get("ok") is not False and not payload.get("error"):
        return None
    out = {key: payload[key] for key in (
        "strategy_id", "result_id", "status", "detail", "reason_code", "next_actions", "retryable",
    ) if key in payload}
    out.update(ok=False, error=payload.get("error") or payload.get("detail") or "Backtest failed. Check Diagnostics.")
    return out
