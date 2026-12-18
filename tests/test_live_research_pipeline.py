"""Exercise the entire handoff from emergency fills to research feedback."""
from datetime import timedelta

import pytest

from forven import creation_research, db, live_attribution, probation_costs
from tests.test_probation_cost_verify_job import _add_netted_trade, _seed_probation_strategy
from tests.test_probation_review_history import _REVIEW


def test_only_current_verified_emergency_costs_inform_discovery(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, result = _seed_probation_strategy(monkeypatch)
    fills, funding = [], []
    for hour in range(3, 18, 3):
        start = (_REVIEW + timedelta(hours=hour)).replace(minute=5, second=4, microsecond=0)
        orders, payments = _add_netted_trade(
            sid, result, hour_id=hour, start=start, end=start + timedelta(minutes=70),
            entry_oid=10 * hour, exit_oid=10 * hour + 1,
        )
        fills.extend(orders)
        funding.extend(payments)

    with db.get_db() as conn:
        conn.execute(
            """UPDATE backtest_results SET metrics_json=json_set(metrics_json, '$.avg_trade_pct', 0.01)
               WHERE result_id=?""", (result,),
        )
        # Emergency closes record gross proceeds only until accounting verifies them.
        conn.execute(
            """UPDATE trades SET fees_pct=NULL, net_pnl_pct=NULL,
               signal_data=json_set(signal_data, '$.kernel_backtest_size_fraction', 0.25,
                   '$.netting_close_mode', 'disaster_stop', '$.close_reason', 'disaster_stop',
                   '$.netting_disaster_stop', json('true'),
                   '$.netting_disaster_stop_oid', json_extract(signal_data, '$.exit_exchange_order_id'))
               WHERE strategy_id=?""", (sid,),
        )

    monkeypatch.setattr(probation_costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(probation_costs, "_read_account", lambda *_: (fills, funding))
    assert live_attribution.refresh_daily_summary()["overall"]["count"] == 0
    assert probation_costs.review_all_pending()["verified_trades"] == 5
    report = live_attribution.refresh_daily_summary()
    assert report["overall"]["count"] == 5
    # Each $1 gross win paid $0.08 in fees and $0.20 in funding on $50 margin.
    assert report["overall"]["total_pnl_usd"] == pytest.approx(3.60)
    family = report["by_strategy"][sid]["family"]
    assert report["by_family"][family]["decay_count"] == 5
    with db.get_db() as conn:
        feedback = creation_research.load_discovery_feedback(conn)
        assert feedback["has_signal"]
        assert feedback["family_decay"][family]["decay_bps"] == pytest.approx(-64)
        # A ledger correction invalidates its receipt and breaks the five-trade minimum.
        conn.execute("UPDATE trades SET fill_exit_price=102 WHERE id='3'")
    refreshed = live_attribution.refresh_daily_summary()
    assert refreshed["overall"]["count"] == 4
    with db.get_db() as conn:
        assert not creation_research.load_discovery_feedback(conn)["has_signal"]
