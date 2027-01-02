"""Snapshot reproductions for the Phase 3 audit. These assert the observed defects.

Copy to tests/ in a disposable checkout and run explicitly as described in
phase-3-audit.md. Convert each observation to the desired behavior in the
regular suite during remediation. No provider, account or real market data.
"""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from forven import db, scanner
from forven.agents import runner
from forven.research_contract import ResearchContract
from forven.research_missions import guidance, policy, portfolio, queries, retrieval, worker
from tests import test_research_portfolio_proposals as paper
from tests.mission_helpers import act, start
from tests.mission_paper_helpers import A, C, seed_book
from tests.test_research_findings import (
    ROOT, _save, client as client, consumer_index as consumer_index, favorable_lake as favorable_lake,
    isolated as isolated, lake_root as lake_root, profile as profile, recorded as recorded,
)
from tests.test_research_guidance import (
    _prompt, _tool, assigned as assigned, reviewed as reviewed, simulated as simulated,
)


@pytest.fixture
def clock(profile: None, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    for switch in ("API_CONTROL_PLANE_ONLY", "RESEARCH_PORTFOLIO", "RESEARCH_PROPOSALS"):
        monkeypatch.setenv("FORVEN_" + switch, "1")
    day = [0]
    monkeypatch.setattr(policy, "now", lambda: paper.at(day[0]))
    with db.get_db_immediate() as conn:
        seed_book(conn, paper.at(21), windows=6)
    return day


@pytest.mark.parametrize("simulation", [True, False])
def test_delayed_mark(
    client: TestClient, clock: list[int], monkeypatch: pytest.MonkeyPatch, simulation: bool,
) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM scanner_signal_results WHERE strategy_id=? AND ts LIKE '2026-10-25T02%'", (C,))
    paper.scan(client)
    assert not client.get(paper.PROPOSALS).json()["items"]
    strategy = {"asset": "ETH", "timeframe": "1h", "paper_test_simulation": simulation}
    signal = {
        "price": 300.0, "adx": 1.0, "entry_signal": False, "exit_signal": False,
        "bar_time": "2026-10-25T00:00:00+00:00", "price_source": "candle_close",
    }
    rows = [{"strategy_id": C, "strategy": strategy, "signal": signal}]
    monkeypatch.setattr(scanner, "_scan_asset_group", lambda *args, **kwargs: rows)
    with db.get_db_immediate() as conn:
        with monkeypatch.context() as patch:
            patch.setattr(db, "get_db_best_effort", lambda **kw: nullcontext(conn))
            _, saved = scanner._evaluate_signal_matrix(
                {C: strategy}, {}, {}, {}, relaxed_trade_filters=True, use_live_price_for_signal_price=False,
            )
        conn.execute("UPDATE scanner_signal_results SET ts=? WHERE id=?",
                     ("2026-10-25T02:15:00+00:00", saved[0]["evaluation_result_id"]))
    report = paper.scan(client)
    measured = client.get(f"{paper.OBS}/{report['id']}").json()
    assert measured["metrics"]["exposure"]["snapshots"][1]["markets"]["ETH"] == 0.5
    assert not measured["limitations"] and paper.only(client)["state"] == "open"


def test_inconsistent_units_reach_draft(client: TestClient, clock: list[int]) -> None:
    paper.scan(client)
    assert "shared exposure" in paper.only(client)["issue"]["title"]
    with db.get_db_immediate() as conn:
        conn.execute("""UPDATE trades SET size=.05,
            signal_data=json_set(signal_data,'$.kernel_size_fraction',.25,'$.sizing.units',.25,
              '$.sizing.portfolio_equity',100.,'$.sizing.size_fraction',.25,'$.sizing.leverage',1)
            WHERE strategy_id=?""", (C,))
    paper.scan(client)
    rows = client.get(paper.PROPOSALS).json()["items"]
    assert len(rows) == 3
    row = next(r for r in rows if "concentration in BTC" in r["issue"]["title"])
    assert "93.8%" in row["issue"]["evidence"]
    assert client.post(paper.url(row), json=paper.command(row)).json()["state"] == "drafted"


@pytest.mark.parametrize("departure", ["2026-10-31T20:00:00-04:00", "2026-11-01T02:00:00+04:00"])
def test_departure_missed(client: TestClient, clock: list[int], departure: str) -> None:
    paper.scan(client)
    row = paper.only(client)
    with db.get_db_immediate() as conn:
        conn.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at)
                     VALUES(?, 'paper', 'probation', ?)""", (A, departure))
    draft = client.post(paper.url(row), json=paper.command(row)).json()
    assert act(queries.detail(draft["mission_id"]), "start")["state"] == "active"


def test_outcome_correction(client: TestClient, clock: list[int]) -> None:
    clock[0] = -7
    started = act(paper.draft(client), "start")
    clock[0] = 1
    act(started, "close", reason="Check the paper week")
    assert paper.only(client)["follow_up"] == "persisted"
    with db.get_db_immediate() as conn:
        changed = conn.execute("UPDATE scanner_signal_results SET price=101 WHERE strategy_id=? AND ts LIKE ?",
                               (A, "2026-10-26T01%")).rowcount
        assert changed == 1
    for day in (17, 21):
        clock[0] = day
        report = paper.scan(client)
        first = client.get(f"{paper.OBS}/{report['previous_id']}").json()
        second = client.get(f"{paper.OBS}/{report['id']}").json()

        assert len(portfolio._pairs(first, second)) == 1
        row = paper.only(client)
        assert row["stale"] and not row["follow_up"] and row["state"] == "drafted" and row["version"] == 2


def test_source_policy(client: TestClient, favorable_lake: None, recorded: str) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE hypothesis_artifacts SET created_at=?, cached_at=?", ("2025-01-01T00:00:00Z",) * 2)
    start(source="local", strategy_id=recorded)
    assert worker.process_one()
    item, = _save(client)
    for value, status, count in [(["book"], 404, 0), ("book", 200, 1), (None, 200, 1), ({}, 200, 1)]:
        db.kv_set("forven:settings", {"research_settings": {"allowed_external_source_types": value}})
        assert client.get(ROOT + "/" + item["id"]).status_code == status
        assert len(client.get(ROOT).json()["items"]) == count


def test_simulated_second_dispatch(
    simulated: None, assigned: ResearchContract, reviewed: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = _prompt(assigned)
    calls = []

    class RecordingProvider:
        async def call(self, model_id: str, messages: list, system: str, tools: list, token: str) -> SimpleNamespace:
            calls.append((reviewed["id"] in system, len(_tool())))
            if len(calls) == 1:
                retrieval.flag(reviewed["id"], retrieval.Correction(reason="source"))
            return SimpleNamespace(text="done", tool_calls=[], stop=True, usage={})

        def append_assistant(self, messages: list, response: SimpleNamespace) -> None:
            messages.append({"role": "assistant", "content": response.text})

    monkeypatch.setattr("forven.agents.providers.get_provider", lambda provider: RecordingProvider())
    monkeypatch.setattr("forven.model_selection.assert_callable", lambda *a, **kw: None)
    monkeypatch.setattr("forven.auth.store.get_token", lambda provider: "")
    monkeypatch.setattr(runner, "provider_attempt", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(runner, "record_response", lambda *a, **kw: None)
    monkeypatch.setattr("forven.billing_guard.check_daily_cost_cap", lambda: (True, ""))
    asyncio.run(runner._call_with_tools_single(
        "fake", "fixture", [{"role": "user", "content": "test"}], system, [{"name": guidance.TOOL}],
    ))
    assert calls == [(True, 1), (True, 0)]


def test_unsettled_risk(client: TestClient, clock: list[int]) -> None:
    with db.get_db_immediate() as conn:
        changed = conn.execute("""UPDATE trades SET status='OPEN', closed_at=NULL,
            signal_data=json_set(signal_data,'$.pending_close_reconcile',1,
              '$.pending_close_reconcile_at','2026-10-31T18:00:00+00:00')
            WHERE strategy_id=? AND opened_at LIKE '2026-10-31T13%'""", (A,)).rowcount
        assert changed == 1
    report = paper.scan(client)
    item = client.get(f"{paper.OBS}/{report['id']}").json()
    assert [issue["route"] for issue in item["issues"]] == ["operator"]
    assert not item["assessed_keys"]


def test_future_artifacts(client: TestClient, favorable_lake: None, recorded: str) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE hypothesis_artifacts SET created_at=?, cached_at=?", ("2999-01-01T00:00:00Z",) * 2)
    start(source="local", strategy_id=recorded)
    assert worker.process_one()
    item, = _save(client)
    assert policy.now() < "2999"
    assert client.get(ROOT + "/" + item["id"]).status_code == 200
