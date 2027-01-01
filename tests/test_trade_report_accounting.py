"""Same closing population through daily, desk, dashboard and morning reports."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from forven.api_domains.analytics import get_strategy_performance
from forven.api_domains.live_fleet import _realized, _recent_fills, build_fleet
from forven.api_domains.paper import get_paper_sessions, get_paper_summary
from forven.api_domains.trading import read_daily_pnl, read_daily_pnl_trades
from forven.api_domains.trading_journal import build_fills, build_journal
from forven.control_plane.status import get_equity_history
from forven.db import count_trades, get_all_trades, get_db, get_recent_trades, get_trade_ledger_page, get_trades_stats
from forven.jobs.overnight_summary import _gather_trade_stats, format_overnight_summary

START = "2026-05-02T00:00:00+00:00"
END = "2026-05-03T00:00:00+00:00"


def _trade(tid: str, **changes: Any) -> None:
    row = {
        "id": tid,
        "strategy": "Same label",
        "strategy_id": "S01",
        "asset": "BTC",
        "direction": "long",
        "status": "CLOSED",
        "entry_price": 1000,
        "size": 1,
        "leverage": 1,
        "execution_type": "live",
        "pnl_usd": 1,
        "pnl_pct": 0.001,
        "net_pnl_pct": -0.001,
        "fees_pct": 0.002,
        "opened_at": "2026-05-01T10:00:00Z",
        "closed_at": "2026-05-02T02:00:00Z",
        **changes,
    }
    if isinstance(row.get("signal_data"), dict):
        row["signal_data"] = json.dumps(row["signal_data"])
    with get_db() as conn:
        conn.execute(f"INSERT INTO trades ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))


def test_gross_gain_is_a_net_loss_on_every_reporting_surface(forven_db: object) -> None:
    _trade("one")
    perf, = get_strategy_performance()
    morning = _gather_trade_stats(START)
    assert morning["total_pnl_usd"] == -1
    assert perf["total_pnl_usd"] == perf["net_pnl_usd"] == -1
    assert perf["gross_pnl_usd"] == 1
    assert perf["fees_usd"] == 2
    assert perf["wins"] == 0 and perf["losses"] == 1
    assert perf["avg_pnl"] == perf["best_trade"] == perf["worst_trade"] == -0.001
    assert perf["return_basis"] == "margin"
    assert get_trades_stats(execution_type="live")["net_pnl"] == -1
    assert read_daily_pnl(month="2026-05", execution_type="live")["summary"]["net_pnl"] == -1
    assert build_fills("live")["fills"][0]["net_pnl_usd"] == -1
    assert get_equity_history()["curve"][0]["pnl"] == -1
    with get_db() as conn:
        assert _realized(conn, datetime.fromisoformat(END))["all"]["net_pnl_usd"] == -1


def test_paper_costs_are_charged_once_and_gross_is_recovered_from_receipt(forven_db: object) -> None:
    with get_db() as conn:
        conn.execute("INSERT INTO strategies(id,name,stage,status) VALUES ('S01','a','paper','paper')")
    _trade(
        "kernel", execution_type="paper", pnl_usd=6.5, net_pnl_pct=0.00065, fees_pct=None,
        signal_data={"pnl_is_equity_fraction": True, "gross_pnl_usd": 10, "total_fees_usd": 3,
                     "funding_usd": -0.5, "slippage_usd": 1},
    )
    day = read_daily_pnl(month="2026-05", execution_type="paper")["summary"]
    drill = read_daily_pnl_trades("2026-05-02", execution_type="paper")["trades"][0]
    fill = build_fills("paper")["fills"][0]
    perf, = get_strategy_performance()
    summary, = _gather_trade_stats(START)["by_scope"]
    assert day["gross_pnl"] == 10 and day["net_pnl"] == 6.5
    for row in (drill, fill, perf, summary):
        assert row["gross_pnl_usd"] == 10
        assert row["net_pnl_usd"] == 6.5
    assert fill["costs_usd"] == 3.5
    assert perf["return_basis"] == "equity" and perf["avg_pnl"] == 0.00065
    assert perf["funding_usd"] == -0.5 and perf["fees_usd"] == 3 and perf["slippage_usd"] == 1


def test_keep_books_and_identically_named_strategies_separate(forven_db: object) -> None:
    _trade("live")
    _trade("paper", execution_type="paper", signal_data={"pnl_is_equity_fraction": True}, pnl_usd=50)
    _trade("other", strategy_id="S02")
    _trade("other-asset", asset="ETH")
    _trade("bot", execution_type="paper", source="bot:b1", pnl_usd=40,
           signal_data={"gross_pnl_usd": 42, "total_fees_usd": 2})
    _trade("test", execution_type="paper", signal_data={"forced_test_signal": True}, pnl_usd=90)
    rows = get_strategy_performance()
    assert len(rows) == 4
    assert {(r["strategy_id"], r["asset"], r["execution_type"]): r["total_pnl_usd"] for r in rows} == {
        ("S01", "BTC", "live"): -1, ("S02", "BTC", "live"): -1,
        ("S01", "ETH", "live"): -1, ("S01", "BTC", "paper"): 50,
    }
    trades = _gather_trade_stats(START, END)
    assert trades["total_pnl_usd"] is None
    scoped = {(r["scope"], r["execution_type"]): r["net_pnl_usd"] for r in trades["by_scope"]}
    assert scoped == {("strategy", "live"): -3, ("strategy", "paper"): 50, ("bot", "paper"): 40}
    text = format_overnight_summary({"trades": trades})
    assert "live" in text and "paper" in text and "bot" in text
    assert "50.00" in text and "40.00" in text and "-3.00" in text


@pytest.mark.parametrize("overrides", [
    {"signal_data": {"pending_close_reconcile": True}},
    {"signal_data": {"partial_close": True}},
    {"signal_data": {"close_incomplete": True}},
    {"signal_data": {"funding_complete": False}},
    {"signal_data": "bad json"},
    {"signal_data": {"gross_pnl_usd": "unknown"}},
    {"signal_data": {"gross_pnl_usd": 35}},
    {"signal_data": {"pnl_is_equity_fraction": True}, "entry_price": None},
    {"signal_data": '{"funding_usd":1e309}'},
    {"signal_data": '{"gross_pnl_usd":1e309,"total_fees_usd":1}'},
    {"signal_data": {"emergency_ledger_adjustment": True}},
    {"signal_data": {"funding_usd": "pending"}},
    {"signal_data": {"gross_pnl_usd": 31, "total_fees_usd": "unknown"}},
    {"signal_data": {"pnl_is_equity_fraction": True, "entry_fee_usd": "pending", "exit_fee_usd": 1}},
    {"signal_data": {"pnl_is_equity_fraction": True, "slippage_usd": "unpriced"}},
    {"net_pnl_pct": None, "pnl_usd": "unknown", "signal_data": {"funding_usd": 0}},
    {"net_pnl_pct": None, "fees_pct": None},
    {"entry_price": None},
    {"fees_pct": "unpriced"},
])
def test_unknown_is_neither_a_win_nor_breakeven(forven_db: object, overrides: dict) -> None:
    _trade("ambiguous", **{"pnl_usd": 30, "net_pnl_pct": 0.028, **overrides})
    perf, = get_strategy_performance()
    assert perf["total_pnl_usd"] is None
    assert perf["wins"] == perf["losses"] == perf["breakeven"] == 0
    assert perf["fees_usd"] is None and perf["slippage_usd"] is None
    assert perf["incomplete_count"] == 1 and perf["measurement_status"] == "unavailable"
    assert perf["avg_pnl"] is None
    trades = _gather_trade_stats(START)
    assert trades["exits"] == 1 and trades["total_pnl_usd"] is None
    assert "unavailable" in format_overnight_summary({"trades": trades}).lower()
    assert get_equity_history()["curve"] == []
    assert build_fills()["fills"][0]["net_pnl_usd"] is None
    assert get_recent_trades()[0]["measurement_status"] == "unavailable"
    day = read_daily_pnl(month="2026-05")["days"][0]
    assert day["wins"] == day["losses"] == day["breakeven"] == 0
    assert day["net_pnl"] is day["measured_net_pnl_usd"] is None
    _trade("measured")
    perf, = get_strategy_performance()
    assert perf["net_pnl_usd"] is None and perf["measurement_status"] == "partial"
    assert perf["measured_net_pnl_usd"] == -1
    assert perf["incomplete_count"] == 1 and perf["losses"] == 1


def test_zero_fees_signed_funding_and_net_margin_fraction(forven_db: object) -> None:
    _trade("credit", net_pnl_pct=None, fees_pct=0, leverage=2, pnl_usd=0, signal_data={"funding_usd": -2})
    _trade("debit", net_pnl_pct=None, fees_pct=0.001, leverage=2, pnl_usd=0, signal_data={"close_funding_usd": 1})
    _trade("flat", net_pnl_pct=0, fees_pct=0, leverage=2, pnl_usd=0, signal_data={"funding_usd": 0})
    row, = get_strategy_performance()
    assert row["wins"] == row["losses"] == row["breakeven"] == 1
    assert row["total_pnl_usd"] == 0.5
    assert row["best_trade"] == 2 / 500 and row["worst_trade"] == -1.5 / 500
    assert row["fees_usd"] == 0.5 and row["funding_usd"] == -1


def test_utc_window_counts_valid_entries_and_closes_once(forven_db: object) -> None:
    _trade("earlier", closed_at="2026-05-02T00:01:00+01:00")
    _trade("close", closed_at="2026-05-01T22:00:00-02:00")
    _trade("reopen", opened_at="2026-05-02T04:00:00Z", closed_at=None, status="OPEN", pnl_usd=100)
    _trade("failed", opened_at=START, closed_at=START, status="FAILED", pnl_usd=100)
    _trade("next", opened_at=START, closed_at=END)
    summary = _gather_trade_stats(START, END)
    assert summary["entries"] == 2 and summary["exits"] == 1 and summary["total_pnl_usd"] == -1
    perf, = get_strategy_performance()
    assert perf["closed_count"] == 3 and perf["open_count"] == 1 and perf["total_pnl_usd"] == -3
    assert perf["total_trades"] == 4
    assert _gather_trade_stats(END, "2026-05-04")["total_pnl_usd"] == -1


def test_calendar_does_not_substitute_net_or_zero_for_missing_paper_gross(forven_db: object) -> None:
    _trade("kernel", execution_type="paper", signal_data={"pnl_is_equity_fraction": True}, pnl_usd=7)
    _trade("legacy", execution_type="paper")
    _trade("next", execution_type="paper", closed_at=END, pnl_usd=0, net_pnl_pct=0, fees_pct=0)
    calendar = read_daily_pnl(month="2026-05", execution_type="paper")
    assert calendar["days"][0]["gross_pnl"] is None and calendar["days"][1]["gross_pnl"] == 0
    assert calendar["summary"]["gross_pnl"] is None and calendar["summary"]["net_pnl"] == 6
    assert get_strategy_performance()[0]["return_basis"] is None
    trades = read_daily_pnl_trades("2026-05-02", execution_type="paper")["trades"]
    assert {t["id"]: t["gross_pnl_usd"] for t in trades} == {"kernel": None, "legacy": 1}


def test_partial_closes_and_missing_costs_match_across_reports(forven_db: object) -> None:
    _trade("costed", opened_at=START)
    _trade("unknown", pnl_usd=30, net_pnl_pct=None, fees_pct=None)
    _trade("child", opened_at=START, pnl_usd=80, net_pnl_pct=0.075, signal_data={
        "partial_close": True, "partial_of": "costed", "funding_complete": False,
        "entry_fee_usd": 2, "exit_fee_usd": 3, "close_reason": "maker_partial_close",
    })
    _trade("sim", pnl_usd=99, signal_data={"forced_test_signal": True})
    end = datetime.fromisoformat(END)
    calendar = read_daily_pnl(month="2026-05")
    summary, day = calendar["summary"], calendar["days"][0]
    stats = get_trades_stats()
    equity = get_equity_history()
    overnight = _gather_trade_stats(START, END)
    with get_db() as conn:
        fleet = _realized(conn, end)["all"]
        recent = _recent_fills(conn, now=end)
    for row in [day, summary, stats, equity, overnight["by_scope"][0], fleet]:
        assert row["measurement_status"] == "partial"
        assert row["measured_count"] == 1 and row["incomplete_count"] == 2
        assert row["measured_net_pnl_usd"] == -1
        assert row["net_pnl_usd" if "net_pnl_usd" in row else "net_pnl"] is None
    assert fleet["wins"] == stats["wins"] == summary["wins"] == 0
    assert summary["green_days"] == summary["flat_days"] == summary["red_days"] == 0
    assert summary["best_day"] is summary["worst_day"] is None
    assert [row["pnl"] for row in equity["curve"] if not row.get("is_current")] == [-1]
    assert overnight["entries"] == 1 and overnight["exits"] == 3
    journal = build_journal(days=1, now=end)["events"]
    assert [event["trade_id"] for event in journal if event["kind"] == "opened"] == ["costed"]
    closes = [{**row, "id": row["trade_id"]} for row in journal if row["kind"] == "closed"]
    for page in (recent, build_fills()["fills"], read_daily_pnl_trades("2026-05-02")["trades"], closes):
        assert {row["id"]: row["net_pnl_usd"] for row in page} == {"child": None, "unknown": None, "costed": -1}
        assert all(row["measurement_status"] == ("complete" if row["id"] == "costed" else "unavailable")
                   for row in page)


def test_ledger_keeps_raw_amounts_and_sorts_on_verified_net_when_requested(forven_db: object) -> None:
    _trade("loss")
    _trade("win", pnl_usd=0, net_pnl_pct=None, fees_pct=0, signal_data={"funding_usd": -2})
    _trade("unpriced", pnl_usd=9, net_pnl_pct=None, fees_pct=None)
    _trade("test", pnl_usd=50, signal_data={"paper_test_simulation": True})
    assert [row["id"] for row in get_all_trades(sort="pnl_usd")] == ["test", "unpriced", "loss", "win"]
    for sort_dir, expected in (("desc", ["win", "loss"]), ("asc", ["loss", "win"])):
        for offset in (0, 1, 2, 3, 4):
            rows, total = get_trade_ledger_page({}, sort="net_pnl_usd", sort_dir=sort_dir, limit=1, offset=offset)
            assert total == 4
            assert [row["id"] for row in rows] == (expected + ["unpriced", "test"])[offset:offset + 1]
    for page in [get_all_trades(), get_recent_trades()]:
        assert {row["id"]: (row["pnl_usd"], row["net_pnl_usd"]) for row in page} == {
            "loss": (1, -1), "win": (0, 2), "unpriced": (9, None), "test": (50, None),
        }


def test_submillisecond_utc_bounds_and_out_of_window_closes(forven_db: object) -> None:
    before = "2026-05-01T23:59:59.999999Z"
    through = "2026-05-03T01:59:59.999999+02:00"
    _trade("prior", opened_at=before, closed_at=before)
    _trade("last", opened_at=through, closed_at=through)
    _trade("future", opened_at=START, closed_at=END, net_pnl_pct=0.5)
    _trade("bad-date", opened_at="not a date", closed_at="2026-05-02T99:99:99Z")
    report = _gather_trade_stats(START, END)
    assert report["entries"] == 2 and report["exits"] == 1
    assert report["total_pnl_usd"] == -1 and report["by_scope"][0]["wins"] == 0
    calendar = read_daily_pnl_trades("2026-05-02")
    assert [row["id"] for row in calendar["trades"]] == ["last"]
    end = datetime.fromisoformat(END)
    with get_db() as conn:
        assert _realized(conn, end)["7d"]["net_pnl_usd"] == -2
    assert {row["trade_id"] for row in build_journal(now=end, days=1)["events"] if row["kind"] == "closed"} == {"last"}
    filters = {"opened_from": "2026-05-02", "opened_to": "2026-05-02"}
    assert count_trades(**filters) == get_trades_stats(**filters)["total"] == 2
    for key in ("opened_at", "net_pnl_usd"):
        for search in ("", "S01"):
            rows, total = get_trade_ledger_page({**filters, "search": search}, sort=key, sort_dir="desc", limit=10, offset=0)
            assert total == 2 and {row["id"] for row in rows} == {"last", "future"}


def test_paper_summary_separates_raw_estimates_test_signals_and_legacy_live_closes(forven_db: object) -> None:
    with get_db() as conn:
        conn.execute("INSERT INTO strategies(id,name,stage,status,created_at) VALUES ('S01','a','paper','paper','2026-01-01')")
    _trade("live", pnl_usd=20)
    _trade("priced", execution_type="paper")
    _trade("kernel", execution_type="paper", pnl_usd=3, signal_data={"pnl_is_equity_fraction": True})
    _trade("test", execution_type="paper", signal_data={"forced_test_signal": True})
    _trade("bot", execution_type="paper", source="bot:alpha")
    _trade("estimate", execution_type="paper", net_pnl_pct=None, fees_pct=None, pnl_usd=10)
    session, = get_paper_sessions()
    trades = {row["id"]: row for row in session["trades"]}
    assert trades["priced"]["net_pnl"] == -1 and trades["priced"]["fees_paid"] == 2
    assert trades["priced"]["funding_pnl"] is None and trades["priced"]["slippage_usd"] is None
    assert trades["estimate"]["net_pnl"] is trades["estimate"]["fees_paid"] is None
    assert trades["kernel"]["gross_pnl"] is None
    assert session["performance"]["avg_pnl_pct"] is None
    result = get_paper_summary()
    for row in (result["totals"], result["sessions"][0]):
        assert row["closed_count"] == 3 and row["win_rate_pct"] == 50
        assert row["measurement_status"] == "partial" and row["incomplete_count"] == 1
        assert row["measured_net_pnl_usd"] == 2 and row["realized_pnl_usd"] is None


def test_calendar_uses_unrounded_amounts_for_rankings_and_total(forven_db: object) -> None:
    _trade("smaller", net_pnl_pct=0.00000003)
    _trade("larger", net_pnl_pct=0.00000004, closed_at=END)
    summary = read_daily_pnl("2026-05")["summary"]
    assert summary["net_pnl"] == pytest.approx(0.0001)
    assert summary["green_days"] == 2
    assert summary["best_day"]["date"] == "2026-05-03" and summary["worst_day"]["date"] == "2026-05-02"


def test_paper_desk_includes_legacy_challenger_and_excludes_live_closes(forven_db: object) -> None:
    with get_db() as conn:
        conn.execute("INSERT INTO strategies(id,name,stage,status,created_at) VALUES ('S01','a','paper','paper','2026-01-01')")
    _trade("paper-win", execution_type="paper", net_pnl_pct=0.004)
    _trade("legacy-loss", execution_type="paper_challenger", net_pnl_pct=-0.006)
    _trade("live-only", execution_type="live", net_pnl_pct=0.03)
    now = datetime.fromisoformat(END)
    fleet = build_fleet("paper", now=now)
    assert get_paper_summary()["totals"]["realized_pnl_usd"] == -2
    assert read_daily_pnl("2026-05", execution_type="paper")["summary"]["net_pnl"] == -2
    for row in [fleet["strategies"][0]["trades"], *fleet["realized"].values()]:
        assert row["closed"] == row["measured_count"] == 2
        assert row["wins"] == row["losses"] == 1
        assert row["net_pnl_usd"] == -2
    expected = {"paper-win": 4, "legacy-loss": -6}
    for page in [fleet["recent_fills"], build_fills("paper")["fills"]]:
        assert {row["id"]: row["net_pnl_usd"] for row in page} == expected
    events = build_journal("paper", now=now)["events"]
    assert {row["trade_id"]: row["net_pnl_usd"] for row in events if row["kind"] == "closed"} == expected
    assert [row["id"] for row in build_fills("live")["fills"]] == ["live-only"]


def test_desk_keeps_subcent_signs_and_costs_before_aggregation(forven_db: object) -> None:
    with get_db() as conn:
        conn.execute("INSERT INTO strategies(id,name,stage,status) VALUES ('S01','a','live_graduated','live_graduated')")
    for tid, gross in [("first", 0.00008), ("second", 0.00008), ("third", 0.00001)]:
        _trade(tid, pnl_usd=gross, net_pnl_pct=None, fees_pct=0.00000004, signal_data={"funding_usd": 0})
    now = datetime.fromisoformat(END)
    fleet = build_fleet("live", now=now)
    details = build_fills("live")["fills"]
    closes = [row for row in build_journal("live", now=now)["events"] if row["kind"] == "closed"]
    for page in [details, closes, fleet["recent_fills"]]:
        assert sum(row["net_pnl_usd"] > 0 for row in page) == 2
        assert sum(row["net_pnl_usd"] < 0 for row in page) == 1
        assert sum(row["net_pnl_usd"] for row in page) == pytest.approx(0.00005)
    assert sum(row["costs_usd"] for row in details) == pytest.approx(0.00012)
    for row in [fleet["strategies"][0]["trades"], *fleet["realized"].values()]:
        assert row["net_pnl_usd"] == pytest.approx(get_trades_stats()["net_pnl"])


@pytest.mark.parametrize("reason", ["stop_loss", "take_profit"])
def test_zero_duration_price_exit_is_activity_only(forven_db: object, reason: str) -> None:
    from forven.evidence_quality import PAPER_EXIT_OK_SQL, stop_issue
    from forven.trade_accounting import trade_reports

    with get_db() as conn:
        conn.execute("INSERT INTO strategies(id,name,stage,status,created_at) VALUES ('S01','a','paper','paper','2026-01-01')")
    for tid, mode, pnl, opened in (
        ("loss", "paper", -0.01, START), ("gain", "paper", 0.01, START),
        ("trial", "paper_challenger", 0.01, START), ("real", "live", 0.01, START),
        ("ok", "paper", 0.01, "2026-05-01T23:59:59+00:00"),
    ):
        _trade(tid, execution_type=mode, opened_at=opened, closed_at=START,
               net_pnl_pct=pnl, pnl_pct=pnl, pnl_usd=pnl * 1000, exit_price=1000 * (1 + pnl),
               signal_data={"close_reason": reason, "late_entry": True, "pnl_is_equity_fraction": True})
    with get_db() as conn:
        held = conn.execute(f"SELECT * FROM trades WHERE NOT ({PAPER_EXIT_OK_SQL})").fetchall()
        assert {r["id"] for r in held} == {"gain", "loss", "trial"}
        for row in held:
            assert stop_issue(dict(row), json.loads(row["signal_data"])) == f"nonpositive_{reason}_duration"
        summaries = {r["execution_type"]: r for r in trade_reports(conn)}
    assert summaries["paper"]["closed_count"] == 3
    assert summaries["paper"]["measured_count"] == 1
    assert summaries["paper"]["measured_net_pnl_usd"] == 10
    assert summaries["paper"]["gross_pnl_usd"] is None
    assert summaries["live"]["measured_count"] == 1
    assert summaries["paper_challenger"]["measured_count"] == 0
    fills = {r["id"]: r for r in build_fills("paper")["fills"]}
    assert fills["loss"]["net_pnl_usd"] is None and fills["gain"]["gross_pnl_usd"] is None
