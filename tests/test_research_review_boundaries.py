"""Regression cases from the independent review of the Phase 2 candidate."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from typing import Iterator

import pytest

from forven import agent_billing, db
from forven.api_domains.tasks import get_agent_tasks, get_task_container_audit, get_task_containers
from forven.research_missions import policy, review_protocol as protocol, review_state, review_worker, reviews, worker
from forven.research_missions.models import MissionError
from tests.mission_helpers import scalar, start
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root
from tests.test_research_mission_handoff import favorable_lake as favorable_lake
from tests.test_research_reviews import _command, _id, _queue
from tests.test_research_reviews import original as original
from tests.test_research_reviews import profile as profile


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("Unexpected transport"))


@pytest.fixture
def local(favorable_lake: None) -> dict:
    mission = start(source="local")
    assert worker.process_one()
    assert review_state.detail(_id(mission))["allowed_actions"] == ["request"]
    return mission


def test_stale_cancel_keeps_the_same_actions_on_reload(local: dict, lake_root: Path) -> None:
    _queue(local)
    (lake_root / "ohlcv/BTC-USDT/4h.parquet").unlink()
    eid = _id(local)
    view = review_state.detail(eid)
    assert view["state"] == "stale" and view["allowed_actions"] == ["cancel"]
    response = reviews.execute(eid, _command(view, action="cancel"))
    assert response == review_state.detail(eid)
    assert response["state"] == "stale" and not response["allowed_actions"]
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1


@pytest.mark.parametrize("phase", ["request", "dispatch", "publication"])
@pytest.mark.parametrize("name", ["ohlcv/BTC-USDT/4h.parquet", "funding/BTC-USDT/history.parquet"])
def test_source_replaced_during_writer_wait(
    local: dict, lake_root: Path, monkeypatch: pytest.MonkeyPatch, phase: str, name: str,
) -> None:
    eid = _id(local)
    source = lake_root / name
    view = review_state.detail(eid)
    sent = []
    simulate = protocol.simulate

    def observe(packet: dict, *, timeout: float) -> dict:
        sent.append(source.exists())
        return simulate(packet, timeout=timeout)

    writer = db.get_db_immediate

    @contextmanager
    def after_wait() -> Iterator[sqlite3.Connection]:
        if source.exists() and (
            phase == "request"
            or (phase == "dispatch" and scalar("SELECT COUNT(*) FROM research_reservations WHERE state='reserved'"))
            or (phase == "publication" and scalar("SELECT COUNT(*) FROM research_review_returns"))
        ):
            source.rename(source.with_suffix(".away"))
        with writer() as conn:
            yield conn

    monkeypatch.setattr(protocol, "simulate", observe)
    if phase == "request":
        monkeypatch.setattr(reviews, "get_db_immediate", after_wait)
        with pytest.raises(MissionError):
            reviews.execute(eid, _command(view))
        assert scalar("SELECT COUNT(*) FROM research_reviews") == 0
    else:
        _queue(local)
        monkeypatch.setattr(review_worker, "get_db_immediate", after_wait)
        assert worker.process_one()
    current = review_state.detail(eid)
    assert not source.exists() and current["state"] == "stale" and not current["eligible"]
    assert not current["allowed_actions"] and not worker.has_work()
    assert scalar("SELECT COUNT(*) FROM research_review_reports") == 0
    assert sent == ([True] if phase == "publication" else [])
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1 + len(sent)
    assert scalar("SELECT COUNT(*) FROM research_reservations WHERE state='held'") == 0


def test_recovery_cannot_backdate_publication(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    queued = _queue(original)
    deadline = datetime.fromisoformat(scalar(
        "SELECT deadline FROM research_missions WHERE id=?", queued["review"]["mission_id"],
    ))

    def exit_after_charge(*args: object) -> None:
        raise SystemExit(2)

    with monkeypatch.context() as m:
        m.setattr(review_worker, "_finish", exit_after_charge)
        with pytest.raises(SystemExit):
            worker.process_one()
    clock = deadline - timedelta(milliseconds=100)
    validate = protocol.validate

    def delayed(packet: dict, reply: dict) -> dict:
        nonlocal clock
        clock = deadline + timedelta(milliseconds=50)
        return validate(packet, reply)

    monkeypatch.setattr(policy, "now", lambda: clock.isoformat(timespec="microseconds"))
    monkeypatch.setattr(protocol, "validate", delayed)
    assert worker.process_one()
    final = review_state.detail(_id(original))
    assert clock > deadline and final["state"] == "blocked"
    assert final["review"]["completed_at"] is None and not final["eligible"]
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert scalar("SELECT COUNT(*) FROM research_review_reports") == 0
    assert not worker.has_work()


@pytest.mark.parametrize("parked", [True, False])
def test_review_task_views_agree_without_rewriting_an_unverified_task(
    original: dict, monkeypatch: pytest.MonkeyPatch, parked: bool,
) -> None:
    _queue(original)

    def unavailable(*args: object) -> None:
        raise RuntimeError("Settlement unavailable")

    if parked:
        monkeypatch.setattr(agent_billing, "settle_call", unavailable)
    else:
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE agent_tasks SET input_data='{}' WHERE type='review_experiment'")
    assert worker.process_one()
    task, = [row for row in get_task_containers(status="blocked")["tasks"] if row["type"] == "review_experiment"]
    audit = get_task_container_audit(task["display_id"])["task"]
    raw, = [row for row in get_agent_tasks() if row["type"] == "review_experiment"]
    for row in (task, audit, raw):
        assert row["status"] == "blocked" and row["mission_id"] == original["id"]
    assert scalar("SELECT status FROM agent_tasks WHERE type='review_experiment'") == (
        "mission_paused" if parked else "mission_pending"
    )
    assert not worker.has_work()
    if not parked:
        _queue(original)
        assert worker.process_one()
        assert not get_task_containers(status="mission_pending")["tasks"]
        assert scalar("SELECT COUNT(*) FROM research_review_reports") == 1
