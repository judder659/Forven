"""Paired operating check on identical paper books with the coordinator on and off."""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from forven import db, strategy_creation
from forven.research_missions import research_pilot as pilot
from scripts import queue_confirmation as study
from tests.mission_helpers import scalar
from tests.mission_paper_helpers import B, change_fills
from tests.test_queue_confirmation import _apply, observed, setup_worker
from tests.test_research_delegated_paper import (
    _change, _custom, _cycle, at, book as book, enabled as enabled, isolated as isolated, profile as profile,
)


@pytest.mark.parametrize(("case", "expected"), [
    ("confirmed", "persisted"), ("reversal", "not_repeated"), ("outage", "unresolved"), ("no_analyst", None),
    ("two_analysts", "persisted"), ("replaced", "stopped"),
])
def test_matched_creation_and_paper_observation(
    book: list[int], forven_db: Path, case: str, expected: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_worker(monkeypatch)
    _apply(2)
    with db.get_db_immediate() as conn:
        if case == "reversal":
            change_fills(conn, B, at(1), direction="short")
        elif case == "outage":
            conn.execute("DELETE FROM trades WHERE opened_at>=?", (at(1),))
        elif case == "no_analyst":
            conn.execute("UPDATE agents SET enabled=0 WHERE id='quant-researcher'")
    if case in ("two_analysts", "replaced"):
        identity = _custom()
        pilot.bind("paper-analyst", pilot.Binding(identity=identity, expected_version=0, enabled=True, preference=1))
    # This fixture is deliberately independent of the settings confirmation seed.
    tape = study.generate("03" * 32)["queues"][2]
    runs = []
    image = forven_db.with_name("before-coordination.db")
    with closing(sqlite3.connect(forven_db)) as source, closing(sqlite3.connect(image)) as before:
        source.backup(before)
    for coordinated in (False, True):
        book[0] = 0
        with closing(sqlite3.connect(image)) as before, closing(sqlite3.connect(forven_db)) as current:
            before.backup(current)
        key = None
        if coordinated:
            _change()
            key = _cycle()
            assert _cycle() is None
        # The coordinator has an observation-only grant, never the developer's slots.
        runs.append(asyncio.run(observed(monkeypatch, tape, 2)))
        assert strategy_creation.creation_task_counts() == {"created_today": study.DAILY, "in_flight": 0}
        if case == "replaced":
            assert _custom() != identity
        book[0] = 8
        if coordinated:
            assert _cycle() is None
        assert scalar("SELECT count(*) FROM agent_tasks") == study.DAILY
        assert scalar("SELECT count(*) FROM agent_model_calls") == 0
        assert scalar("SELECT count(*) FROM strategies") == 3
        assert scalar("SELECT count(*) FROM gauntlet_workflows") == 0
        assert scalar("SELECT count(*) FROM research_decisions") == int(coordinated and expected is not None)
        if coordinated and expected:
            assert key
            detail = pilot.detail(key)
            if case in ("two_analysts", "replaced"):
                assert detail["plan"]["worker"]["identity"] == identity
            if case == "replaced":
                assert detail["state"] == "stopped"
                assert scalar("SELECT count(*) FROM research_proposal_outcomes") == 0
            else:
                assert detail["outcome"] == expected, detail["reason"]
            assert scalar("SELECT count(*) FROM research_grant_usage") == 1
            assert bool(detail.get("alternatives")) == (expected == "persisted")
        else:
            assert key is None
            assert scalar("SELECT count(*) FROM research_grant_usage") == 0
    assert runs[0] == runs[1]
