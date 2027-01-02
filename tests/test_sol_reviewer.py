"""Blinded reviewer contract and accounting. Never read an external login or send a request."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from copy import deepcopy
from contextvars import ContextVar
import json
from typing import Any

import pytest

from forven import codex_responses
from forven.research_missions import journal, sol_projection, sol_reviewer as sol
from forven.research_missions.models import Blocked
from scripts import openai_reviewer, reviewer_margins
from tests import research_review_cases, reviewer_recovery_cases

_PRIVATE = ContextVar("private", default=None)
_REQ = "attempt-003"
_GOOD = {"outcome": "supported_in_scope", "flags": [], "notes": []}


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("Unexpected network traffic"))
    monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "oauth"})
    monkeypatch.setattr("forven.auth.store.get_token", lambda _: "eyJ.test.value")
    monkeypatch.setattr(codex_responses, "_codex_headers", lambda _: {"Authorization": "test"})


@pytest.fixture
def packet() -> dict:
    example = research_review_cases.packet("K03", *reviewer_recovery_cases.cases()["K03"])
    return {**example, "source": "local"}


@pytest.fixture
def recording(monkeypatch: pytest.MonkeyPatch) -> tuple[list, dict]:
    calls: list = []
    reply = {
        "type": "done", "response_model": sol.MODEL, "response_id": "provider-response-1", "text": json.dumps(_GOOD),
        "truncated": False, "tool_calls": [], "usage": {"input_tokens": 1321, "output_tokens": 31, "total_tokens": 1352},
    }

    async def stream(model: str, **kwargs: Any) -> AsyncIterator[dict]:
        assert _PRIVATE.get() is None
        calls.append((model, kwargs))
        yield reply

    monkeypatch.setattr(codex_responses, "stream_responses", stream)
    return calls, reply


async def _dispatch(packet: dict, authorize: Callable[[], bool] = lambda: True) -> dict:
    return await sol.dispatch(packet, request_id=_REQ, identity_digest=sol.identity(), authorize=authorize)


def _verify(packet: dict, receipt: dict) -> dict:
    return sol.verify(packet, receipt, request_id=_REQ, identity_digest=sol.identity(), conclusion=_GOOD["outcome"])


def test_matches_measured_projection_after_sqlite_round_trip() -> None:
    assert sol_projection.FORMAT == openai_reviewer.FORMAT
    assert sol.MODEL == openai_reviewer.TRANSFER_MODEL
    assert sol.MAX_MICROUSD == openai_reviewer.route(transfer=True).max_microusd
    count = 0
    for name, pair in reviewer_recovery_cases.cases().items():
        reference = research_review_cases.packet(name, *pair)
        if reference["subject"] != "strategy":
            continue
        packet = json.loads(journal.encode(reference | {"source": "local"}))
        messages, conclusion = sol_projection.project(packet)
        assert messages == reviewer_margins.messages(reference, labels=True)
        assert conclusion == pair[1]["conclusion"]
        count += 1
    assert count == 12


@pytest.mark.asyncio
async def test_single_isolated_call_and_verification(packet: dict, recording: tuple[list, dict]) -> None:
    calls, _ = recording
    token = _PRIVATE.set("preview history")
    try:
        receipt = await _dispatch(packet)
    finally:
        _PRIVATE.reset(token)
    model, sent = calls[0]
    assert model == sol.MODEL and not sent["tools"] and sent["reasoning_effort"] == "low"
    assert sent["endpoint"] == codex_responses.CODEX_DEFAULT_BASE_URL + "/responses"
    assert len(sent["messages"]) == 1 and sent["messages"][0]["role"] == "user"
    sent_text = sent["messages"][0]["content"]
    for value in (_REQ, packet["data_digest"], packet["code_digest"], packet["evidence"][0]["id"], "conclusion"):
        assert value not in sent_text
    assert receipt["call_digest"] == journal.digest(["openai", "provider-response-1"])
    assert "provider-response-1" not in journal.encode(receipt) and receipt["revision"] is None
    assert receipt["total_tokens"] == 1352 and receipt["estimated_microusd"] == 2952
    assert receipt["fee_basis"] == "subscription_estimate" and receipt["judgment"] == _GOOD
    assert _verify(packet, json.loads(journal.encode(receipt)))["objections"] == []
    with pytest.raises(Blocked):
        _verify(dict(packet, data_digest="b" * 64), receipt)
    with pytest.raises(Blocked):
        sol.verify(packet, receipt, request_id="other-job", identity_digest=sol.identity(), conclusion=_GOOD["outcome"])
    with pytest.raises(Blocked):
        sol.verify(packet, receipt, request_id=_REQ, identity_digest=sol.identity(), conclusion="contradicted")
    for key, changed in (("call_digest", "1" * 64), ("request_id", "attempt-005"), ("total_tokens", 32),
                         ("estimated_microusd", 0), ("elapsed_ms", 999999), ("judgment", {})):
        with pytest.raises(Blocked):
            _verify(packet, receipt | {key: changed})
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["endpoint", "profile", "token", "price", "source_pin", "late_stop", "old_contract"])
async def test_refusal_before_dispatch(packet: dict, recording: tuple[list, dict], monkeypatch: pytest.MonkeyPatch,
                                       fault: str) -> None:
    if fault == "endpoint":
        monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "oauth", "base_url": "https://other"})
    elif fault == "profile":
        monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "api_key"})
    elif fault == "token":
        monkeypatch.setattr("forven.auth.store.get_token", lambda _: "sk-test")
    elif fault == "price":
        monkeypatch.setattr(sol.cost_pricing, "resolve_rate", lambda *_: (3.0, 10.0))
    elif fault == "source_pin":
        monkeypatch.setitem(sol._PINS, "codex_responses.py", "e" * 64)
    pin = "0" * 64 if fault == "old_contract" else sol.identity()
    with pytest.raises(Blocked):
        await sol.dispatch(packet, request_id=_REQ, identity_digest=pin, authorize=lambda: fault != "late_stop")
    assert not recording[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["forged", "synthetic", "setting", "check", "id", "prose", "measurement"])
async def test_packet_fence(packet: dict, recording: tuple[list, dict], fault: str) -> None:
    if fault == "forged":
        packet["claim"] = "private"
    elif fault == "id":
        packet["evidence"][0]["id"] = packet["evidence"][1]["id"]
    elif fault == "synthetic":
        packet["source"] = "synthetic"
    elif fault == "setting":
        packet["subject"] = "setting"
    elif fault == "prose":
        packet["conditions"]["rule"] += " private"
    elif fault == "measurement":
        packet["evidence"][1]["later"]["net_pct"] = 0
    else:
        packet["diagnostics"][0]["status"] = "concern"
    with pytest.raises(Blocked):
        await _dispatch(packet)
    assert not recording[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["model", "truncated", "tool_call", "wrong_note", "invalid", "overrun", "missing_id"])
async def test_known_usage_of_rejected_response_retained(packet: dict, recording: tuple[list, dict], fault: str) -> None:
    calls, reply = recording
    if fault == "model":
        reply["response_model"] = "other"
    elif fault == "tool_call":
        reply["tool_calls"] = [{}]
    elif fault == "truncated":
        reply["truncated"] = True
    elif fault == "wrong_note":
        reply["text"] = json.dumps(dict(_GOOD, notes=["relative_loss:AB"]))
    elif fault == "invalid":
        reply["text"] = json.dumps(dict(_GOOD, notes=["private narrative"]))
    elif fault == "missing_id":
        reply["response_id"] = None
    else:
        reply["usage"] = {"input_tokens": 1340, "output_tokens": 193, "total_tokens": 1533}
    receipt = await _dispatch(packet)
    assert "private narrative" not in journal.encode(receipt)
    assert receipt["total_tokens"] == reply["usage"]["total_tokens"]
    with pytest.raises(Blocked):
        _verify(packet, receipt)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_missing_receipt_is_held(packet: dict, recording: tuple[list, dict]) -> None:
    calls, reply = recording
    reply["usage"] = deepcopy(reply["usage"]) | {"input_tokens": True}
    with pytest.raises(Blocked) as exc:
        await _dispatch(packet)
    assert exc.value.code == "usage_review" and len(calls) == 1


@pytest.mark.asyncio
async def test_configured_non_oauth_provider_dispatches_and_verifies(
    packet: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents.providers import ProviderResponse

    called: list[tuple[str, str]] = []

    class FakeAdapter:
        async def call(self, model: str, messages: list[dict], system: str, tools: list, api_key: str) -> ProviderResponse:
            called.append((model, api_key))
            assert not tools
            return ProviderResponse(
                text=json.dumps(_GOOD),
                tool_calls=[],
                truncated=False,
                usage={"input_tokens": 1000, "output_tokens": 50},
            )

    monkeypatch.setattr(sol, "active_route", lambda: ("anthropic", "claude-opus-5-6"))
    monkeypatch.setattr(sol, "active_chain", lambda: [("anthropic", "claude-opus-5-6")])
    monkeypatch.setattr("forven.auth.store.get_token", lambda prov: "sk-ant-test" if prov == "anthropic" else "")
    monkeypatch.setattr("forven.agents.providers.get_provider", lambda prov: FakeAdapter())

    assert sol.ready() is True
    receipt = await sol.dispatch(packet, request_id=_REQ, identity_digest=sol.identity(), authorize=lambda: True)
    assert called == [("claude-opus-5-6", "sk-ant-test")]
    assert receipt["provider"] == "anthropic"
    assert receipt["model"] == "claude-opus-5-6"
    assert receipt["fee_basis"] == "token_estimate"
    assert receipt["estimated_microusd"] == 5000  # 1000*4 + 50*20
    assert sol.verify(packet, receipt, request_id=_REQ, identity_digest=sol.identity(), conclusion=_GOOD["outcome"])["objections"] == []
