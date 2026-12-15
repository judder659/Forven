"""Live arming checks the bot that actually receives the configuration."""
from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from forven import db
from forven.api_domains import bot_factory as domain
from forven.bot_factory import models
from tests.test_bot_replay_evidence import _forward_record, _record


@pytest.fixture()
def bot(forven_db: Path) -> str:
    return db.create_bot({
        "name": "Saved", "model": "test-model", "stop_loss_pct": 2.0,
        "decision_cadence": "interval", "locked_pairs": ["BTC/USDT"],
    })


def test_resaving_an_unchanged_editor_does_not_invalidate_a_replay(bot: str) -> None:
    db.update_bot(bot, {
        "name": "Saved", "data_sources": [], "locked_pairs": ["BTC/USDT"],
        "stop_loss_pct": 2.0, "max_llm_cost_per_day": None,
    })
    assert db.get_bot_config_versions(bot) == []


def test_armed_configuration_cannot_change_behind_the_gate(bot: str) -> None:
    _forward_record(bot)
    _record(bot)
    assert domain.api_go_live(bot, "GO LIVE", 250.0)["execution_mode"] == "live"
    with pytest.raises(ValueError, match="paper"):
        domain.api_update_bot(bot, {"model": "unverified"})
    with pytest.raises(ValueError, match="paper"):
        domain.api_apply_recommended(bot)
    with pytest.raises(ValueError, match="paper"):
        db.set_bot_live_wallet(bot, "other")
    assert db.get_bot_config_versions(bot) == []
    assert db.get_bot(bot)["model"] == "test-model"
    assert db.get_bot(bot)["live_wallet"] is None
    assert domain.api_go_paper(bot)["execution_mode"] == "paper"
    db.update_bot(bot, {"model": "new"})
    assert db.get_bot(bot)["model"] == "new"


def test_recommended_settings_return_an_actionable_error_for_armed_bots(bot: str) -> None:
    from fastapi.testclient import TestClient

    from forven.api import app

    db.set_bot_execution_mode(bot, "live")
    response = TestClient(app).post(f"/api/bot-factory/bots/{bot}/apply-recommended")
    assert response.status_code == 400
    assert "paper" in response.json()["detail"]


@pytest.mark.parametrize("kind", ["config", "start", "position"])
def test_gates_cannot_arm_over_an_intervening_change(
    bot: str, kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange.risk import get_live_notional_ceilings

    _forward_record(bot)
    _record(bot)
    original_gate = domain.live_gate_refusal

    def intervening_change(bot_id: str) -> None:
        assert original_gate(bot_id) is None
        if kind == "config":
            db.update_bot(bot_id, {"strategy": "Changed since the check"})
        elif kind == "start":
            db.set_bot_run_id(bot_id, "starting")
        else:
            db.execute_bot_trade(bot_id=bot_id, ticker="BTC/USDT", direction="long", qty=1, price=100.0)

    monkeypatch.setattr(domain, "live_gate_refusal", intervening_change)
    with pytest.raises(ValueError, match="changed|Stop|position"):
        domain.api_go_live(bot, "GO LIVE", 250.0)
    assert db.get_bot(bot)["execution_mode"] == "paper"
    assert get_live_notional_ceilings().get(f"bot:{bot}") is None


@pytest.mark.parametrize("stop", [0, -1, float("inf"), 100])
def test_arming_requires_a_stop_with_a_positive_long_exit_price(
    bot: str, stop: float,
) -> None:
    db.update_bot(bot, {"stop_loss_pct": stop})
    _forward_record(bot)
    _record(bot)
    with pytest.raises(ValueError, match="stop_loss_pct"):
        domain.api_go_live(bot, "GO LIVE", 250.0)
    assert db.get_bot(bot)["execution_mode"] == "paper"


def test_arming_refuses_sub_cent_ceilings(bot: str) -> None:
    _forward_record(bot)
    _record(bot)
    with pytest.raises(ValueError, match="ceiling"):
        domain.api_go_live(bot, "GO LIVE", 0.0001)
    assert db.get_bot(bot)["execution_mode"] == "paper"


@pytest.mark.parametrize("field", [
    "capital_allocation", "taker_fee_bps", "slippage_bps", "funding_rate_bps_per_day",
])
def test_non_finite_configuration_is_rejected_before_persistence(field: str) -> None:
    for model in (models.BotConfigCreate, models.BotConfigUpdate):
        with pytest.raises(ValidationError):
            model.model_validate({field: float("inf")})
