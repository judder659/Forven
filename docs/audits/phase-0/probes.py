"""Print synthetic Phase 0 observations. Run with Python -I in a disposable source copy."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


def observe(root: Path) -> None:
    from forven import billing_guard, db, shared_pool, strategy_creation
    from forven.agents import execution_state
    from forven.api_domains.agents_fleet import build_yield
    from forven.api_domains.analytics import get_strategy_performance
    from forven.gauntlet import portfolio_fit
    from forven.jobs.overnight_summary import _gather_trade_stats
    from forven.trade_accounting import net_pnl_sql
    from forven.transition_evidence import VISIBLE_BASELINE_SQL

    if not db.FORVEN_DB.resolve().is_relative_to(root):
        raise RuntimeError("Unexpected database path")
    results = root / "results"
    results.mkdir(exist_ok=True)
    db.init_db()
    report = {}
    first = strategy_creation.submit_idea(title="Pullback", text="First distinct idea")
    second = strategy_creation.submit_idea(title="Pullback", text="Second distinct idea")
    with db.get_db() as conn:
        rows = conn.execute(
            "SELECT id,status,json_extract(input_data,'$.operator_idea.text') text FROM agent_tasks"
        )
        report["submissions"] = [first, second, [dict(row) for row in rows]]
    state = execution_state.load_execution(first["task_id"], "strategy-developer")
    token = execution_state.current_execution.set(state)
    try:
        execution_state.record_response(
            "test-provider", "unpriced-model", {"input_tokens": 10000, "output_tokens": 1000}
        )
    finally:
        execution_state.current_execution.reset(token)
    with patch.object(billing_guard, "get_daily_cost_cap", return_value=0.05):
        report["billing"] = {
            "usage": execution_state.task_usage(first["task_id"]),
            "yield_spend": build_yield(1)["spend"],
            "guard": billing_guard.check_daily_cost_cap(),
        }
        with patch.object(billing_guard, "get_db", side_effect=RuntimeError("synthetic read failure")):
            report["guard_on_read_error"] = billing_guard.check_daily_cost_cap()
    with db.get_db() as conn:
        conn.execute("INSERT INTO agent_spend_daily(day,agent_id,cost_usd) VALUES('2026-09-01','audit',4.50)")
        conn.execute(
            """INSERT INTO strategies(id,name,origin_agent_id,created_at)
               VALUES ('S99','audit','audit','2026-09-01T19:00:00+00:00')"""
        )
        for sid in ("S01", "S02"):
            conn.execute(
                """INSERT INTO strategies(id,name,symbol,status,stage)
                   VALUES(?,?,'BTC/USDT','live_graduated','live_graduated')""", (sid, sid)
            )
    window = build_yield(1, now=datetime(2026, 9, 2, 1, tzinfo=timezone.utc))
    report["window"] = {
        "since": window["since"],
        "strategy_count": sum(s["id"] == "S99" for s in window["strategies"]),
        "audit_spend": window["spend"].get("audit"),
    }
    brief = portfolio_fit.live_portfolio_coverage_brief()
    report["no_data"] = {k: brief.get(k) for k in (
        "effective_bets", "mean_pairwise_corr", "direction_priority", "long_trade_share"
    )}

    def add_result(sid: str, rid: str, n: int, created: str, market: str = "BTC/USDT") -> None:
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO backtest_results(strategy_id,result_id,symbol,created_at,metrics_json)
                   VALUES(?,?,?,?,?)""", (sid, rid, market, created, json.dumps({"total_trades": n}))
            )
        pts = [{"timestamp": "2026-01-01", "equity": 100}, {"timestamp": "2026-04-01", "equity": 102}]
        (results / (rid + "_equity_full.json")).write_text(json.dumps(pts), encoding="utf-8")

    ids = ["S01", "S02"]
    add_result("S01", "current1", 20, "2026-05-01")
    report["cached_return_ids"] = sorted(portfolio_fit._build_cohort_bundle(ids)["returns"])
    bundle = portfolio_fit._build_cohort_bundle(ids, force_refresh=True)
    report["return_count_from_two_points"] = len(bundle["returns"].get("S01", {}))
    report["unmatched_peer"] = shared_pool.dynamic_sizing_amount(
        1000, "S01", ["S02"], settings={"live_allocator": "pool"}
    )[1]
    add_result("S02", "current2", 20, "2026-05-01")
    bundle = portfolio_fit._build_cohort_bundle(ids, force_refresh=True)
    report["sparse_pair"] = bundle["pairwise_corr"].get(("S01", "S02"))
    report["zero_sharpe"] = portfolio_fit.evaluate_portfolio_fit("S01", {"sharpe_ratio": 0.0})["candidate_sharpe"]
    add_result("S01", "older1", 50, "2025-05-01", "ETH/USDT")
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id='older1'", (json.dumps({"what_if": True}),))
        visible = conn.execute(
            f"SELECT result_id FROM backtest_results br WHERE strategy_id='S01' AND {VISIBLE_BASELINE_SQL}"
        )
        report["visible_results"] = [row[0] for row in visible]
        report["fit_selected"] = portfolio_fit._find_strategy_artifacts(conn, ["S01"]).get("S01", {}).get("result_id")
        conn.execute(
            """INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,entry_price,size,
                   leverage,execution_type,pnl_usd,pnl_pct,net_pnl_pct,fees_pct,opened_at,closed_at)
               VALUES ('one','S01','S01','BTC','long','CLOSED',1000,1,1,'live',1,.001,-.001,.002,
                       '2026-05-01T00:00:00Z','2026-05-02T00:00:00Z')"""
        )
        report["net"] = conn.execute(f"SELECT {net_pnl_sql()} FROM trades").fetchone()[0]
    report["overnight"] = _gather_trade_stats("2026-04-30")
    report["performance"] = get_strategy_performance()
    side = {"by_side": {
        "long": {"total_trades": 21, "total_return_pct": -0.05, "profit_factor": 0.7},
        "short": {"total_trades": 30, "total_return_pct": 0.1, "profit_factor": 1.5},
    }}
    report["leg_text"] = portfolio_fit.evaluate_side_expectancy(side)["detail"]
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))


def main() -> None:
    source = Path(__file__).resolve().parents[3]
    if not sys.flags.isolated or (source / ".env").exists() or (source / ".git").exists():
        raise SystemExit("Use python -I from a disposable source export without .git or .env")
    sys.path.insert(0, str(source))
    with tempfile.TemporaryDirectory(prefix="phase-zero-") as directory:
        root = Path(directory).resolve()
        env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "PATH", "LANG", "TMPDIR"}}
        env.update(HOME=directory, USERPROFILE=directory, FORVEN_HOME=str(root / "profile"),
                   FORVEN_DATA_DIR=str(root / "ohlcv"), FORVEN_REPO_RESULTS_DIR=str(root / "results"),
                   FORVEN_ALLOW_MAINNET="0", FORVEN_EXECUTION_MODE="paper", FORVEN_DEFAULT_SEED_DATA="")
        with patch.dict(os.environ, env, clear=True):
            observe(root)


if __name__ == "__main__":
    main()
