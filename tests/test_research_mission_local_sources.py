"""The last validated local candles and funding must still exist when a decision commits."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

import pytest

from forven.research_missions import (
    candidate, commands, execution, experiments, queries, receipts, repository as repo, review_state, worker,
)
from forven.research_missions.models import MissionError
from tests.mission_helpers import decision, scalar, start
from tests.test_research_mission_handoff import (
    _await, _recorded_comparison, consumer_index as consumer_index, favorable_lake as favorable_lake,
    lake_root as lake_root, registration as registration,
)
from tests.test_research_reviews import _queue


def _offline(monkeypatch: pytest.MonkeyPatch, phase2: bool) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1" if phase2 else "0")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *_: pytest.fail("Unexpected transport"))
    if not phase2:
        monkeypatch.setattr(experiments, "execute", _recorded_comparison)


def _forbid_data_reads(patch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        pytest.fail("A decision writer tried to read the local dataset")

    patch.setattr(experiments, "load_inputs", fail)
    patch.setattr("pyarrow.parquet.read_table", fail)
    patch.setattr("pyarrow.parquet.read_metadata", fail)


def _no_admission() -> None:
    for table in ("gauntlet_workflows", "gauntlet_steps", "gauntlet_events", "research_handoffs"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 0
    assert scalar("SELECT COUNT(*) FROM research_commands WHERE operation='handoff'") == 0
    assert scalar("SELECT COUNT(*) FROM research_events WHERE action='handoff'") == 0
    assert scalar("SELECT COUNT(*) FROM research_evidence WHERE kind IN ('strategy','workflow','gate_report')") == 0
    assert scalar("SELECT stage FROM strategies") == "quick_screen"


@pytest.mark.parametrize("phase2", [True, False])
def test_source_change_at_publication_retains_only_verified_previews(
    registration: str, lake_root: Path, monkeypatch: pytest.MonkeyPatch, phase2: bool,
) -> None:
    _offline(monkeypatch, phase2)
    active = start(source="local", strategy_id=registration)
    publish, change = execution._publish, repo.change
    funding = lake_root / "funding/BTC-USDT/history.parquet"
    candles = lake_root / "ohlcv/BTC-USDT/4h.parquet"

    def before_publish(*args: Any, **kwargs: Any) -> None:
        if phase2:
            funding.rename(funding.with_suffix(".away"))
        with monkeypatch.context() as patch:
            _forbid_data_reads(patch)
            publish(*args, **kwargs)

    def at_completion(conn: sqlite3.Connection, row: sqlite3.Row, state: str, action: str, *args: Any, **kwargs: Any) -> None:
        change(conn, row, state, action, *args, **kwargs)
        if not phase2 and action == "complete":
            assert state == "awaiting_decision" and conn.in_transaction
            candles.rename(candles.with_suffix(".away"))

    monkeypatch.setattr(execution, "_publish", before_publish)
    monkeypatch.setattr(repo, "change", at_completion)
    assert worker.process_one()
    result = queries.detail(active["id"])
    assert result["state"] == "blocked" and "handoff" not in result["allowed_actions"]
    assert result["attempts"][0]["failure_class"] == "stale"
    experiment, = result["experiments"]
    assert experiment["conclusion"] == "untested" and not experiment["report"]
    assert scalar("SELECT COUNT(*) FROM research_evidence WHERE kind='preview'") == 4
    assert scalar("SELECT COUNT(*) FROM research_events WHERE action IN ('complete','evidence_verified')") == 0
    assert scalar("SELECT COUNT(*) FROM research_assessments") == 0
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1 and not worker.has_work()
    _no_admission()


@pytest.mark.parametrize("phase2", [True, False])
def test_source_change_after_handoff_revalidation_rolls_back_the_entire_queue_writer(
    registration: str, lake_root: Path, monkeypatch: pytest.MonkeyPatch, phase2: bool,
) -> None:
    _offline(monkeypatch, phase2)
    pending = _await(start(source="local", strategy_id=registration))
    experiment, = pending["experiments"]
    if phase2:
        _queue(pending)
        assert worker.process_one() and review_state.detail(experiment["id"])["state"] == "reviewed"
    original = queries.detail(pending["id"])
    command = decision(original, "handoff", reason="Check for current local inputs.")
    path = lake_root / ("funding/BTC-USDT/history.parquet" if phase2 else "ohlcv/BTC-USDT/4h.parquet")
    moved = path.with_suffix(".away")
    revalidate, submit, record = experiments.revalidate, candidate.submit, receipts.record
    events = []

    def checked(plan: dict, *, expected_digest: str) -> None:
        revalidate(plan, expected_digest=expected_digest)
        events.append("verified")

    def before_submit(*args: Any, **kwargs: Any) -> dict:
        assert events == ["verified"]
        if phase2:
            path.rename(moved)
            assert review_state.detail(experiment["id"])["state"] == "stale"
        with monkeypatch.context() as patch:
            _forbid_data_reads(patch)
            return submit(*args, **kwargs)

    def at_receipt(conn: sqlite3.Connection, *args: Any, **kwargs: Any) -> dict:
        response = record(conn, *args, **kwargs)
        assert conn.in_transaction and response["handoff"]["status"] == "accepted"
        assert conn.execute("SELECT COUNT(*) FROM gauntlet_steps WHERE attempt_count=0").fetchone()[0]
        events.append("uncommitted")
        if not phase2:
            path.rename(moved)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(experiments, "revalidate", checked)
        patch.setattr(candidate, "submit", before_submit)
        patch.setattr(receipts, "record", at_receipt)
        with pytest.raises(MissionError, match="candles or funding changed"):
            commands.execute(pending["id"], command)
    assert events == ["verified", "uncommitted"]
    assert queries.detail(pending["id"]) == original
    _no_admission()
    # A rejected transaction consumes neither authorization nor another experiment.
    moved.rename(path)
    accepted = commands.execute(pending["id"], command)
    assert accepted["handoff"]["status"] == "accepted"
    path.rename(moved)
    assert commands.execute(pending["id"], command) == accepted
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 1
    assert scalar("SELECT COUNT(*) FROM gauntlet_steps WHERE attempt_count>0") == 0
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == (2 if phase2 else 1)
