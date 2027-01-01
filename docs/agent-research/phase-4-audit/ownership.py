"""Isolated audit snapshot. These tests check observations before remediation."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from forven import brain, strategy_creation
from tests.test_research_creation_owner import (
    _current,
    _restore,
    _transfer,
    auto as auto,
    ready as ready,
    rehearsal as rehearsal,
)


def test_legacy_plan_survives_full_ownership_round_trip(
    ready: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned, release = Event(), Event()

    def pause(**kwargs: object) -> dict:
        planned.set()
        assert release.wait(timeout=20)
        return {}

    monkeypatch.setattr(
        "forven.gauntlet.portfolio_fit.live_portfolio_coverage_brief", pause
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(brain.assign_research_cycle)
        try:
            assert planned.wait(timeout=20)
            assert _transfer()["owner"] == "missions"
            assert _restore()["owner"] == "legacy"
            assert _current()["version"] == 2
            assert strategy_creation.creation_task_counts()["in_flight"] == 0
        finally:
            release.set()
        assert task.result(timeout=20)["status"] == "queued"
    assert strategy_creation.creation_task_counts()["in_flight"] == 1
