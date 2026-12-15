"""Paper edits are explicit, replay-invalidating changes. Live settings stay locked."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from forven import db
from forven.api import app
from forven.api_domains import bot_factory as domain
from tests.test_bot_replay_evidence import _forward_record, _record


@pytest.fixture
def editor_bot(forven_db: Path) -> str:
    return db.create_bot({
        "name": "Editable", "model": "saved-model", "stop_loss_pct": 3, "take_profit_pct": 6,
        "soul": "Long only", "strategy": "Trend", "context": "Keep", "guardrails": "One pair",
        "session_hours": {"start": "09:00", "end": "16:00"}, "asset_mode": "locked",
        "locked_pairs": ["BTC/USDT"],
    })


def test_editor_distinguishes_no_change_and_explicit_clears(editor_bot: str) -> None:
    client = TestClient(app)
    path = f"/api/bot-factory/bots/{editor_bot}"
    _forward_record(editor_bot)
    _record(editor_bot)
    assert domain.api_live_gate(editor_bot)["passed"]
    result = client.put(path, json={"name": "Editable", "stop_loss_pct": None, "soul": None})
    assert result.status_code == 200
    assert result.json()["stop_loss_pct"] == 3
    assert result.json()["soul"] == "Long only"
    assert not db.get_bot_config_versions(editor_bot)
    fields = ["stop_loss_pct", "take_profit_pct", "soul", "session_hours", "strategy", "guardrails", "locked_pairs"]
    response = client.put(path, json={"asset_mode": "free_roam", "clear_fields": fields})
    assert response.status_code == 200
    saved = client.get(path).json()
    assert all(saved[field] is None for field in fields)
    assert saved["model"] == "saved-model" and saved["context"] == "Keep"
    assert len(db.get_bot_config_versions(editor_bot)) == 1
    assert not domain.api_live_gate(editor_bot)["passed"]


@pytest.mark.parametrize("field", ["execution_mode", "live_wallet", "max_drawdown_pct", "id"])
def test_unsafe_clears_cannot_change_anything(editor_bot: str, field: str) -> None:
    response = TestClient(app).put(f"/api/bot-factory/bots/{editor_bot}", json={
        "name": "No", "clear_fields": ["soul", field],
    })
    assert response.status_code == 422
    with pytest.raises(ValueError, match="clear"):
        domain.api_update_bot(editor_bot, {"clear_fields": [field]})
    assert not db.get_bot_config_versions(editor_bot)


def test_clear_is_atomic_with_other_writes_and_cannot_change_an_armed_bot(editor_bot: str) -> None:
    client = TestClient(app)
    path = f"/api/bot-factory/bots/{editor_bot}"
    for payload in [
        {"clear_fields": ["stop_loss_pct"], "stop_loss_pct": 2},
        {"clear_fields": ["locked_pairs"]},
        {"clear_fields": ["rule_params"], "bot_type": "grid"},
    ]:
        assert client.put(path, json=payload).status_code == 400
    db.set_bot_execution_mode(editor_bot, "live")
    response = client.put(path, json={"name": "No", "clear_fields": ["stop_loss_pct"]})
    assert response.status_code == 400
    assert "paper" in response.json()["detail"]
    assert db.get_bot(editor_bot)["stop_loss_pct"] == 3
    assert not db.get_bot_config_versions(editor_bot)


def test_switch_to_default_resolves_configured_model_or_preserves_existing(
    editor_bot: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = TestClient(app)
    path = f"/api/bot-factory/bots/{editor_bot}"
    monkeypatch.setattr("forven.bot_factory.manager.default_model_key", lambda: None)
    assert client.put(path, json={"clear_fields": ["model"]}).status_code == 400
    assert not db.get_bot_config_versions(editor_bot)
    monkeypatch.setattr("forven.bot_factory.manager.default_model_key", lambda: "local:saved")
    assert client.put(path, json={"clear_fields": ["model"]}).status_code == 200
    assert db.get_bot(editor_bot)["model"] == "local:saved"


def test_roster_reports_signal_approval_without_returning_private_rules(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.bot_factory.rules import needs_ai

    monkeypatch.setattr(
        "forven.bot_factory.manager.check_bot_model",
        lambda model: {"ok": False, "reason": "Model disconnected"},
    )
    expected = {}
    for name, approval in (("plain", False), ("approval", True), ("legacy", 1)):
        bot_id = db.create_bot({
            "name": name, "model": "fixture", "bot_type": "signal", "soul": "private-prompt",
            "rule_params": {"strategy_id": "private-source", "ai_approval": approval},
        })
        expected[bot_id] = needs_ai(db.get_bot(bot_id))
    malformed = db.create_bot({"name": "invalid", "model": "fixture", "bot_type": "signal"})
    with db.get_db() as conn:
        conn.execute("UPDATE bot_configs SET rule_params = ? WHERE id = ?", ("invalid", malformed))
    response = TestClient(app).get("/api/bot-factory/bots")
    assert response.status_code == 200
    assert "private-source" not in response.text and "private-prompt" not in response.text
    bots = {item["id"]: item for item in response.json()}
    for bot_id, needs_model in expected.items():
        row = bots[bot_id]
        assert "rule_params" not in row
        assert row["signal_ai_approval"] is needs_model
        assert row["model_check"]["ok"] is not needs_model
    assert bots[malformed]["signal_ai_approval"] is None
    assert not bots[malformed]["model_check"]["ok"]
    detail = TestClient(app).get(f"/api/bot-factory/bots/{malformed}")
    assert detail.status_code == 200
    assert not detail.json()["model_check"]["ok"]
