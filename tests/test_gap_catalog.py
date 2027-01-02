"""Evidence identity, automatic historical grouping, and pre-allocation checks."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest

from forven import creation_research, db, strategy_creation
from forven.hypotheses import record_data_gap
from forven.research_missions import (
    gap_catalog as catalog,
    gap_investigation,
    gap_resolution as gaps,
)
from forven.strategies import backtest, candidate_checks

pytestmark = pytest.mark.usefixtures("forven_db")


@pytest.fixture
def owners() -> None:
    with db.get_db() as conn:
        conn.executemany(
            "INSERT INTO strategies(id,name) VALUES(?,?)",
            [("S10001", "First"), ("S10002", "Second")],
        )


def report(**kwargs: object) -> dict:
    args = dict(
        title="Missing funding history",
        category="missing_enrichment",
        missing_dataset="DOT/USDT 4h funding rate history 2024-07-01 -> 2026-06-30",
        missing_fields=["funding_rate"],
        linked_strategy_id="S10001",
        requested_by_agent_id="strategy-developer",
    )
    return record_data_gap(**{**args, **kwargs})


def test_known_blocker_is_idempotent_and_preserves_owners_and_review(
    owners: None,
) -> None:
    first = report()
    with db.get_db() as conn:
        gaps.save(
            conn,
            first["id"],
            {"status": "reviewing", "task_id": 441, "version": first["updated_at"]},
        )

    def repeated(i: int) -> dict:
        return report(
            category="market_data",
            title="Funding rate unavailable",
            missing_dataset="Funding_rate for DOT-USDT 4h from 2024-07-01 through 2026-06-30",
            missing_fields=["Funding Rate"],
            linked_strategy_id=f"S1000{i % 2 + 1}",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        repeats = list(pool.map(repeated, range(8)))
    assert all(row["id"] == first["id"] and row["known_blocker"] for row in repeats)
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM data_gap_links").fetchone()[0] == 2
        assert conn.execute("SELECT request_count FROM data_gaps").fetchone()[0] == 2
        assert gaps.get(conn, first["id"])["task_id"] == 441
        assert first["id"] in catalog.brief(
            conn, "strategy-developer", symbol="DOT/USDT", timeframe="4h"
        )
        assert first["id"] in catalog.brief(conn, "brain", include_all=True)
        assert not catalog.brief(conn, "unrelated")
        assert not catalog.brief(
            conn, "strategy-developer", symbol="ETH/USDT", timeframe="4h"
        )
        gaps.save(
            conn, first["id"], {"status": "resolved", "version": first["updated_at"]}
        )
        assert not catalog.brief(
            conn, "strategy-developer", symbol="DOT/USDT", timeframe="4h"
        )


@pytest.mark.parametrize(
    "change",
    [
        {"missing_dataset": "DOT/USDT 4h funding_rate 2023-07-01 -> 2026-06-30"},
        {"missing_dataset": "DOT/USDT 1h funding_rate 2024-07-01 -> 2026-06-30"},
        {"missing_dataset": "BTC/USDT 4h funding_rate 2024-07-01 -> 2026-06-30"},
        {"missing_fields": ["funding_rate", "open_interest"]},
        {"why_it_matters": "Must be Hyperliquid data"},
        {"title": "S10001 historical routing evidence"},
        {"why_it_matters": "Source: workspace:proof.md"},
    ],
)
def test_distinct_scopes_stay_independent(owners: None, change: dict) -> None:
    assert report()["id"] != report(**change)["id"]


def test_legacy_aliases_keep_the_same_owner_and_exact_window(owners: None) -> None:
    why = "Needed to compare signal timing."
    first = report(why_it_matters=why)
    with db.get_db() as conn:
        conn.execute("UPDATE data_gaps SET dedupe_key=json_object('gap',id)")
    second = report(
        category="market_data",
        title="Missing funding rate",
        missing_dataset="Funding Rate for DOT-USDT 4h from 2024-07-01 through 2026-06-30",
        missing_fields=["Funding Rates"],
        why_it_matters=why,
    )
    assert first["id"] == second["id"]
    assert second["request_count"] == 1
    assert (
        first["id"] != report(why_it_matters="Only available after 2025-01-01.")["id"]
    )


def test_repeat_by_existing_owner_retains_stopped_legacy_mission_gap(owners: None) -> None:
    first = report()
    gap_id = first["id"]
    legacy_key = json.dumps(
        {
            "category": first["category"].lower(),
            "missing_dataset": first["missing_dataset"].lower(),
            "missing_fields": first["missing_fields"],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    stopped = {
        "status": "operator", "stopped": True, "decision_id": 22,
        "version": first["updated_at"], "reason": "Operator stopped recovery.",
    }
    mission_key = "brain:mission_gaps:BM-123456789abc"
    mission_links = {gap_id: {"task_id": 10, "agent_id": "quant-researcher"}}
    with db.get_db() as conn:
        # Old versions could share a report across strategy and mission owners.
        conn.execute(
            "UPDATE data_gaps SET dedupe_key=?,request_count=2 WHERE id=?", (legacy_key, gap_id)
        )
        gaps.save(conn, gap_id, stopped)
    db.kv_set(mission_key, mission_links)

    repeated = report()
    assert repeated["id"] == gap_id
    assert repeated["request_count"] == 2
    assert repeated["updated_at"] == first["updated_at"]
    assert report(linked_strategy_id="S10002")["id"] != gap_id
    with db.get_db() as conn:
        assert gaps.get(conn, gap_id) == stopped
        links = conn.execute("SELECT strategy_id FROM data_gap_links WHERE data_gap_id=?", (gap_id,))
        assert [row[0] for row in links] == ["S10001"]
    assert db.kv_get(mission_key) == mission_links


def test_historical_grouping_is_a_projection_and_search_can_find_any_child(
    owners: None,
) -> None:
    first = report()
    second = report(
        missing_dataset="DOT/USDT 4h funding rate history 2023-07-01 -> 2026-06-30"
    )
    with db.get_db() as conn:
        # Simulate earlier versions with original free-form keys.
        conn.execute("UPDATE data_gaps SET dedupe_key=json_object('gap',id)")
        gaps.save(
            conn,
            second["id"],
            {"status": "resolved", "version": second["updated_at"], "decision_id": 22},
        )
    assert report()["id"] == first["id"]
    with db.get_db() as conn:
        page = gaps.listing(conn, grouped=True)
        (group,) = page["items"]
        assert (page["report_total"], page["group_total"], group["open_members"]) == (
            2,
            1,
            1,
        )
        members = gaps.listing(conn, group=group["group_id"])["items"]
        assert {r["id"] for r in members} == {first["id"], second["id"]}
        assert gaps.listing(conn, query=second["id"])["items"][0]["decision_id"] == 22
        assert gaps.listing(conn, kind="software", grouped=True)["total"] == 0
        assert gaps.listing(conn, status="resolved", grouped=True)["report_total"] == 1
        assert conn.total_changes == 0


@pytest.mark.parametrize(
    ("category", "title", "kind"),
    [
        ("validation_evidence", "Missing walk-forward artifact", "validation"),
        ("live_telemetry", "Exchange-native protective stops", "telemetry"),
        ("software_defect", "Funding API error", "software"),
        ("signal_frequency", "Too few liquidation events", "research"),
        ("missing_enrichment", "Funding rate history", "market_data"),
        ("unknown", "Unclear requirement", "other"),
    ],
)
def test_issues_classified_without_guessing_trading_actions(
    category: str, title: str, kind: str
) -> None:
    assert catalog.facet(category, "record", "[]", title).kind == kind


def test_bug_is_not_a_market_download(owners: None) -> None:
    report(category="software_defect", title="Funding API error")
    with db.get_db() as conn:
        row = conn.execute("select * from data_gaps").fetchone()
        assert not gaps.source_for(row, {})
        packet = gap_investigation.packet(conn, row, {}, set(), None)
        assert packet["issue_type"] == "software"
        assert not any(
            op["source"].startswith(("series:", "aligned:")) for op in packet["options"]
        )


def test_too_few_funding_observations_still_offer_exact_series_recovery(owners: None) -> None:
    gap = report(
        title="Too few funding observations",
        missing_dataset="DOT/USDT 4h funding_rate 2025-01-01 -> 2025-01-31",
    )
    source = "aligned:funding:DOT/USDT@4h"
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM data_gaps WHERE id=?", (gap["id"],)).fetchone()
        assert gaps.source_for(row, {}) == source
        packet = gap_investigation.packet(conn, row, {}, set(), None)
        assert packet["issue_type"] == "market_data"
        assert any(option["source"] == source for option in packet["options"])


def test_exploration_skips_unusable_inputs_until_both_markets_recover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = pd.date_range("2025-01-01", periods=6, freq="4h", tz="UTC")

    def window(symbol: str, tf: str, **kwargs: object) -> dict:
        return {
            "bars": 6,
            "start_date": index[0].isoformat(),
            "end_date": index[-1].isoformat(),
        }

    monkeypatch.setattr(candidate_checks, "candidate_window", window)
    monkeypatch.setattr(candidate_checks, "min_feed_coverage_pct", lambda: 80.0)
    ready = False

    def candles(symbol: str, **kw: object) -> pd.DataFrame:
        assert (
            kw["offline_example"]
            and kw["warmup_bars"] == 0
            and kw["end_date"] == index[-1].isoformat()
        )
        frame = pd.DataFrame(
            {
                "close": 1.0,
                "long_liq_usd": 10.0,
                "funding_rate": 0.01,
                "taker_buy_sell_ratio": float("inf"),
            },
            index=index,
        )
        frame.attrs["forven_candle_source"] = {"symbol": symbol}
        if symbol == "XRP/USDT" and not ready:
            frame.loc[index[0], "long_liq_usd"] = float("nan")
        if symbol == "DOT/USDT":
            frame.loc[index[-1], "long_liq_usd"] = float("nan")
        return frame

    monkeypatch.setattr(backtest, "load_backtest_candles", candles)
    recent = [
        ("DOT/USDT", key, "")
        for key in creation_research.QUESTIONS
        if key != "risk_transfer"
    ]
    monkeypatch.setattr(strategy_creation, "_previous_questions", lambda: recent)

    def plan() -> dict:
        return strategy_creation._plan_questions(
            [(1, "DOT/USDT")], ["DOT/USDT", "XRP/USDT"]
        )[1].record

    first = plan()
    assert first["mechanism_id"] != "risk_transfer"
    assert first["input_coverage"]["available"] == ["funding_rate"]
    ready = True
    assert plan()["mechanism_id"] == "risk_transfer"


def test_auto_cycle_persists_coverage_on_the_assigned_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import creation_markets
    from forven.system_pause import set_system_mode

    set_system_mode("auto")
    monkeypatch.setattr(
        creation_markets, "liquid_universe", lambda: ["DOT/USDT", "XRP/USDT"]
    )
    monkeypatch.setattr(
        strategy_creation,
        "creation_settings",
        lambda: {"daily_budget": 4, "max_in_flight": 1},
    )
    monkeypatch.setattr(
        strategy_creation,
        "_previous_questions",
        lambda: [
            ("DOT/USDT", key, "")
            for key in creation_research.QUESTIONS
            if key != "risk_transfer"
        ],
    )

    def coverage(symbol: str, peer: str, timeframe: str, created: str) -> dict:
        return {
            "markets": [symbol, peer],
            "timeframe": timeframe,
            "available": ["funding_rate"],
        }

    monkeypatch.setattr(strategy_creation, "_exploration_coverage", coverage)
    queued = strategy_creation.run_creation_cycle()
    assert queued["status"] == "queued"
    with db.get_db() as conn:
        task = conn.execute(
            "select description, input_data from agent_tasks where id=?",
            (queued["task_ids"][0],),
        ).fetchone()
    data = json.loads(task["input_data"])
    assignment = data["discovery"]
    report = assignment["input_coverage"]
    assert report["timeframe"] == data["target_timeframe"]
    assert report["markets"] == [data["target_symbol"], assignment["comparison_market"]]
    assert assignment["mechanism_id"] != "risk_transfer"
    assert "funding_rate" in task["description"]
