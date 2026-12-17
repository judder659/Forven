"""Paper test-mode fills must never earn promotion or keep a paper slot active."""

from __future__ import annotations

import json

import pytest

from forven import brain, live_graduation, paper_pool, pipeline_explain, policy
from forven.db import get_db
from tests.test_launch_hardening_gates import _insert_paper_trades, _insert_strategy


@pytest.mark.parametrize("marker", ["forced_test_signal", "paper_test_simulation"])
def test_test_mode_fills_do_not_count_as_forward_evidence(forven_db: object, marker: str) -> None:
    sid = "S-MIXED"
    with get_db() as conn:
        _insert_strategy(conn, sid, stage="paper")
        _insert_paper_trades(conn, sid, [0.01, 0.80, -0.85])
        conn.execute(
            "UPDATE trades SET signal_data=?, execution_type='paper_challenger' WHERE id IN (?,?)",
            (json.dumps({"pnl_is_equity_fraction": 1, marker: True}), f"t-{sid}-1", f"t-{sid}-2"),
        )
        expected = conn.execute(
            "SELECT closed_at, datetime(closed_at) FROM trades WHERE id=?", (f"t-{sid}-0",),
        ).fetchone()
    assert policy.live_forward_pnls(sid, None) == [0.01]
    assert policy._check_paper_trades(sid)[2]["current"] == 1
    assert policy._check_paper_return(sid)[2]["current"] == 1
    assert policy._check_paper_drawdown(sid)[2]["current"] == 0
    assert live_graduation._paper_forward_stats(sid)["closed_paper_trades"] == 1
    assert pipeline_explain._last_paper_trade_at(sid, None) == expected[1]
    with get_db() as conn:
        assert pipeline_explain._fleet_last_paper_trade_at(conn, {sid: None})[sid] == expected[1]
        assert paper_pool.trade_activity(conn, sid, None) == (False, expected[0])
        assert conn.execute("SELECT COUNT(*) FROM trades WHERE strategy_id=?", (sid,)).fetchone()[0] == 3
        # Never free an occupied slot while its position may still need closing.
        conn.execute("UPDATE trades SET status='OPEN', closed_at=NULL WHERE id=?", (f"t-{sid}-2",))
        assert paper_pool.trade_activity(conn, sid, None)[0] is True


def test_unparseable_paper_provenance_cannot_generate_a_gate_error(forven_db: object) -> None:
    sid = "S-MALFORMED"
    with get_db() as conn:
        _insert_strategy(conn, sid, stage="paper")
        _insert_paper_trades(conn, sid, [0.01])
        conn.execute("UPDATE trades SET signal_data='{' WHERE strategy_id=?", (sid,))
    assert policy.live_forward_pnls(sid, None) == []
    assert policy._check_paper_trades(sid)[2]["current"] == 0
    assert pipeline_explain._last_paper_trade_at(sid, None) is None


def test_legacy_forced_signals_do_not_end_minimum_paper_soak(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    sid = "S-SOAK"
    config = policy.load_pipeline_config()
    config["dethrone"].update({"paper_min_soak_days": 1, "paper_max_soak_days": 60, "paper_min_closed_trades": 1})
    monkeypatch.setattr(brain, "load_pipeline_config", lambda: config)
    with get_db() as conn:
        _insert_strategy(conn, sid, stage="paper")
        _insert_paper_trades(conn, sid, [0.01])
        assert brain._paper_dethrone_soak_block(conn, sid, "paper") is None
        conn.execute("UPDATE trades SET signal_data=? WHERE strategy_id=?", (json.dumps({"forced_test_signal": True}), sid))
        assert "paper soak" in brain._paper_dethrone_soak_block(conn, sid, "paper")


def test_pool_activity_uses_indexed_identity_and_null_or_empty_fallback(forven_db: object) -> None:
    sid = "S-POOL"
    with get_db() as conn:
        _insert_strategy(conn, sid, stage="paper")
        _insert_strategy(conn, "S-OTHER", stage="paper")
        _insert_paper_trades(conn, sid, [0.01] * 4)
        conn.executemany(
            "UPDATE trades SET strategy_id=?, strategy=?, closed_at=? WHERE id=?",
            [
                (sid, "S-OTHER", "2026-01-01", "t-S-POOL-0"),
                (None, sid, "2026-01-02", "t-S-POOL-1"),
                ("S-OTHER", sid, "2026-01-03", "t-S-POOL-2"),
                ("", sid, "2026-01-04", "t-S-POOL-3"),
            ],
        )
        queries: list[str] = []
        conn.set_trace_callback(queries.append)
        try:
            assert paper_pool.trade_activity(conn, sid, "2026-01-01") == (False, "2026-01-04")
        finally:
            conn.set_trace_callback(None)
        plan = [r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + queries[0])]
        assert any("strategy_id=?" in row for row in plan)
        assert any("strategy=?" in row for row in plan)
        assert paper_pool.trade_activity(conn, sid, "2026-01-03") == (False, "2026-01-04")
        conn.execute("DELETE FROM trades WHERE id='t-S-POOL-3'")
        assert paper_pool.trade_activity(conn, sid, "2026-01-03") == (False, None)
        assert paper_pool.trade_activity(conn, sid, None) == (False, "2026-01-02")
        conn.execute("DELETE FROM trades WHERE id='t-S-POOL-1'")
        assert paper_pool.trade_activity(conn, sid, None) == (False, "2026-01-01")
