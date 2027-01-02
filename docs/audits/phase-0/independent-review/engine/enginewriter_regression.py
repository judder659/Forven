"""P0-03/F13. Exercise the real replay writer and kernel on generated bars."""
import json
from typing import Any

import pandas as pd
import pytest

from forven import api_core, db
from forven.portfolio import engine_replay, engine_review, pool_access
from forven.strategies import backtest
from tests import test_live_engine_review as fixtures
from tests.test_independent_enginedelta import _damage, offline as offline
from tests.test_live_engine_review import pool as pool
from tests.test_scanner_kernel_paper_integration import _frame

# Capture the real writer before the project's pool fixture replaces it.
SUBMIT = api_core.post_backtest_submit


@pytest.fixture(autouse=True)
def real_writer(monkeypatch: pytest.MonkeyPatch, offline: None) -> None:
    frame = _frame(3210)
    frame.index -= pd.Timedelta(hours=210)  # Pre-window indicator context.
    frame["funding_rate"] = 0.00001
    run = backtest.backtest_strategy
    monkeypatch.setattr(fixtures, "END", frame.index[-1].isoformat())
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: run(candles_df=frame.copy(), **kw))
    monkeypatch.setattr(api_core, "_build_backtest_chart_context_payload", lambda **kw: None)
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: None)
    monkeypatch.setattr(api_core, "publish_committed_result", lambda *args: None)

    def save(sid: str, rid: str, params: dict[str, Any], replay: bool) -> None:
        assert not replay
        # The inline worker calls the registry with include_custom=False.
        monkeypatch.setattr(fixtures.registry, "discover", lambda **kwargs: None)
        body = api_core.BacktestSubmitBody(
            strategy_id=sid, symbol="ETH", timeframe="1h", preserve_result=True, whole_window=True,
            fee_bps=3, slippage_bps=1, initial_capital=10000, leverage=1,
            start=fixtures.START, end=fixtures.END, as_of=fixtures.AS_OF,
        )
        assert SUBMIT(body, result_id=rid)["status"] == "succeeded"
        with db.get_db() as conn:
            row = conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (rid,)).fetchone()
            assert (row["start_date"], row["end_date"]) == (fixtures.START, fixtures.END)
            assert json.loads(row["metrics_json"])["total_trades"] > 0

    monkeypatch.setattr(fixtures, "_save", save)


def test_real_writer_cannot_renew_conflicting_baseline(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_core, "post_backtest_submit", SUBMIT)
    sid, good = pool
    _damage(sid + "-baseline", "fingerprint")
    before = db.kv_get(pool_access.APPROVALS)
    assert engine_replay.run_pass() == 2
    view = engine_review.overview()
    states = {i["strategy_id"]: i["status"] for i in view["items"]}
    assert states[good] == "matched"
    renewed = engine_review.approve(view["review_id"], engine_review.CONFIRM)
    after = db.kv_get(pool_access.APPROVALS)
    assert after[good] != before[good]
    assert (states[sid], renewed, after[sid] == before[sid]) == ("held", 1, True)
