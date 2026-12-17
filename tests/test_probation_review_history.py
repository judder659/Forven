"""A live execution review changes the earning period, never the risk history."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from forven import probation
from forven.db import get_db
from forven.strategies import registry
from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy
from forven.strategies.live_revalidation import accept_live_execution_baseline
from tests.test_execution_check import _persist_backtest
from tests.test_promotion_execution_contract import _live_baseline_fixture


_NOW = datetime.now(timezone.utc)
_REVIEW = _NOW - timedelta(days=2)


@pytest.fixture
def reviewed(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)
    monkeypatch.setattr(probation, "backtest_returns", lambda *a, **kw: ([-0.02, 0.01, 0.03] * 40, {}))
    row, original = _live_baseline_fixture()
    sid = row["id"]
    started = (_REVIEW - timedelta(days=5)).isoformat()
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage_changed_at=?,status='live_graduated' WHERE id=?", (started, sid))
        conn.execute("UPDATE strategy_events SET created_at=? WHERE strategy_id=?", (started, sid))
        probation.record_admission(conn, sid, actor="user", entered_at=started, size=25, bypassed=[], probation=True)
    accept_live_execution_baseline(sid, original, actor="user", reason="First report")
    _persist_backtest(sid, "new-report", json.loads(row["params"]))
    accept_live_execution_baseline(sid, "new-report", actor="ui", reason="Same settings, new report")
    with get_db() as conn:
        for result_id, at in ((original, _REVIEW - timedelta(days=4)), ("new-report", _REVIEW)):
            conn.execute("UPDATE backtest_results SET created_at=? WHERE result_id=?",
                         ((at - timedelta(minutes=1)).isoformat(), result_id))
            conn.execute(
                "UPDATE strategy_events SET created_at=? WHERE strategy_id=? AND from_state=to_state "
                "AND json_extract(details_json,'$.execution_validation.result_id')=?",
                (at.isoformat(), sid, result_id),
            )
    return sid, original


def _close(sid: str, receipt: str, hour: int, net: float, *, end: int | None = None) -> None:
    opened = _REVIEW + timedelta(hours=hour)
    closed = _REVIEW + timedelta(hours=end) if end is not None else opened + timedelta(minutes=10)
    signal = {
        "kernel_managed": True, "kernel_entry_time": opened.isoformat(), "validation_result_id": receipt,
        "validation_timeframe": "1h", "funding_complete": True, "funding_usd": 0,
        "execution_assumptions": {"fee_bps": 3.0, "slippage_bps": 1.0, "include_funding": False},
    }
    gross = net + 0.06
    with get_db() as conn:
        conn.execute(
            """INSERT INTO trades(id,strategy,strategy_id,asset,direction,entry_price,fill_entry_price,exit_price,
                                  fill_exit_price,size,leverage,pnl_usd,pnl_pct,fees_pct,net_pnl_pct,
                                  status,execution_type,signal_data,opened_at,closed_at,timeframe)
               VALUES (?,?,?,'ETH','long',100,100,?,?,1,2,?,?,0.0012,?,'CLOSED','live',?,?,?,'1h')""",
            (str(hour), sid, sid, 100 + gross, 100 + gross, gross, gross / 50, net / 50,
             json.dumps(signal), opened.isoformat(), closed.isoformat()),
        )


@pytest.mark.parametrize("from_promotion", [False, True])
def test_only_current_result_earns_size_and_original_history_is_preserved(
    reviewed: tuple[str, str], from_promotion: bool,
) -> None:
    sid, old = reviewed
    if from_promotion:
        # An ordinary admission uses the last paper confirmation until the first live review.
        with get_db() as conn:
            conn.execute(
                """UPDATE strategy_events SET id=-1,from_state='gauntlet',to_state='paper',actor='system',
                   created_at=datetime(created_at,'-2 days'),
                   details_json=json_remove(details_json,'$.event','$.execution_validation.scope')
                   WHERE reason='First report'""",
            )
    before = probation.get_record(sid)
    _close(sid, old, -6, 3)
    _close(sid, old, -3, -1, end=1)  # This entry was still being managed at review time.
    for i in range(2, 6):
        _close(sid, "new-report", i, 1)
    record = probation.live_record(sid, before)
    assert record["live_trades"] == 4 and record["closed_trades"] == 6
    assert record["unresolved_trades"] == 0 and record["prior_live_trades"] == 2
    assert record["live_net_usd"] == pytest.approx(4)
    assert record["live_return_pct"] == pytest.approx(8)
    assert record["live_drawdown_pct"] > 0
    assert probation._earned_size(record, probation.knobs()) == 25
    assert probation.get_record(sid) == before


def test_receipt_reaffirmation_does_not_reset_the_same_verified_result(reviewed: tuple[str, str]) -> None:
    sid, _ = reviewed
    _close(sid, "new-report", 1, 1)
    before = probation.live_record(sid, probation.get_record(sid))
    with get_db() as conn:
        conn.execute(
            """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,reason,details_json,created_at)
               SELECT strategy_id,from_state,to_state,actor,reason,details_json,?
               FROM strategy_events WHERE reason='Same settings, new report'""",
            ((_REVIEW + timedelta(hours=2)).isoformat(),),
        )
    record = probation.live_record(sid, probation.get_record(sid))
    assert record["live_trades"] == 1 and record["prior_live_trades"] == 0
    assert before["evidence_version"] != record["evidence_version"]


def test_returning_to_an_old_report_does_not_restore_its_previous_earnings(reviewed: tuple[str, str]) -> None:
    sid, old = reviewed
    _close(sid, old, -3, 5)
    _close(sid, "new-report", 1, 2)
    accept_live_execution_baseline(sid, old, actor="user", reason="Return to first report")
    with get_db() as conn:
        conn.execute("UPDATE strategy_events SET created_at=? WHERE reason='Return to first report'",
                     ((_REVIEW + timedelta(hours=2)).isoformat(),))
    _close(sid, old, 3, 1)
    record = probation.live_record(sid, probation.get_record(sid))
    assert record["prior_live_trades"] == 2 and record["live_trades"] == 1
    assert record["live_net_usd"] == pytest.approx(1)
    assert record["probation_net_usd"] == pytest.approx(8)


def test_a_prior_drawdown_still_blocks_after_profits_recover(reviewed: tuple[str, str]) -> None:
    sid, old = reviewed
    _close(sid, old, -1, -8)
    _close(sid, "new-report", 1, 10)
    record = probation.live_record(sid, probation.get_record(sid))
    assert record["probation_net_usd"] > 0 and record["live_net_usd"] > 0
    assert "drawdown" in {trigger["key"] for trigger in record["triggers"]}
    assert probation._size_increase_block(record, None, probation.knobs())


@pytest.mark.parametrize("earlier,latest", [(-3, 1), (3, -1)])
def test_profit_cannot_move_across_the_review_boundary(
    reviewed: tuple[str, str], earlier: float, latest: float,
) -> None:
    sid, old = reviewed
    _close(sid, old, -1, earlier)
    _close(sid, "new-report", 1, latest)
    record = probation.live_record(sid, probation.get_record(sid))
    assert record["unresolved_trades"] == 0 and record["live_net_usd"] == pytest.approx(latest)
    assert probation._live_profit_block(record)


@pytest.mark.parametrize("defect", ["unapproved", "stale", "premature", "wrong_side", "bad_receipt", "wrong_stay"])
def test_only_a_proven_prior_result_can_be_excluded(reviewed: tuple[str, str], defect: str) -> None:
    sid, old = reviewed
    receipt = {"unapproved": "other", "premature": "new-report"}.get(defect, old)
    _close(sid, receipt, 1 if defect == "stale" else -1, 10)
    _close(sid, "new-report", 2, 1)
    with get_db() as conn:
        if defect == "wrong_side":
            conn.execute("UPDATE trades SET direction='short' WHERE id='-1'")
        if defect == "bad_receipt":
            conn.execute("UPDATE strategy_events SET actor='system' WHERE reason='First report'")
        if defect == "wrong_stay":
            conn.execute("UPDATE strategy_events SET details_json=json_set(details_json,'$.live_admission_event_id',0)"
                         " WHERE reason='First report'")
    record = probation.live_record(sid, probation.get_record(sid))
    assert record["unresolved_trades"] and record["live_net_usd"] is None
    assert probation._live_profit_block(record)


@pytest.mark.parametrize("change", ["id=id+100", "created_at=datetime(created_at,'-1 minute')"])
def test_writer_rechecks_the_review_identity_and_effective_time(reviewed: tuple[str, str], change: str) -> None:
    sid, _ = reviewed
    _close(sid, "new-report", 2, 1)
    before = probation.get_record(sid)
    version = probation.live_record(sid, before)["evidence_version"]
    with get_db() as conn:
        conn.execute(f"UPDATE strategy_events SET {change} WHERE reason='Same settings, new report'")
    with pytest.raises(probation.ProbationError, match="evidence changed"):
        probation._save(sid, expected=before, evidence_version=version, size_pct=50)
    assert probation.get_record(sid) == before


def test_review_waits_for_current_closes_without_claiming_missing_limits(reviewed: tuple[str, str]) -> None:
    sid, original = reviewed
    _close(sid, original, -1, 2, end=1)
    rec = probation.get_record(sid)
    record = probation.live_record(sid, rec)
    assert record["prior_live_trades"] == 1 and record["live_trades"] == 0
    assert not record["unresolved_trades"] and not record["limits_unmeasured"]
    k = probation.knobs()
    why = probation._size_increase_block(record, None, k)
    assert why and "current execution approval" in why and "restore" not in why.lower()
    assert probation._live_profit_block(record) == why
    assert probation._size_increase_block(record, "entries paused", k) == "entries paused"
    assert "Reconcile" in probation._size_increase_block({**record, "unresolved_trades": 1}, None, k)
    assert "measure limits" in probation._size_increase_block({**record, "limits_unmeasured": True}, None, k)
    assert probation.entry_permission(sid)[:2] == (None, 0.25)
