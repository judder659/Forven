"""One tool-free, blinded Sol review for a deterministic selection-only comparison.

The caller owns the durable reservation, uniqueness of call_digest, grant
and author checks, and the two source rechecks around dispatch. A response
can support an idea for research. It carries no trading or promotion rights.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import Context
import hashlib
import math
from pathlib import Path
import re
import time
from typing import Literal

from pydantic import Field

from forven import codex_responses, cost_pricing
from forven.research_missions import journal, mission_receipts, skeptic_judgment, sol_projection
from forven.research_missions.models import Blocked, Request

MODEL = "gpt-6.2-sol"
MAX_INPUT = 3072
MAX_OUTPUT = 192
MAX_TOKENS = MAX_INPUT + MAX_OUTPUT
MAX_MICROUSD = mission_receipts.estimated_microusd(MAX_INPUT, MAX_OUTPUT)
TIMEOUT = 150
_ENDPOINT = "https://chatgpt.com/backend-api/codex"
_EFFORT = "low"
_RATES = (2.0, 10.0)
_ID = r"[A-Za-z0-9_.:-]{8,128}"
_HASH = "^[a-f0-9]{64}$"

# The measured provider returned a name, not an immutable model revision.
# Keep the name and local contract separate from any provider attestation.
_PINS = {
    "codex_responses.py": "2d087fd88c8bd42b52ca947275f7adb88a3fadfa24a1babdf1fecdff752de127",
    "research_missions/sol_projection.py": "39fb6309cef021d0d44e7cdc851c40feb0b29178106bdc33f22a34256da5f768",
    "research_missions/diagnostics.py": "ad0d6500aa83cc73630a5d0cb661512e7c2e986324f6a4375919a85e4c112b73",
    "research_missions/skeptic_judgment.py": "577b293f7237ff5ba17d22665e84e64278e6be852f4565c588da62ea7010b165",
    "research_missions/review_protocol.py": "0922499137bf0d00f34079356d9174bdca9d774ade8c86773e4e1dbe06b5dbe5",
}


def active_route() -> tuple[str, str]:
    """Return the configured ``(provider, model_id)`` for Skeptic discovery reviews."""
    try:
        from forven import model_routing

        return model_routing.get_skeptic_route()
    except Exception:
        return "openai", MODEL


def active_chain() -> list[tuple[str, str]]:
    """Return primary plus configured fallback ``(provider, model_id)`` routes for Skeptic."""
    primary = active_route()
    chain = [primary]
    try:
        from forven import model_routing

        for entry in model_routing.get_skeptic_fallback_chain():
            if entry not in chain:
                chain.append(entry)
    except Exception:
        pass
    return chain


def _is_default_oauth_route(provider: str, model: str) -> bool:
    return provider == "openai" and model == MODEL


def _route_fee_basis(provider: str, model: str) -> Literal["subscription_estimate", "token_estimate", "local"]:
    if _is_default_oauth_route(provider, model):
        return "subscription_estimate"
    if cost_pricing.canonical_provider(provider) in cost_pricing.FREE_LOCAL_PROVIDERS:
        return "local"
    return "token_estimate"


def _estimate_microusd(provider: str, model: str, incoming: int, outgoing: int) -> int:
    if _is_default_oauth_route(provider, model):
        return mission_receipts.estimated_microusd(incoming, outgoing)
    rate = cost_pricing.resolve_rate(provider, model)
    if rate is None:
        rate = cost_pricing.fallback_rate(provider, model) or (0.0, 0.0)
    in_rate, out_rate = rate
    return int(round(incoming * in_rate + outgoing * out_rate))


def identity() -> str:
    """Stable across token refresh. A changed contract or model needs a separate activation."""
    provider, model = active_route()
    if _is_default_oauth_route(provider, model):
        return journal.digest({
            "scope": "selection_only_btc_volume_4h_idea_v1",
            "model_policy": "named_oauth_subscription", "model": MODEL, "endpoint": _ENDPOINT,
            "immutable_revision": None, "reasoning": _EFFORT, "format": sol_projection.FORMAT,
            "fee_basis": "subscription_estimate", "reference_rates": _RATES, "sources": _PINS,
            "limits": [MAX_INPUT, MAX_OUTPUT, MAX_MICROUSD, TIMEOUT],
            "panel": "f1ba74851fc40dacfb49fc205e7bcdb7f17f7740c5ef95ab5b452eb9a4ab6b12",
            "journal": "14454d86bf78a4ffc988095c3f2d4eee7385aa78aae69a104ea211d5f8f36865",
        })
    rate = cost_pricing.resolve_rate(provider, model) or cost_pricing.fallback_rate(provider, model) or (0.0, 0.0)
    return journal.digest({
        "scope": "selection_only_btc_volume_4h_idea_v1",
        "model_policy": "configured_skeptic_route",
        "provider": provider, "model": model,
        "fallbacks": [list(item) for item in active_chain()[1:]],
        "format": sol_projection.FORMAT,
        "fee_basis": _route_fee_basis(provider, model),
        "reference_rates": list(rate), "sources": _PINS,
        "limits": [MAX_INPUT, MAX_OUTPUT, TIMEOUT],
        "panel": "f1ba74851fc40dacfb49fc205e7bcdb7f17f7740c5ef95ab5b452eb9a4ab6b12",
        "journal": "14454d86bf78a4ffc988095c3f2d4eee7385aa78aae69a104ea211d5f8f36865",
    })


def _source_pins_valid() -> bool:
    root = Path(__file__).resolve().parents[1]
    return all(
        hashlib.sha256((root / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest() == pin
        for name, pin in _PINS.items()
    )


def _contract() -> bool:
    provider, model = active_route()
    if _is_default_oauth_route(provider, model):
        return (cost_pricing.resolve_rate("openai", MODEL) == _RATES and MAX_MICROUSD == 8064
                and codex_responses.CODEX_DEFAULT_BASE_URL == _ENDPOINT
                and _source_pins_valid())
    return _source_pins_valid()


def _provider_ready(provider: str, model: str) -> bool:
    try:
        from forven.auth.store import get_profile, get_token

        if _is_default_oauth_route(provider, model):
            profile = get_profile("openai") or {}
            return (profile.get("type") == "oauth" and _contract()
                    and str(profile.get("base_url") or _ENDPOINT).rstrip("/") == _ENDPOINT)
        if not _source_pins_valid():
            return False
        if provider == "claude-code":
            from forven.providers import claude_code

            status = claude_code.auth_status()
            return bool(status.get("installed") and status.get("logged_in"))
        if provider == "lmstudio":
            profile = get_profile("lmstudio") or {}
            return bool(str(profile.get("base_url") or "").strip())
        return bool(str(get_token(provider) or "").strip())
    except Exception:
        return False


def ready() -> bool:
    """Read configuration only. Never refresh credentials during a readiness check."""
    return any(_provider_ready(provider, model) for provider, model in active_chain())


class Receipt(Request):
    request_id: str = Field(pattern=f"^{_ID}$")
    identity_digest: str = Field(pattern=_HASH)
    packet_digest: str = Field(pattern=_HASH)
    prompt_digest: str = Field(pattern=_HASH)
    call_digest: str = Field(pattern=_HASH)
    provider: str | None = None
    model: str | None
    revision: str | None = Field(pattern=_HASH)
    fee_basis: Literal["subscription_estimate", "token_estimate", "local"]
    status: Literal["ok", "route_changed", "overrun", "invalid_response"]
    elapsed_ms: int = Field(ge=0)
    input_tokens: int = Field(gt=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(gt=0)
    estimated_microusd: int = Field(ge=0)
    judgment: dict | None
    receipt_digest: str = Field(pattern=_HASH)


def _meter(
    raw: dict,
    binding: dict,
    elapsed_ms: int,
    *,
    provider: str = "openai",
    expected_model: str = MODEL,
) -> dict:
    usage = raw["usage"]
    incoming = int(usage.get("input_tokens") or 0)
    outgoing = int(usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") if "total_tokens" in usage else incoming + outgoing)
    if (any(type(n) is not int or n < 0 for n in (incoming, outgoing, total))
            or not incoming or total != incoming + outgoing or total > 1_000_000_000):
        raise ValueError
    provider_id = raw.get("response_id")
    identified = isinstance(provider_id, str) and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", provider_id))
    default_oauth = _is_default_oauth_route(provider, expected_model)
    response_model = raw.get("response_model")
    if default_oauth:
        model = MODEL if response_model == MODEL else None
    else:
        model = expected_model if (not response_model or response_model == expected_model) else None
    revision = raw.get("model_revision")
    answer = None
    status = "invalid_response"
    if incoming > MAX_INPUT or outgoing > MAX_OUTPUT or elapsed_ms > TIMEOUT * 1000:
        status = "overrun"
    elif model is None:
        status = "route_changed"
    elif ((identified or not default_oauth) and outgoing and raw.get("truncated") is False
          and raw.get("tool_calls") == [] and isinstance(raw.get("text"), str)):
        try:
            parsed = skeptic_judgment.decode(raw["text"])
            props = sol_projection.FORMAT["schema"]["properties"]
            if all(re.fullmatch(props[field]["items"]["pattern"], item)
                   for field in ("flags", "notes") for item in parsed[field]):
                answer, status = parsed, "ok"
        except Blocked:
            pass  # Charge known usage, never retain a malformed or free-form response.
    fee_basis = _route_fee_basis(provider, expected_model)
    estimated = _estimate_microusd(provider, expected_model, incoming, outgoing)
    data = {
        **binding, "status": status, "model": model, "judgment": answer,
        "revision": journal.digest(revision) if isinstance(revision, str) and revision else None,
        "call_digest": journal.digest([provider, provider_id] if identified else ["unknown", binding]),
        "fee_basis": fee_basis, "input_tokens": incoming, "output_tokens": outgoing,
        "total_tokens": total, "elapsed_ms": elapsed_ms,
        "estimated_microusd": estimated,
    }
    if not default_oauth:
        data["provider"] = provider
    return Receipt(**data, receipt_digest=journal.digest(data)).model_dump()


def _binding(packet: dict, messages: list[dict], request_id: str, identity_digest: str) -> dict:
    if identity_digest != identity() or not isinstance(request_id, str) or not re.fullmatch(_ID, request_id):
        raise Blocked("stale", "The approved review identity or reservation changed.")
    return {"request_id": request_id, "identity_digest": identity_digest, "packet_digest": journal.digest(packet),
            "prompt_digest": journal.digest(messages)}


async def _send_provider(provider: str, model: str, messages: list[dict], binding: dict, authorize: Callable[[], bool]) -> dict:
    from forven.auth.store import get_token

    if _is_default_oauth_route(provider, model):
        token = await asyncio.to_thread(get_token, "openai")
        if (not codex_responses.is_openai_oauth_token(token) or not _provider_ready(provider, model)
                or binding["identity_digest"] != identity() or authorize() is not True):
            raise Blocked("stale", "The subscription or approval changed before dispatch.")
        start = time.monotonic()
        # Use the same Responses adapter and OAuth headers as the measured calls.
        # Freeze the endpoint here so a late profile edit cannot redirect a request.
        async with asyncio.timeout(TIMEOUT):
            async for event in codex_responses.stream_responses(
                MODEL, endpoint=_ENDPOINT + "/responses", headers=codex_responses._codex_headers(token),
                instructions=messages[0]["content"], messages=[messages[1]], tools=[], reasoning_effort=_EFFORT,
                response_schema=sol_projection.FORMAT["schema"], response_schema_name=sol_projection.FORMAT["name"],
            ):
                if event["type"] == "done":
                    return _meter(event, binding, math.ceil((time.monotonic() - start) * 1000),
                                  provider="openai", expected_model=MODEL)
        raise ValueError

    if binding["identity_digest"] != identity() or authorize() is not True:
        raise Blocked("stale", "The reviewer configuration or approval changed before dispatch.")
    start = time.monotonic()
    if provider == "claude-code":
        from forven.providers import claude_code

        text, usage = await claude_code.call_text(
            model, [messages[1]], messages[0]["content"],
            response_schema=sol_projection.FORMAT["schema"], timeout=TIMEOUT,
        )
        raw = {
            "text": text, "truncated": False, "tool_calls": [],
            "response_model": model, "usage": usage,
        }
        return _meter(raw, binding, math.ceil((time.monotonic() - start) * 1000),
                      provider=provider, expected_model=model)

    token = "" if provider == "lmstudio" else await asyncio.to_thread(get_token, provider)
    from forven.agents.providers import get_provider

    adapter = get_provider(provider)
    async with asyncio.timeout(TIMEOUT):
        response = await adapter.call(model, [messages[1]], messages[0]["content"], [], token)
    raw = {
        "text": response.text, "truncated": bool(response.truncated),
        "tool_calls": list(response.tool_calls or []),
        "response_model": model, "usage": dict(response.usage or {}),
    }
    return _meter(raw, binding, math.ceil((time.monotonic() - start) * 1000),
                  provider=provider, expected_model=model)


async def _send(messages: list[dict], binding: dict, authorize: Callable[[], bool]) -> dict:
    if not ready():
        raise Blocked("route_unavailable", "The configured Skeptic review route is unavailable.")
    chain = active_chain()
    last_error: Exception | None = None
    for index, (provider, model) in enumerate(chain):
        if not _provider_ready(provider, model):
            continue
        try:
            return await _send_provider(provider, model, messages, binding, authorize)
        except Blocked:
            raise
        except Exception as exc:
            last_error = exc
            if index + 1 < len(chain):
                continue
            raise
    if last_error is not None:
        raise last_error
    raise Blocked("route_unavailable", "The configured Skeptic review route is unavailable.")


async def dispatch(
    packet: dict, *, request_id: str, identity_digest: str, authorize: Callable[[], bool],
) -> dict:
    """Send at most once. Keep the reservation held if no trustworthy usage returns."""
    messages, _ = sol_projection.project(packet)
    binding = _binding(packet, messages, request_id, identity_digest)
    try:
        return await asyncio.create_task(_send(messages, binding, authorize), context=Context())
    except Blocked:
        raise
    except Exception:
        raise Blocked("usage_review", "A complete Sol receipt was not confirmed. Do not retry.") from None


def verify(packet: dict, receipt: dict, *, request_id: str, identity_digest: str, conclusion: str) -> dict:
    """Verify a private journal row, its source and all judgments. Never replay provider traffic."""
    try:
        messages, actual = sol_projection.project(packet)
        binding = _binding(packet, messages, request_id, identity_digest)
        row = Receipt.model_validate(receipt)
        # Recompute digest over the exact keys originally signed (default OAuth receipts omit provider).
        exclude = {"receipt_digest"} if row.provider is not None else {"receipt_digest", "provider"}
        fields = row.model_dump(exclude=exclude)
        allowed_routes = active_chain()
        matched_provider = row.provider or "openai"
        default_oauth = _is_default_oauth_route(matched_provider, row.model or "")
        expected_microusd = _estimate_microusd(matched_provider, row.model or "", row.input_tokens, row.output_tokens)
        if (not _contract() or conclusion != actual
                or (matched_provider, row.model) not in allowed_routes
                or row.status != "ok"
                or any(fields[k] != value for k, value in binding.items())
                or journal.digest(fields) != row.receipt_digest or row.elapsed_ms > TIMEOUT * 1000
                or row.input_tokens > MAX_INPUT or not 0 < row.output_tokens <= MAX_OUTPUT
                or row.total_tokens != row.input_tokens + row.output_tokens
                or row.estimated_microusd != expected_microusd
                or (default_oauth and row.estimated_microusd > MAX_MICROUSD)
                or not row.judgment):
            raise ValueError
        body = skeptic_judgment.validate(packet, row.judgment, conclusion=conclusion)
        body["summary"] = "Sol reviewed the simulated comparison using the recorded checks."
        return body
    except (TypeError, ValueError, OSError, RecursionError, KeyError, IndexError, OverflowError):
        raise Blocked("invalid_review", "The Sol receipt or evidence could not be verified.") from None
