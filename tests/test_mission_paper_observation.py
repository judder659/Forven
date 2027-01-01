"""Paper source isolation, matched samples and deterministic discovery checks."""

from __future__ import annotations

from collections.abc import Iterator
import json
from math import prod
import sqlite3
from statistics import correlation

import pytest

from forven.db import SCHEMA_SQL
from forven.research_missions.paper_observation import observe, previous
from tests.mission_paper_helpers import A, B, C, change_fills, seed_book

END = "2026-12-30T00:00:00.000000+00:00"
START = previous(END)
OVERLAP = f"overlap:{A}:{B}"


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA_SQL)
    seed_book(conn, END)
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def test_point_in_time_book_is_read_only_and_repeatable(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA query_only=ON")
    first, second = observe(db, START), observe(db, END)
    assert first["start"] == previous(START)
    assert first["end"] == second["start"] == START
    assert second["end"] == END
    assert second["cohort"] == first["cohort"]
    assert second["evidence_revision"] != first["evidence_revision"]
    assert second == observe(db, "2026-12-29T20:00:00-04:00")
    assert second["environment"] == "paper"
    assert second["members"] == [A, B, C]
    assert not second["limitations"]
    assert [item["key"] for item in first["issues"]] == [OVERLAP]
    assert [item["key"] for item in second["issues"]] == [OVERLAP]
    assert second["issues"][0]["eligible"] and second["issues"][0]["route"] == "brain"
    assert OVERLAP in second["assessed_keys"]
    assert first["metrics"]["expectations"][A]["reason"]
    assert second["metrics"]["expectations"][A]["delta"] == 0
    assert second["metrics"]["coverage"][A]["ticks"] == 168
    assert second["metrics"]["coverage"][A]["last_mark"] == "2026-12-29T23:00:00.000000+00:00"
    assert second["metrics"]["regimes"]["opportunities"] == {"TREND_UP": 28, "HIGH_VOL": 14}
    assert second["metrics"]["trades"] == 42


def test_weights_use_concurrent_marks_and_same_total(db: sqlite3.Connection) -> None:
    exposure = observe(db, END)["metrics"]["exposure"]
    assert exposure["samples"] == 42
    assert exposure["markets"] == {"BTC": .75, "ETH": .25}
    assert exposure["sides"] == {"long": .75, "short": .25}
    assert all(row["gross"] == 100 for row in exposure["snapshots"])
    db.execute("UPDATE scanner_signal_results SET price=300 WHERE strategy_id=? AND ts=?", (
        C, "2026-12-23T01:00:00+00:00"))
    updated = observe(db, END)["metrics"]["exposure"]
    assert updated["snapshots"][0]["markets"]["BTC"] == .5
    assert updated["snapshots"][1]["markets"]["BTC"] == .75
    assert updated["markets"]["BTC"] == pytest.approx((.5 + 41 * .75) / 42)


@pytest.mark.parametrize("variant", ["same", "opposite", "independent", "constant"])
def test_alignment_against_independent_reference(db: sqlite3.Connection, variant: str) -> None:
    xs = [v / 1000 for v in [3, 2, -4, -1, 3, -1, 5, 1, -2, -1, 1, 2, 1, 3]]
    ys = {"same": xs, "opposite": [-x for x in xs], "constant": [.002] * 14,
          "independent": [.001, .002, .001, .001, -.003, .001, .002, -.002, 0, -.001, .002, 0, .001, 0]}[variant]
    change_fills(db, B, START, returns=ys)
    obs = observe(db, END)
    pair = obs["metrics"]["pairs"][0]
    assert pair["samples"] == 14 and pair["days"] == 7
    assert pair["periods"][0] == START
    assert pair["same_side_overlap"] == pytest.approx(160 / 180)
    if variant == "constant":
        assert pair["correlation"] is None and pair["reason"]
        assert OVERLAP not in obs["assessed_keys"]
    else:
        assert pair["correlation"] == pytest.approx(correlation(xs, ys))
        assert OVERLAP in obs["assessed_keys"]
    if variant == "same":
        assert pair["shared_loss_days"] == 2
        assert pair["common_drawdown_days"] == 4
    else:
        assert not any(issue["key"] == OVERLAP for issue in obs["issues"])


@pytest.mark.parametrize("statement", [
    "UPDATE trades SET signal_data=json_remove(signal_data,'$.total_fees_usd')",
    "UPDATE trades SET net_pnl_pct=NULL",
    "UPDATE trades SET direction='unknown'",
    "UPDATE trades SET signal_data=json_set(signal_data,'$.validation_result_id','wrong')",
    "UPDATE trades SET signal_data=json_set(signal_data,'$.execution_assumptions.fee_bps',99)",
    "UPDATE trades SET signal_data=json_set(signal_data,'$.gross_pnl_usd',99)",
    "UPDATE trades SET signal_data=json_set(signal_data,'$.funding_complete',0)",
    "UPDATE trades SET signal_data='{'",
    "UPDATE trades SET signal_data=json_remove(signal_data,'$.kernel_regime')",
    "UPDATE scanner_signal_results SET price=0",
    "DELETE FROM scanner_signal_results",
    "DELETE FROM trades",
])
def test_unavailable_is_not_resolved_or_zero(db: sqlite3.Connection, statement: str) -> None:
    db.execute(statement + " WHERE strategy_id=?", (A,))
    obs = observe(db, END)
    assert obs["limitations"]
    assert not obs["metrics"]["scenarios"]["available"]
    assert not obs["assessed_keys"]
    assert obs["metrics"]["pairs"][0]["correlation"] is None
    assert obs["metrics"]["expectations"][A]["reason"]
    assert all(issue["route"] == "operator" and not issue["eligible"] for issue in obs["issues"])


def test_required_overlap_and_gaps_are_not_imputed(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM trades WHERE strategy_id=? AND opened_at>=? AND opened_at<'2026-12-26'", (A, START))
    obs = observe(db, END)
    pair = obs["metrics"]["pairs"][0]
    assert pair["samples"] == 8 and pair["correlation"] is None
    assert "10 matched" in pair["reason"]
    assert not obs["assessed_keys"] and not obs["metrics"]["scenarios"]["available"]


def test_one_stale_bar_or_unknown_mark_is_not_a_flat_interval(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM scanner_signal_results WHERE strategy_id=? AND ts='2026-12-29T23:00:00+00:00'", (A,))
    result = observe(db, END)
    assert any("stale marks" in reason for reason in result["limitations"])
    assert not result["assessed_keys"]
    assert "reason" in result["metrics"]["exposure"]


def test_risk_incident_does_not_become_a_research_question(db: sqlite3.Connection) -> None:
    db.execute("UPDATE scanner_signal_results SET block_reason='risk_halt' WHERE strategy_id=?", (B,))
    obs = observe(db, END)
    assert any(i["route"] == "risk" for i in obs["issues"])
    assert not obs["assessed_keys"]


def test_foreign_books_later_events_and_mutable_display_fields_do_not_change_digest(db: sqlite3.Connection) -> None:
    expected = observe(db, END)
    db.execute("UPDATE strategies SET stage='live_graduated',name='FUTURE_SECRET'")
    for lane in ("live", "simulation", "probation", "replay", "paper"):
        db.execute(
            "INSERT INTO trades(id,strategy_id,strategy,asset,direction,execution_type,"
            "opened_at,created_at,signal_data) VALUES(?,?,?,?,?,?,?,?,'{\"paper_test_simulation\":true}')",
            (lane, A, A, "BTC", "short", lane, START, START))
    db.execute("UPDATE trades SET signal_data='{}' WHERE execution_type<>'paper'")
    db.execute("INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at) "
               "VALUES(?,'paper','probation',?)", (A, END))
    db.execute("INSERT INTO trades(id,strategy_id,strategy,asset,direction,execution_type,opened_at,created_at) "
               "VALUES('future',?,?,'BTC','short','paper',?,?)", (A, A, END, END))
    db.execute("INSERT INTO scanner_signal_results(ts,strategy_id,symbol,signal_type,price,metrics_json) "
               "VALUES(?,?,'BTC','entry',10,'{\"environment\":\"live\"}')", (START, A))
    assert expected == observe(db, END)
    assert "FUTURE_SECRET" not in json.dumps(expected)


def test_changed_membership_or_revision_is_incomparable(db: sqlite3.Connection) -> None:
    old = observe(db, START)
    db.execute("INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at) "
               "VALUES(?,'paper','probation','2026-12-24T00:00:00+00:00')", (C,))
    result = observe(db, END)
    assert C not in result["members"] and result["cohort"] != old["cohort"]
    assert result["limitations"] and not result["assessed_keys"]
    assert result["metrics"]["expectations"][A]["reason"]
    assert old == observe(db, START)
    db.execute("INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at,details_json) "
               "SELECT strategy_id,'paper','paper','2026-12-25T00:00:00+00:00',"
               "json_set(details_json,'$.execution_validation.contract.params_hash','v2') "
               "FROM strategy_events WHERE strategy_id=?", (A,))
    changed = observe(db, END)
    assert changed["revisions"][A] != result["revisions"][A]
    assert not changed["assessed_keys"]


def test_cross_boundary_close_cannot_leak_future_result(db: sqlite3.Connection) -> None:
    db.execute("UPDATE trades SET closed_at=? WHERE strategy_id=? AND opened_at LIKE '2026-12-29T13%'", (END, A))
    current = observe(db, END)
    db.execute("UPDATE trades SET status='OPEN',closed_at=NULL,signal_data=NULL,net_pnl_pct=NULL "
               "WHERE strategy_id=? AND closed_at=?", (A, END))
    assert observe(db, END) == current
    assert not current["assessed_keys"]


def test_deterioration_requires_matched_paper_samples(db: sqlite3.Connection) -> None:
    change_fills(db, C, START, returns=[-.004] * 14)
    result = observe(db, END)
    row = result["metrics"]["expectations"][C]
    assert row["delta"] < -.02 and row["worse_days"] == 7
    key = f"deterioration:{C}"
    assert key in result["assessed_keys"]
    assert any(i["key"] == key and i["eligible"] for i in result["issues"])
    db.execute("UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,'$.regime','range_bound') "
               "WHERE strategy_id=? AND ts>=?", (C, START))
    changed = observe(db, END)
    assert "Regime mix" in changed["metrics"]["expectations"][C]["reason"]
    assert key not in changed["assessed_keys"]


def test_retention_and_joint_exclusion_depend_on_distinct_coverage(db: sqlite3.Connection) -> None:
    replay = observe(db, END)["metrics"]["scenarios"]
    assert replay["available"] and "simulation" in replay["kind"]
    assert replay["alternatives"] and "Independent review" in replay["review"]
    by_remove = {tuple(row["remove"]): row for row in replay["rows"]}
    assert not by_remove[(A,)]["lost_coverage"] and not by_remove[(B,)]["lost_coverage"]
    assert by_remove[(A, B)]["lost_coverage"] == ["BTC/TREND_UP"]
    assert by_remove[(C,)]["lost_coverage"] == ["ETH/HIGH_VOL"]
    assert by_remove[()]["delta"] == 0
    assert all(row["delta"] < 0 for row in replay["rows"][1:])
    for sid in (A, B, C):
        assert replay["standalone"][sid]["net"] > 0
    # Independently reconstruct the equally funded daily control incl. its spare cash slot.
    returns = [[v for (v,) in db.execute(
        "SELECT net_pnl_pct FROM trades WHERE strategy_id=? AND opened_at>=? ORDER BY opened_at", (sid, START))]
        for sid in (A, B, C)]
    control = prod(1 + sum((1 + v[i]) * (1 + v[i + 1]) - 1 for v in returns) / 4 for i in range(0, 14, 2))
    assert by_remove[()]["net"] == pytest.approx(control - 1)
    assert by_remove[(A,)]["shared_loss_days"] is not None
    assert len(by_remove[(A,)]["leave_one_day_out_delta"]) == 2


def test_matched_paper_challenger_only_in_isolated_alternatives(db: sqlite3.Connection) -> None:
    db.execute("UPDATE trades SET execution_type='paper_challenger' WHERE strategy_id=?", (C,))
    obs = observe(db, END)
    assert obs["members"] == [A, B]
    replay = obs["metrics"]["scenarios"]
    additions = [r for r in replay["rows"] if r["add"] == C]
    assert [r["remove"] for r in additions] == [[], [A], [B]]
    assert all(r["added_coverage"] == ["ETH/HIGH_VOL"] for r in additions)
    db.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=?", (C,))
    unmatched = observe(db, END)["metrics"]["scenarios"]
    assert unmatched["alternatives"] and unmatched["unmatched_challengers"] == [C]
    assert not any(r["add"] for r in unmatched["rows"])


def test_real_execution_outcomes_and_persisted_kernel_closes(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the scanner's actual outcome patch and paper settlement without an exchange."""
    from contextlib import nullcontext

    from forven.execution_observations import record_execution_outcome
    from forven.strategies.execution_contract import make_contract
    from forven.strategies.execution_kernel import cost_breakdown_usd
    from forven.trade_state import TradeCloseBatch, close_trade_record

    db.row_factory = sqlite3.Row
    monkeypatch.setattr("forven.db.get_db_best_effort", lambda: nullcontext(db))
    contract = make_contract(
        runtime_type="supertrend", asset="BTC/USDT", timeframe="1h", params={},
        identity={"source": "builtin"}, leverage=1, fee_bps=4.5, slippage_bps=2.0,
        initial_capital=100, execution_controls=None, trade_mode="both", regime_gate=False,
        include_funding=True, warmup=210)
    details = {"execution_validation": {
        "contract": contract, "verified": True, "reason": None, "result_id": f"confirmed-{A}",
    }}
    db.execute("UPDATE strategy_events SET details_json=? WHERE strategy_id=?", (json.dumps(details), A))
    batch = TradeCloseBatch(db)
    for row in db.execute("SELECT * FROM trades WHERE strategy_id=?", (A,)).fetchall():
        tid = row["id"]
        entry = {
            **json.loads(row["signal_data"]),
            "execution_assumptions": {"fee_bps": 4.5, "slippage_bps": 2, "include_funding": True},
            "direction": "long", "source": "scanner.kernel", "kernel_managed": True,
            "kernel_entry_time": row["opened_at"], "kernel_regime": "TREND_UP", "kernel_entry_bar": 327,
            "kernel_equity_at_entry": 100, "kernel_size_fraction": row["size"],
            "validation_result_id": f"confirmed-{A}", "validation_timeframe": "1h",
        }
        db.execute("UPDATE trades SET status='OPEN',closed_at=NULL,signal_data=?,source=NULL,"
                   "regime='TREND_UP',fill_entry_price=100,net_pnl_pct=NULL,pnl_usd=NULL WHERE id=?",
                   (json.dumps(entry), tid))
        signal_id = db.execute("SELECT id FROM scanner_signal_results WHERE strategy_id=? AND ts=?",
                               (A, row["opened_at"])).fetchone()[0]
        db.execute("UPDATE scanner_signal_results SET metrics_json=json_remove(metrics_json,'$.regime'),executed=0,block_reason='evaluation_only' "
                   "WHERE id=?", (signal_id,))
        record_execution_outcome(
            {"strategy_id": A, "strategy": {"asset": "BTC"}, "signal_result_ids": {"entry": signal_id}},
            {}, {tid: {"status": "OPEN", "fill_entry_price": 100}}, {}, [],
        )
        exit_price = row["fill_exit_price"]
        costs = cost_breakdown_usd(equity_at_entry=100, leverage=1, size_fraction=row["size"],
                                   fee_bps=4.5, slippage_bps=2, net_pnl_usd=row["pnl_usd"],
                                   exit_notional_ratio=exit_price / 100)
        close = close_trade_record(
            tid, exit_price=exit_price, signal_exit_price=exit_price, closed_at=row["closed_at"], batch=batch,
            close_price_source="kernel", extra_signal_data={"funding_complete": True, **costs},
            pnl_override={"net_pnl_pct": row["net_pnl_pct"], "pnl_pct": row["net_pnl_pct"],
                          "pnl_usd": row["pnl_usd"], "equity_fraction": True},
        )
        assert close and close["updated"]
    obs = observe(db, END)
    assert not obs["limitations"]
    assert obs["metrics"]["regimes"]["unclassified"] == 0
    assert obs["metrics"]["regimes"]["opportunities"]["TREND_UP"] == 28
    assert obs["metrics"]["expectations"][A]["delta"] == 0
    assert obs["issues"][0]["key"] == OVERLAP
    # Guessing a regime by strategy, proximity or another week's ID would hide this gap.
    db.execute("UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,'$.trade_ids',json_array('unknown')) "
               "WHERE strategy_id=? AND signal_type='entry' AND ts>=?", (A, START))
    changed = observe(db, END)
    assert changed["metrics"]["regimes"]["unclassified"] == 14
    assert changed["metrics"]["regimes"]["reason"]
    assert changed["metrics"]["expectations"][A]["reason"]
    assert f"deterioration:{A}" not in changed["assessed_keys"]
    assert OVERLAP in changed["assessed_keys"]


def test_recheck_requires_original_admission_link(db: sqlite3.Connection) -> None:
    original = observe(db, START)
    db.execute("""
        INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at,actor,details_json)
        SELECT strategy_id,'paper','paper',?,'paper_engine_revalidation',json_set(
               details_json,'$.event','paper_engine_revalidation','$.admission_id',id,
               '$.original_result_id',json_extract(details_json,'$.execution_validation.result_id'),
               '$.execution_validation.scope','paper_only','$.execution_validation.result_id','new-result')
        FROM strategy_events WHERE strategy_id=?
    """, (START, A))
    db.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.validation_result_id','new-result') "
               "WHERE strategy_id=? AND opened_at>=?", (A, START))
    current = observe(db, END)
    assert current["cohort"] != original["cohort"]
    assert current["metrics"]["expectations"][A]["reason"]
    assert not current["metrics"]["admission_replay"]["available"]
    assert not current["limitations"]
    assert observe(db, START) == original
    # Correction of the admission date changes the frozen cohort even
    # when the later revalidation and its result ID remain identical.
    db.execute("UPDATE strategy_events SET created_at='2026-12-20T00:00:00Z' "
               "WHERE strategy_id=? AND from_state!='paper'", (A,))
    corrected = observe(db, END)
    assert corrected["cohort"] != current["cohort"]
    assert corrected["metrics"]["admission_replay"]["available"]
    db.execute("UPDATE strategy_events SET details_json=json_set(details_json,'$.admission_id',-1) "
               "WHERE actor='paper_engine_revalidation'")
    assert not observe(db, END)["assessed_keys"]


def test_unrelated_prose_cannot_alter_paper_evidence(db: sqlite3.Connection) -> None:
    before = observe(db, END)
    db.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.comment','UNRELATED')")
    db.execute("UPDATE scanner_signal_results SET metrics_json=json_set(coalesce(metrics_json,'{}'),"
               "'$.comment','UNRELATED')")
    db.execute("UPDATE strategy_events SET details_json=json_set(details_json,'$.comment','UNRELATED')")
    assert observe(db, END) == before


def test_concentration_requires_sufficient_exposed_hours(db: sqlite3.Connection) -> None:
    change_fills(db, C, size=.05)
    obs = observe(db, END)
    expected = {"concentration:markets:BTC", "concentration:sides:long", OVERLAP}
    assert expected == {i["key"] for i in obs["issues"]}
    db.execute("UPDATE trades SET closed_at=strftime('%Y-%m-%dT%H:%M:%S+00:00',opened_at,'+1 hour')")
    thin = observe(db, END)
    assert thin["metrics"]["exposure"]["samples"] == 14
    assert not thin["assessed_keys"]


def test_new_admission_native_kernel_week(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """An actual kernel week for the new member. All dependencies stay local."""
    from datetime import datetime, timedelta

    from forven import scanner, trade_state
    from forven.strategies.paper_reconcile import ReconcileAction

    db.row_factory = sqlite3.Row
    db.execute("UPDATE strategy_events SET created_at=? WHERE strategy_id=?", (START, C))
    db.execute("DELETE FROM trades WHERE strategy_id=?", (C,))
    db.execute("DELETE FROM scanner_signal_results WHERE strategy_id=? AND ts<?", (C, START[:10]))
    # SQLite's created_at default uses the wall clock. Use our generated
    # recording clock for this column only, without rewriting any fill.
    db.execute("""CREATE TEMP TRIGGER paper_fixture_clock AFTER INSERT ON trades
                  BEGIN UPDATE trades SET created_at=NEW.opened_at WHERE id=NEW.id; END""")
    proof = json.loads(db.execute("SELECT details_json FROM strategy_events WHERE strategy_id=?",
                                  (C,)).fetchone()[0])["execution_validation"]
    strat = {"asset": "ETH", "timeframe": "1h", "stage": "paper",
             "execution_contract": {**proof["contract"], "result_id": proof["result_id"]}}
    monkeypatch.setattr(scanner, "get_db", lambda: db)
    monkeypatch.setattr(scanner, "register", lambda *a, **kw: None)
    monkeypatch.setattr(scanner, "_scanner_float_setting", lambda key, default: default)
    monkeypatch.setattr(scanner, "_scanner_bool_setting", lambda key, default: default)
    monkeypatch.setattr(scanner, "_paper_include_funding_enabled", lambda: True)
    monkeypatch.setattr(trade_state, "get_db_immediate", lambda: db)
    monkeypatch.setattr(trade_state, "_after_trade_close", lambda result: None)
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("Unexpected network access"))
    for i in range(14):
        opened = datetime.fromisoformat(START) + timedelta(hours=1 + i * 12)
        action = ReconcileAction("open", "short", opened.isoformat(), position={
            "entry_price": 100.0, "size_fraction": .25, "regime": "volatile", "stop_price": 110.0,
        })
        assert scanner._kernel_open_paper_trade(C, strat, action, sizing_equity=100, leverage=1)
        row, = scanner._get_open_trades(C)
        trade = {
            "exit_price": 98.987654321 + i % 3, "exit_time": (opened + timedelta(hours=3)).isoformat(),
            "funding_applied": True, "funding_complete": True, "funding_cost_pct_raw": 0.0000123,
            "size_fraction_raw": .25,
        }
        assert scanner._kernel_close_recorded(C, strat, row, trade, "short")
    assert {r[0] for r in db.execute("SELECT execution_type FROM trades WHERE strategy_id=?", (C,))} == {"paper"}
    obs = observe(db, END)
    assert not obs["limitations"]
    assert obs["metrics"]["coverage"][C]["trades"] == 14
    replay = obs["metrics"]["admission_replay"]
    assert replay["available"] and replay["control"] == [A, B]
    assert replay["admitted_at"] == {C: START}
    assert [r["remove"] for r in replay["rows"] if r["add"] == C] == [[], [A], [B]]


@pytest.mark.parametrize("change", [
    "size=.05",
    "opened_at=strftime('%Y-%m-%dT%H:%M:%S+00:00',opened_at,'+169 minutes')",
    "entry_price=200,fill_entry_price=200",
    "exit_price=200,fill_exit_price=200",
    "fill_exit_price=NULL",
    "signal_data=json_set(signal_data,'$.sizing.units',.07)",
    "signal_data=json_remove(signal_data,'$.sizing')",
    "signal_data=json_set(signal_data,'$.sizing_filled_units',.05)",
    "signal_data=json_set(signal_data,'$.kernel_size_fraction',.1)",
    "signal_data=json_set(signal_data,'$.filled_size',.05)",
    "signal_data=json_set(signal_data,'$.price',50)",
    "signal_data=json_set(signal_data,'$.close_funding_usd',1)",
    "signal_data=json_set(signal_data,'$.funding_cost_pct',.005)",
    "signal_data=json_set(signal_data,'$.total_fees_usd',-100,'$.gross_pnl_usd',"
    "pnl_usd-100+json_extract(signal_data,'$.slippage_usd'))",
    "signal_data=json_set(signal_data,'$.entry_fee_usd',0)",
    "signal_data=json_set(signal_data,'$.total_fees_usd',0,'$.slippage_usd',"
    "json_extract(signal_data,'$.total_fees_usd')+json_extract(signal_data,'$.slippage_usd'))",
])
def test_economics_cannot_be_proved_by_dollar_totals_alone(db: sqlite3.Connection, change: str) -> None:
    before = observe(db, END)
    db.execute("UPDATE trades SET " + change + " WHERE strategy_id=?", (C,))
    after = observe(db, END)
    assert before["evidence_revision"] != after["evidence_revision"]
    assert not after["assessed_keys"] and not after["metrics"]["scenarios"]["available"]
    assert not after["metrics"]["exposure"]["samples"]


@pytest.mark.parametrize("funding", [.00002, -.00002])
def test_costs_allow_signed_funding_and_bind_same_net_corrections(db: sqlite3.Connection, funding: float) -> None:
    before = observe(db, END)
    change_fills(db, C, funding=funding)
    after = observe(db, END)
    assert before["metrics"] == after["metrics"]
    assert before["evidence_revision"] != after["evidence_revision"]


@pytest.mark.parametrize("flag", ["pending_open_reconcile", "pending_close_reconcile", "risk_halt"])
@pytest.mark.parametrize("lane", ["paper", "paper_challenger"])
def test_unsettled_receipts_and_scanner_halts_in_both_paper_lanes(
    db: sqlite3.Connection, flag: str, lane: str,
) -> None:
    db.execute("UPDATE trades SET execution_type=? WHERE strategy_id=?", (lane, C))
    if flag == "risk_halt":
        db.execute("UPDATE scanner_signal_results SET block_reason='risk_halt' WHERE strategy_id=?", (C,))
    else:
        changed = db.execute("""UPDATE trades SET status='OPEN',closed_at=NULL,
            signal_data=json_set(signal_data,?,1,?,'2026-12-29T18:00:00Z')
            WHERE strategy_id=? AND opened_at LIKE '2026-12-29T13%'""", ("$." + flag, "$." + flag + "_at", C))
        assert changed.rowcount == 1
    obs = observe(db, END)
    assert any(i["route"] == "risk" and i["key"] == f"risk:{C}" for i in obs["issues"])
    assert not obs["assessed_keys"] and not any(i["eligible"] for i in obs["issues"])


def test_incident_recorded_at_cutoff_cannot_rewrite_clean_week(db: sqlite3.Connection) -> None:
    before = observe(db, END)
    db.execute("""UPDATE trades SET signal_data=json_set(signal_data,'$.pending_close_reconcile',1,
               '$.pending_close_reconcile_at','2026-12-29T20:00:00-04:00') WHERE strategy_id=?""", (A,))
    assert before == observe(db, END)


def test_invalid_revision_cannot_hide_a_known_risk_incident(db: sqlite3.Connection) -> None:
    db.execute("UPDATE strategy_events SET details_json='{}' WHERE strategy_id=?", (A,))
    db.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.pending_close_reconcile',1)"
               " WHERE strategy_id=?", (A,))
    obs = observe(db, END)
    assert any(i["route"] == "risk" and i["key"] == f"risk:{A}" for i in obs["issues"])
    assert not obs["assessed_keys"]


def test_fill_and_mark_offsets_resolve_at_the_same_utc_instant(db: sqlite3.Connection) -> None:
    before = observe(db, END)
    # Cross both SQL date boundaries, once for the opening day and once for
    # the closing day. The final trade appears to open on the next local date.
    db.execute("""UPDATE scanner_signal_results SET ts='20261222T200000-0400'
                  WHERE ts='2026-12-23T00:00:00+00:00'""")
    db.execute("""UPDATE scanner_signal_results SET ts='2026-W53-3T02:00:00+03:00'
                  WHERE ts='2026-12-29T23:00:00+00:00'""")
    db.execute("""UPDATE trades SET closed_at='2026-12-22T23:00:00-05:00'
                  WHERE strategy_id=? AND opened_at LIKE '2026-12-23T01%'""", (A,))
    db.execute("""UPDATE trades SET opened_at='20261230T010000+1200'
                  WHERE strategy_id=? AND opened_at LIKE '2026-12-29T13%'""", (A,))
    after = observe(db, END)
    assert before["metrics"] == after["metrics"]
    assert before["assessed_keys"] == after["assessed_keys"]


def test_utc_event_order_preserves_microseconds_before_tie_breaking(db: sqlite3.Connection) -> None:
    # Same SQLite julianday, inserted in reverse order.
    db.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at,details_json)
                  SELECT strategy_id,'gauntlet','paper','2026-12-22T01:00:00.000002Z',details_json
                  FROM strategy_events WHERE strategy_id=?""", (A,))
    db.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at)
                  VALUES(?,'paper','archived','2026-12-21T21:00:00.000001-04:00')""", (A,))
    assert A in observe(db, END)["members"]


def test_total_variation_includes_exactly_twenty_percent(db: sqlite3.Connection) -> None:
    labels = ["TREND_UP", "TREND_DOWN", "HIGH_VOL", "RANGE_BOUND"]
    for start, end, counts in [(previous(START), START, [1, 1, 2, 16]), (START, END, [1, 2, 5, 12])]:
        ids = db.execute("""SELECT id FROM scanner_signal_results WHERE strategy_id=? AND ts>=? AND ts<?
                            ORDER BY matched DESC,ts LIMIT 20""", (A, start[:10], end[:10])).fetchall()
        regimes = [label for label, n in zip(labels, counts, strict=True) for _ in range(n)]
        for (eid,), regime in zip(ids, regimes, strict=True):
            db.execute("""UPDATE scanner_signal_results SET matched=1,signal_type='entry',
                       metrics_json=json_set(metrics_json,'$.regime',?) WHERE id=?""", (regime, eid))
    obs = observe(db, END)
    assert obs["metrics"]["expectations"][A]["delta"] == 0
    assert f"deterioration:{A}" in obs["assessed_keys"]


@pytest.mark.parametrize("source", ["halt", "reconcile"])
@pytest.mark.parametrize("scenario", ["while_paper", "after_departure", "foreign_lane"])
def test_departed_member_risk_respects_original_interval_and_lane(
    db: sqlite3.Connection, source: str, scenario: str,
) -> None:
    db.execute("INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at) "
               "VALUES(?,'paper','probation','2026-12-26T00:00:00+00:00')", (A,))
    lane = "live" if scenario == "foreign_lane" else "paper"
    incident_at = "2026-12-26T00:00:00Z" if scenario == "after_departure" else "2026-12-25T23:00:00Z"
    if source == "halt":
        db.execute("""INSERT INTO scanner_signal_results
                      (ts,strategy_id,symbol,signal_type,block_reason,metrics_json)
                      VALUES(?,?,'BTC','entry','risk_halt',json_object('environment',?))""",
                   (incident_at, A, lane))
    else:
        db.execute("""UPDATE trades SET execution_type=?,status='OPEN',closed_at=NULL,
                      signal_data=json_set(signal_data,'$.pending_close_reconcile',1,
                                           '$.pending_close_reconcile_at',?)
                      WHERE strategy_id=? AND opened_at LIKE '2026-12-25T13%'""", (lane, incident_at, A))
    obs = observe(db, END)
    assert A not in obs["members"] and not obs["assessed_keys"]
    assert any(issue["key"] == f"risk:{A}" for issue in obs["issues"]) == (scenario == "while_paper")


def test_late_fill_uses_observed_time_and_requires_a_historical_key(db: sqlite3.Connection) -> None:
    db.execute("""UPDATE trades SET signal_data=json_set(signal_data,
                  '$.source','scanner.kernel.fill_now','$.late_entry',json('true'),
                  '$.kernel_entry_time',strftime('%Y-%m-%dT%H:%M:%SZ',opened_at,'-1 hour'))
                  WHERE strategy_id=?""", (C,))
    assert not observe(db, END)["limitations"]
    db.execute("""UPDATE trades SET signal_data=json_set(signal_data,
                  '$.kernel_entry_time',strftime('%Y-%m-%dT%H:%M:%SZ',opened_at,'+1 hour'))
                  WHERE strategy_id=?""", (C,))
    assert not observe(db, END)["assessed_keys"]
