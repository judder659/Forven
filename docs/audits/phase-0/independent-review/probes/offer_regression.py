"""First-live confirmation checks. Run inside a disposable tests/ directory only."""

from typing import Any, NoReturn

import pytest
from fastapi import HTTPException

from forven import brain, db, probation
from forven.portfolio import paper_windows, pool_access
from forven.routers import probation as routes
from tests.test_execution_hardening import setup_account
from tests.test_probation import _strategy, _trade, admission_env as admission_env


def _deny(*args: Any, **kwargs: Any) -> NoReturn:
    pytest.fail("Unexpected network access")


def _other_wallet(equity: int) -> None:
    setup_account(equity)
    state = db.kv_get("daemon_state")
    state["exchange_account"]["account_scope"] = "verified-second"
    state["last_reconcile_scope"] = "verified-second"
    db.kv_set("daemon_state", state)


@pytest.fixture
def offer(admission_env: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Provide passing fixture evidence. No external calls or real holdout tests."""
    for name in (
        "socket.socket.connect",
        "socket.socket.connect_ex",
        "socket.socket.sendto",
        "socket.getaddrinfo",
        "socket.create_connection",
    ):
        monkeypatch.setattr(name, _deny)
    setup_account(3000)
    _strategy()
    for index in range(5):
        _trade("S1", tid=f"paper-{index}")
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,
            '$.entry_finalization_state','finalized_direct','$.stop_loss_price',90,
            '$.kernel_requested_size_fraction',0.1) WHERE strategy_id='S1'""")
        conn.execute("""INSERT INTO backtest_results(result_id,strategy_id,created_at)
            SELECT 'validated',id,stage_changed_at FROM strategies WHERE id='S1'""")
    monkeypatch.setattr(paper_windows, "monitored_days", lambda *a: 10)
    monkeypatch.setattr(
        brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok")
    )
    monkeypatch.setattr(
        "forven.strategies.registry.runtime_unloadable_reason", lambda *a: None
    )
    monkeypatch.setattr(pool_access, "lot", lambda *a: "0.001")
    initial = probation.entry_check("S1")
    assert initial["eligible"], initial["failing"]
    quote = routes.read_strategy_trial_fit("S1")
    assert quote["recommended_tier_pct"] == 25
    return quote


def _submit() -> dict:
    """This is the body sent by the typed client after the operator confirms."""
    return routes.start_strategy_probation(
        "S1", routes.ProbationStartBody(confirm="PROBATION")
    )


def _assert_held() -> None:
    try:
        _submit()
    except HTTPException as exc:
        assert exc.status_code in (400, 409, 422)
    with db.get_db() as conn:
        row = conn.execute("SELECT stage FROM strategies WHERE id='S1'").fetchone()
        assert row[0] == "paper", (
            f"admitted {db.kv_get(pool_access.TRIALS, {}).get('S1', {}).get('tier_pct')}% using terms the operator did not review"
        )
        assert "S1" not in pool_access.kv(conn, pool_access.APPROVALS)
        assert "S1" not in pool_access.kv(conn, pool_access.TRIALS)


def test_unchanged_offer_control(offer: dict) -> None:
    result = _submit()
    assert result["stage"] == "live_graduated"
    assert result["first_live_trial"]["offer"]["terms"] == offer["terms"]


def test_change_after_server_preflight_control(
    offer: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    transition = brain.transition_stage

    def changed_before_commit(*args: Any, **kwargs: Any) -> dict:
        assert kwargs["probation_context"]["pool_quote"]["terms"] == offer["terms"]
        _other_wallet(1000)
        return transition(*args, **kwargs)

    monkeypatch.setattr(brain, "transition_stage", changed_before_commit)
    _assert_held()


@pytest.mark.parametrize(("equity", "new_tier"), [(3000, 25), (1000, 75)])
def test_offer_must_still_match_at_confirmation(
    offer: dict, equity: int, new_tier: int
) -> None:
    _other_wallet(equity)
    updated = routes.read_strategy_trial_fit("S1")
    assert updated["account_scope"] != offer["account_scope"]
    assert updated["terms"] != offer["terms"]
    assert updated["recommended_tier_pct"] == new_tier
    _assert_held()


def test_current_settings_cannot_replace_reviewed_terms(
    offer: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator settings change is valid, but the confirmation is stale."""
    from forven.routers.live_netting import (
        SharedPoolSettingsBody,
        update_shared_pool_settings,
    )

    monkeypatch.setattr("forven.live_netting.status", lambda: {})
    changed = update_shared_pool_settings(SharedPoolSettingsBody(sizing_share_pct=7))
    assert changed["updated"]["live_pool_sizing_share_pct"] == 7
    revised = routes.read_strategy_trial_fit("S1")
    assert revised["account_scope"] == offer["account_scope"]
    assert revised["recommended_tier_pct"] == 75
    assert revised["terms"] != offer["terms"]
    _assert_held()
