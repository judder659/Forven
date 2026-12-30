"""No setting edit or unreadable cutoff may open the research window or spend a trial."""

from __future__ import annotations

from typing import NoReturn

import pytest
from fastapi import HTTPException

from forven import api_core, brain, db, policy, readiness_checks, research_contract, research_holdout
from forven.gauntlet import settings
from forven.robustness import engine
from forven.routers.system import get_settings, put_settings_section
from tests.test_confirmation_validation_binding import _bind_execution, candidate as candidate
from tests.test_research_holdout import CUTOFF, _insert_holdout, _insert_strategy

pytestmark = [pytest.mark.gate_plan_defaults, pytest.mark.dsr_gate_default]

_MANUAL = {"enabled": True, "roll": "manual", "cutoff": "2026-01-01", "established_at": "2025-01-01"}


@pytest.fixture(autouse=True)
def protect_trial(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("An invalid or exhausted policy must not open market data or submit a trial")

    monkeypatch.setattr(research_holdout, "unsealed", denied)
    monkeypatch.setattr(engine, "run_holdout_submit", denied)
    monkeypatch.setattr(engine, "_run_holdout_analysis", denied)
    monkeypatch.setattr("forven.data.load_parquet", denied)
    monkeypatch.setattr("forven.data.dataset_ohlcv", denied)
    db.kv_set("forven:settings", {"research_settings": {"research_holdout": _MANUAL}})
    _insert_strategy("S-sealed")
    for i in range(5):
        _insert_holdout(f"S-sibling-{i}", status="succeeded", verdict="FAIL")


def _receipts() -> list[tuple]:
    with db.get_db() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT result_id, config_json, metrics_json FROM backtest_results WHERE result_type='holdout' ORDER BY result_id"
        )]


@pytest.mark.parametrize("cutoff", [
    "", " ", "not-a-date", "today", "2026-02-29", "2026", "9999-12-31", "2026-01-01?12:00", None, 2026,
])
def test_bad_edit_is_atomic_and_keeps_the_existing_family_budget(cutoff: object) -> None:
    before = _receipts()
    saved = db.kv_get("forven:settings")
    with pytest.raises(HTTPException) as caught:
        put_settings_section("research", {"research_holdout": {"cutoff": cutoff}, "strategy_creation_daily_budget": 1})
    assert caught.value.status_code == 422 and "cutoff" in caught.value.detail
    assert db.kv_get("forven:settings") == saved
    block = get_settings()["research_settings"]["research_holdout"]
    assert block["enabled"] and block["cutoff"] == "2026-01-01" and block["max_family_shots"] == 5
    assert research_contract.research_read_cutoff() == CUTOFF
    assert engine.holdout_gate_reason("S-sealed", stage="live", submit=True)[1] == "holdout_budget_exhausted"
    assert len(before) == 5 and _receipts() == before


@pytest.mark.parametrize("mode", ["enforce", "observe", "off"])
def test_broken_stored_cutoff_blocks_access_admission_and_reservations(mode: str, candidate: dict) -> None:
    from forven.agents.tools_core import _tool_get_local_ohlcv
    from forven.strategies.backtest import load_backtest_candles

    _bind_execution()
    sid = candidate["strategy_id"]
    before = _receipts()
    bad = {**_MANUAL, "cutoff": "", "paper_mode": mode, "max_family_shots": 3}
    db.kv_set("forven:settings", {"research_settings": {"research_holdout": bad}})
    for _ in range(2):
        assert get_settings()["research_settings"]["research_holdout"] == {**research_holdout.DEFAULTS, **bad}
        with pytest.raises(research_holdout.HoldoutConfigurationError, match="cutoff"):
            research_contract.research_read_cutoff()
        with pytest.raises(research_holdout.HoldoutConfigurationError, match="cutoff"):
            load_backtest_candles(asset="BTC", timeframe="1h", bars=100)
        with pytest.raises(research_holdout.HoldoutConfigurationError, match="cutoff"):
            settings.selection_inputs("BTC", "1h", created_at="2026-10-01", settings={}, screen_days=20, include_sweep=False)
        assert "cutoff" in _tool_get_local_ohlcv("BTC", "1h")
        summary = engine.holdout_summary("S-sealed")
        assert summary["enabled"] and summary["state"] == "configuration_hold" and summary["latest"] is None
        assert engine.ensure_holdout("S-sealed")["state"] == "configuration_hold"
        assert engine.holdout_gate_reason("S-sealed", stage="live", submit=True)[1] == "holdout_configuration"
        report = policy.check_promotion_readiness(sid)
        gate = next(step for step in report["steps"] if step["name"] == "promotion_gate")
        assert not report["ready"] and (gate["reason_code"], gate["kind"]) == ("holdout_configuration", "evidence")
        transition = brain.transition_stage(sid, "paper", actor="system")
        assert not transition.get("approval_id") and transition["gate_reason_code"] == "holdout_configuration"
        assert _receipts() == before
    put_settings_section("research", {"research_settings": {"research_holdout": {
        "cutoff": CUTOFF.isoformat(), "established_at": "",
    }}})
    assert research_contract.research_read_cutoff() == CUTOFF
    assert engine.holdout_settings()["established_at"] == _MANUAL["established_at"]
    assert engine.holdout_settings()["max_family_shots"] == 3
    assert engine.holdout_family_shots("donchian", CUTOFF) == 5 and _receipts() == before
    with db.get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"


def test_disabled_is_distinct_from_unreadable_and_reenable_requires_a_date() -> None:
    put_settings_section("research", {"research_holdout": {"enabled": False, "cutoff": ""}})
    assert engine.holdout_state("S-sealed") == {"state": "off"}
    assert research_contract.research_read_cutoff() is None
    assert engine.holdout_gate_reason("S-sealed", submit=True) is None
    with pytest.raises(HTTPException) as caught:
        put_settings_section("research", {"research_holdout": {"enabled": True}})
    assert caught.value.status_code == 422 and not engine.holdout_settings()["enabled"]
    assert len(_receipts()) == 5


def test_storage_failure_does_not_substitute_the_quarterly_default(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*args: object, **kwargs: object) -> NoReturn:
        raise OSError("read failed")

    monkeypatch.setattr(db, "kv_get", unavailable)
    with pytest.raises(research_holdout.HoldoutConfigurationError, match="unreadable"):
        research_contract.research_read_cutoff()
    assert engine.holdout_state("S-sealed")["state"] == "configuration_hold"


@pytest.mark.parametrize("broken", [
    None, "unreadable", {**_MANUAL, "enabled": None}, {**_MANUAL, "roll": None}, {**_MANUAL, "max_family_shots": None},
    {**_MANUAL, "established_at": "not-a-date"}, {**_MANUAL, "established_at": "today"},
    {**_MANUAL, "established_at": None}, {**_MANUAL, "established_at": " "},
])
def test_startup_and_unrelated_edits_cannot_reset_a_broken_policy(broken: object) -> None:
    before = _receipts()
    db.kv_set("forven:settings", {"research_settings": {"research_holdout": broken}})
    for _ in range(2):
        api_core.seed_default_research_settings()
        readiness_checks.apply_readiness_checks(db.kv_get, db.kv_set)
        put_settings_section("risk", {"cooldown_after_loss_hours": 4})
        with pytest.raises(research_holdout.HoldoutConfigurationError):
            research_contract.research_read_cutoff()
        assert engine.holdout_state("S-sealed")["state"] == "configuration_hold"
        assert engine.holdout_gate_reason("S-sealed", stage="live", submit=True)[1] == "holdout_configuration"
        assert _receipts() == before


@pytest.mark.parametrize("invalid", [None, "unreadable", []])
def test_unreadable_research_section_survives_until_a_verified_repair(invalid: object) -> None:
    db.kv_set("forven:settings", {"research_settings": invalid})
    before = _receipts()
    for _ in range(2):
        api_core.seed_default_research_settings()
        readiness_checks.apply_readiness_checks(db.kv_get, db.kv_set)
        put_settings_section("risk", {"cooldown_after_loss_hours": 4})
        assert db.kv_get("forven:settings")["research_settings"] == invalid
        with pytest.raises(research_holdout.HoldoutConfigurationError):
            research_contract.research_read_cutoff()
        assert engine.holdout_state("S-sealed")["state"] == "configuration_hold"
    put_settings_section("research", {"research_holdout": _MANUAL})
    assert research_contract.research_read_cutoff() == CUTOFF
    assert engine.holdout_gate_reason("S-sealed", stage="live", submit=True)[1] == "holdout_budget_exhausted"
    assert _receipts() == before
