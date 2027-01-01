"""OAuth transport contract with synthetic outputs and an isolated, offline journal."""

from pathlib import Path
from typing import Any

import pytest

from scripts import openai_reviewer as run


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Network forbidden"))
    monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "oauth"})
    monkeypatch.setattr("forven.auth.store.get_token", lambda _: "eyJ.test.value")


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["none", "timeout", "route", "usage", "length", "profile"])
async def test_oauth_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    count = 0
    if fault == "profile":
        monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "api_key"})

    async def call(token: str, model: str, **kwargs: Any) -> dict:
        nonlocal count
        count += 1
        assert token == "eyJ.test.value" and model == run.MODEL and kwargs["tools"] == []
        assert len(kwargs["messages"]) == 1 and kwargs["messages"][0]["role"] == "user"
        assert set(kwargs["messages"][0]) == {"role", "content"}
        assert kwargs["response_schema"] == run.FORMAT["schema"]
        assert "route_sha256" not in str(kwargs) and "contract_sha256" not in str(kwargs)
        if fault == "timeout":
            raise TimeoutError
        length = 193 if fault == "length" else 40
        return {"response_id": f"review-{count}", "response_model": model if fault != "route" else "alternate",
                "truncated": False, "tool_calls": [], "text": '{"outcome":"untested","flags":[],"notes":[]}',
                "usage": {} if fault == "usage" else {
                    "input_tokens": 400, "output_tokens": length, "total_tokens": length + 400,
                }}

    monkeypatch.setattr(run.codex_responses, "call_codex", call)
    pin = run.panel.freeze(tmp_path, run.route())
    if fault == "none":
        score = await run.execute(tmp_path, pin)
        assert count == 48 and not score["qualified"] and not score["missing_slots"]
        assert len(score["estimated_fee_slots"]) == count
        assert "subscription_cost_not_invoiced" in score["holds"]
    else:
        with pytest.raises((run.Interrupted, TimeoutError, KeyError)):
            await run.execute(tmp_path, pin)
        assert count == (0 if fault == "profile" else 1)
    with pytest.raises((run.Interrupted, FileExistsError)):
        await run.execute(tmp_path, pin)
    assert count == (48 if fault == "none" else 0 if fault == "profile" else 1)
