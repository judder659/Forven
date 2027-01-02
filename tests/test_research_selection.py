"""Exercise the selection read/write boundary on real isolated paper books."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import sqlite3
from threading import Event

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.research_missions import (
    paper_observation, policy, portfolio, research_pilot as pilot, research_policy as grants,
    research_runner, worker,
)
from forven.research_missions.models import MissionError
from tests import mission_paper_helpers as h
from tests.mission_helpers import scalar
from tests.test_research_delegated_paper import (
    _change, _cycle, _request, at, book as book, enabled as enabled, isolated as isolated, profile as profile,
)
from tests.test_research_findings import client as client


def _populate(monkeypatch: pytest.MonkeyPatch, members: int) -> None:
    with db.get_db_immediate() as conn, monkeypatch.context() as env:
        for i in range(3, members, 3):
            for j, key in enumerate("ABC"):
                env.setattr(h, key, "S" + str(82000 + i + j))
            h.seed_book(conn, at(21), windows=6)
            for j in range(max(0, members - i), 3):
                sid = "S" + str(82000 + i + j)
                for table in ("scanner_signal_results", "trades", "strategy_events", "strategies"):
                    column = "id" if table == "strategies" else "strategy_id"
                    conn.execute(f"DELETE FROM {table} WHERE {column}=?", (sid,))


@pytest.mark.parametrize("members", [15, 30, 64])
def test_stop_during_selection_after_scan(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, members: int,
) -> None:
    _populate(monkeypatch, members)
    _change()
    entered, resume = Event(), Event()
    real = pilot._sources

    def pause(*args: object, **kwargs: object) -> list:
        candidates = real(*args, **kwargs)
        assert candidates
        entered.set()
        assert resume.wait(10)
        return candidates

    monkeypatch.setattr(pilot, "_sources", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(client.post, "/api/research/policy/check", json={"expected_version": 1})
        try:
            assert entered.wait(30), job.result().text
            result = client.post("/api/research/policy", json={"expected_version": 1, "mode": "stopped"})
            assert result.status_code == 200 and result.json()["effective_mode"] == "stopped"
        finally:
            resume.set()
        response = job.result(timeout=30)
    assert response.status_code == 409 and "scan was saved" in response.text
    assert scalar("SELECT COUNT(*) FROM research_proposals") > 0
    for table in ("research_missions", "research_decisions", "research_grant_usage"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 0
    assert pilot.status()["effective_mode"] == "stopped"


@pytest.mark.parametrize("mode", ["assisted", "autonomous"])
def test_selection_measures_each_window_once(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    _populate(monkeypatch, 6)
    calls = Counter()
    actual = paper_observation.observe

    def record(conn: sqlite3.Connection, end: str) -> dict:
        calls[end] += 1
        return actual(conn, end)

    monkeypatch.setattr(paper_observation, "observe", record)
    _change(mode)
    key = _cycle()
    assert key and len(calls) == 2 and set(calls.values()) == {1}
    if mode == "assisted":
        calls.clear()
        pilot.decide(key, _request(key))
        assert len(calls) == 2 and set(calls.values()) == {1}
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 1


@pytest.mark.parametrize("status", [408, 503])
def test_error_after_scan_reuses_same_records(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _change()
    with monkeypatch.context() as patch:
        def timeout(*args: object, **kwargs: object) -> None:
            if status == 503:
                raise sqlite3.OperationalError("Storage unavailable")
            raise MissionError("Selection timeout", 408)

        patch.setattr(pilot, "_sources", timeout)
        with pytest.raises(MissionError, match="scan was saved") as error:
            _cycle()
        assert error.value.status == status
        assert error.value.current == {"paper_scan_saved": True, "selection_completed": False}
    assert scalar("SELECT COUNT(*) FROM research_proposals") == 1
    assert _cycle()
    assert scalar("SELECT COUNT(*) FROM research_proposals WHERE state='open'") == 1
    assert scalar("SELECT COUNT(*) FROM research_portfolio_observations") == 2


def test_fresh_fifth_proposal_survives_stale_rows() -> None:
    _change()
    with db.get_db_immediate() as conn:
        def returns(sid: str) -> list[float]:
            return [r[0] for r in conn.execute(
                "SELECT net_pnl_pct FROM trades WHERE strategy_id=? ORDER BY opened_at", (sid,))]
        original = returns(h.C)
        h.change_fills(conn, h.C, direction="long", size=0.05, returns=returns(h.A))
    portfolio.scan(portfolio.Scan(include_previous=True))
    assert len(portfolio.list_proposals()["items"]) == 5
    with db.get_db_immediate() as conn:
        h.change_fills(conn, h.C, direction="short", size=0.25, returns=original)
    assert _cycle() and not _cycle()
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 1
    assert scalar("SELECT source_version FROM research_decisions") == 2


def test_superseded_before_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_RUNNER", "1")
    pilot.change(grants.Change(expected_version=0, mode="autonomous", grant={
        "scopes": ["synthetic", "paper_gap"], "expires_at": at(14), "concurrency": 2,
        "max_experiments": 2, "daily_tokens": 16, "weekly_tokens": 16,
    }))
    original = pilot.cycle

    def replaced(request: pilot.Cycle, *, runner_token: str) -> dict:
        newer = (datetime.fromisoformat(at(0)) + timedelta(minutes=6)).isoformat(timespec="microseconds")
        monkeypatch.setattr(policy, "now", lambda: newer)
        monkeypatch.setattr(pilot, "cycle", original)
        assert research_runner.tick() == "completed"
        return original(request, runner_token=runner_token)

    monkeypatch.setattr(pilot, "cycle", replaced)
    assert research_runner.tick() == "failed"
    report = pilot.overview()
    assert report["last_check"]["result"] == "completed"
    assert report["policy"]["active_experiments"] == 1
    assert [item["scope"] for item in report["items"]] == ["paper_gap"]
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 1
    assert research_runner.tick() == "waiting"


def test_superseded_before_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_RUNNER", "1")
    pilot.change(grants.Change(expected_version=0, mode="autonomous", grant={
        "scopes": ["synthetic"], "expires_at": at(14), "concurrency": 1,
        "max_experiments": 1, "daily_tokens": 16, "weekly_tokens": 16,
    }))
    original = worker.process_one

    def replace(**kwargs: object) -> bool:
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE research_runner_slots SET token='successor'")
        return original(**kwargs)

    monkeypatch.setattr(worker, "process_one", replace)
    assert research_runner.tick() == "failed"
    assert scalar("SELECT status FROM research_attempts") == "queued"
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 0


@pytest.mark.parametrize("change", ["stop", "correct"])
def test_approval_loses_authority_while_verifying(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _change("assisted")
    key = _cycle()
    request = _request(key)
    actual = paper_observation.observe
    entered, resume = Event(), Event()

    def pause(conn: sqlite3.Connection, end: str) -> dict:
        result = actual(conn, end)
        entered.set()
        assert resume.wait(10)
        return result

    monkeypatch.setattr(paper_observation, "observe", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        approval = pool.submit(pilot.decide, key, request)
        try:
            assert entered.wait(10)
            if change == "stop":
                assert _change("stopped", version=1)["effective_mode"] == "stopped"
            else:
                with db.get_db_immediate(timeout_seconds=1) as conn:
                    conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=?", (h.A,))
        finally:
            resume.set()
        with pytest.raises(MissionError):
            approval.result(timeout=10)
    assert not pilot.detail(key)["declinable"]
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 0
    assert scalar("SELECT COUNT(*) FROM research_acceptance_receipts") == 0


def test_superseded_before_scan_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_RUNNER", "1")
    _change()
    actual = portfolio._proposal_records

    def replace(*args: object) -> list[dict]:
        result = actual(*args)
        with db.get_db_immediate(timeout_seconds=1) as conn:
            conn.execute("UPDATE research_runner_slots SET token='successor'")
        return result

    monkeypatch.setattr(portfolio, "_proposal_records", replace)
    assert research_runner.tick() == "failed"
    assert scalar("SELECT COUNT(*) FROM research_portfolio_observations") == 0
    assert scalar("SELECT COUNT(*) FROM research_proposals") == 0
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 0
