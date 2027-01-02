"""Receipt-only checks. Never look at market data or run a held-back test."""

from __future__ import annotations

import socket
from typing import NoReturn

import pytest
from fastapi import HTTPException

from forven import research_contract, research_holdout
from forven.db import get_db, kv_set
from forven.robustness import engine
from forven.routers.system import get_settings, put_settings_section
from tests.test_research_holdout import CUTOFF, _insert_holdout, _insert_strategy

pytestmark = [pytest.mark.dsr_gate_default, pytest.mark.gate_plan_defaults]


@pytest.fixture(autouse=True)
def deny_network_and_holdout(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("No network, market data access, or protected trial permitted")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(research_holdout, "unsealed", denied)
    for name in ("ensure_holdout", "run_holdout_submit", "_run_holdout_analysis"):
        monkeypatch.setattr(engine, name, denied)


def _receipts() -> list[tuple[str, str]]:
    with get_db() as conn:
        return [
            (row["result_id"], row["config_json"])
            for row in conn.execute(
                "SELECT result_id, config_json FROM backtest_results WHERE result_type='holdout' ORDER BY result_id"
            )
        ]


@pytest.mark.parametrize("cutoff", ["", "not-a-date", "2026-01-01"])
def test_enabled_manual_cutoff_retains_protection(forven_db: object, cutoff: str) -> None:
    block = {"enabled": True, "roll": "manual", "cutoff": "2026-01-01", "established_at": "2025-01-01"}
    kv_set("forven:settings", {"research_settings": {"research_holdout": block}})
    _insert_strategy("S-check")
    for i in range(5):
        _insert_holdout(f"S-used-{i}", status="succeeded", verdict="FAIL")
    initial = _receipts()
    assert len(initial) == 5
    assert engine.holdout_settings()["max_family_shots"] == 5
    assert engine.holdout_state("S-check")["state"] == "budget_exhausted"
    assert research_contract.research_read_cutoff() == CUTOFF
    try:
        put_settings_section("research", {"research_holdout": {"cutoff": cutoff}})
    except HTTPException as exc:
        assert cutoff != "2026-01-01" and exc.status_code in (400, 422)
    saved = get_settings()["research_settings"]["research_holdout"]
    assert saved["enabled"] and saved["paper_mode"] == "enforce"
    for _ in range(2):
        state = engine.holdout_state("S-check")
        reason = engine.holdout_gate_reason("S-check", submit=False, stage="live")
        seal = research_contract.research_read_cutoff()
        assert _receipts() == initial and engine.holdout_family_shots("donchian", CUTOFF) == 5
        assert reason is not None and seal is not None, (state, reason, seal)
