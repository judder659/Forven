"""The displayed confidence threshold belongs to the current gate, never a frozen run."""

from __future__ import annotations

from typing import Any

import pytest

from forven import db, policy
from forven.gauntlet import status, store


@pytest.fixture
def frozen_paper(forven_db: object) -> str:
    with db.get_db() as conn:
        sid, _, _ = db.create_strategy_container(
            conn=conn, name="Frozen score", type_="rsi_momentum",
            symbol="ETH/USDT", timeframe="1h", params={}, stage="quick_screen",
        )
    store.create_or_get_workflow(strategy_id=sid, created_by="pytest")
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='paper', status='paper', deflated_sharpe=0 WHERE id=?", (sid,))
    return sid


@pytest.mark.parametrize(("mode", "paper", "enabled", "minimum", "expected"), [
    ("research", "observe", True, 0.91, "observe"),
    ("research", "enforce", True, 0.0, "enforce"),
    ("strict", "observe", True, 0.995, "enforce"),
    ("strict", "enforce", False, 0.9, "off"),
])
def test_one_config_read_for_frozen_score_and_current_floor(
    frozen_paper: str, monkeypatch: pytest.MonkeyPatch,
    mode: str, paper: str, enabled: bool, minimum: float, expected: str,
) -> None:
    config = policy.load_pipeline_config()
    config["paper_door"].update(mode=mode, deflated_sharpe=paper)
    config["robustness_thresholds"].update(
        min_deflated_sharpe=minimum, deflated_sharpe_gate_enabled=enabled,
    )
    calls = []

    def current_config() -> dict[str, Any]:
        calls.append(True)
        return config

    monkeypatch.setattr(policy, "load_pipeline_config", current_config)
    response = status.get_strategy_gauntlet_status(frozen_paper)
    assert response["deflated_sharpe"]["dsr"] == 0
    assert response["deflated_sharpe"]["frozen_stamp"] is True
    assert response["deflated_sharpe_policy"] == {
        "minimum": minimum, "paper": expected, "probation": enabled,
    }
    assert len(calls) == 1


def test_unknown_settings_do_not_fabricate_a_gate(
    frozen_paper: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable() -> dict[str, Any]:
        raise RuntimeError("settings unavailable")

    monkeypatch.setattr(policy, "load_pipeline_config", unavailable)
    response = status.get_strategy_gauntlet_status(frozen_paper)
    assert response["deflated_sharpe"]["dsr"] == 0
    assert response["deflated_sharpe_policy"] is None
    assert response["min_robustness_score"] is None


def test_missing_score_keeps_policy_visible(frozen_paper: str) -> None:
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET deflated_sharpe=NULL WHERE id=?", (frozen_paper,))
    response = status.get_strategy_gauntlet_status(frozen_paper)
    assert response["deflated_sharpe"] is None
    assert response["deflated_sharpe_policy"]["minimum"] == policy.load_pipeline_config()["robustness_thresholds"]["min_deflated_sharpe"]


@pytest.mark.parametrize("configured,safety,expected", [
    (36.8, 10, 36.8), (12, 44.5, 44.5), (0, 0, 0),
])
def test_active_robustness_floor_is_reported_even_when_the_workflow_snapshot_is_old(
    frozen_paper: str, configured: float, safety: float, expected: float,
) -> None:
    from tests.test_pipeline_stance_transitions import _save

    with db.get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_workflows SET settings_snapshot_json=? WHERE strategy_id=?",
            ('{"gauntlet":{"required_tests":["walk_forward"],"min_robustness_score":83}}', frozen_paper),
        )
    before = store.get_latest_workflow_for_strategy(frozen_paper)["settings_snapshot_json"]
    changed = _save(gauntlet={"min_robustness_score": configured}, safety_floors={"min_robustness_score": safety})
    response = status.get_strategy_gauntlet_status(frozen_paper)
    assert response["min_robustness_score"] == expected
    assert response["required_tests"] == ["walk_forward"]
    assert store.get_latest_workflow_for_strategy(frozen_paper)["settings_snapshot_json"] == before
    assert policy._robustness_score_reason(expected, changed["gauntlet"], changed["safety_floors"]) is None
    if expected:
        assert policy._robustness_score_reason(expected - .01, changed["gauntlet"], changed["safety_floors"])
