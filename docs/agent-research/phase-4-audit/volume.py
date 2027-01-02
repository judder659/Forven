"""Report wall times and results on the host. No injected delays or transaction failures."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Event
import time

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.research_missions import paper_observation, portfolio
from forven.research_missions.models import MissionError
from tests import mission_paper_helpers as h
from tests.mission_helpers import scalar
from tests.test_research_delegated_paper import (
    _change,
    _cycle,
    at,
    book as book,
    profile as profile,
    isolated as isolated,
    enabled as enabled,
)
from tests.test_research_findings import client as client


def books(monkeypatch: pytest.MonkeyPatch, copies: int) -> list[str]:
    with db.get_db_immediate() as conn, monkeypatch.context() as env:
        for i in range(copies - 1):
            for j, key in enumerate("ABC"):
                env.setattr(h, key, "S" + str(82_000 + 3 * i + j))
            h.seed_book(conn, at(21), windows=6)
    calls = []
    actual = paper_observation.observe

    def record(conn: sqlite3.Connection, end: str) -> dict:
        calls.append(end)
        return actual(conn, end)

    monkeypatch.setattr(paper_observation, "observe", record)
    return calls


@pytest.mark.parametrize("copies,mode", [(5, "autonomous"), (10, "assisted")])
def test_selection_and_stop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, copies: int, mode: str
) -> None:
    calls = books(monkeypatch, copies)
    _change(mode)
    assert scalar("SELECT COUNT(*) FROM research_proposals") == 0
    observe = paper_observation.observe
    selection = Event()

    def alert(conn: sqlite3.Connection, end: str) -> dict:
        if len(calls) == 2:
            selection.set()
        return observe(conn, end)

    monkeypatch.setattr(paper_observation, "observe", alert)
    with ThreadPoolExecutor(max_workers=1) as pool:
        start = time.monotonic()
        job = pool.submit(
            client.post, "/api/research/policy/check", json={"expected_version": 1}
        )
        assert selection.wait(20)
        stop = time.monotonic()
        result = client.post(
            "/api/research/policy", json={"expected_version": 1, "mode": "stopped"}
        )
        print("stop", result.status_code, time.monotonic() - stop, flush=True)
        response = job.result(timeout=45)
        print(
            "members",
            copies * 3,
            "check",
            response.status_code,
            response.json().get("detail"),
        )
        print(
            "proposals",
            scalar("SELECT COUNT(*) FROM research_proposals"),
            "decisions",
            scalar("SELECT COUNT(*) FROM research_decisions"),
        )
    current = client.get("/api/research/policy/status").json()
    print(
        "seconds",
        time.monotonic() - start,
        Counter(calls),
        current["effective_mode"],
        current["active_experiments"],
    )
    assert current["version"] in (1, 2)


@pytest.mark.parametrize("copies", [5, 10])
def test_passes(copies: int, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = books(monkeypatch, copies)
    _change("assisted")
    for label, action in (
        ("baseline", lambda: portfolio.scan(portfolio.Scan(include_previous=True))),
        ("cycle", _cycle),
    ):
        calls.clear()
        start = time.monotonic()
        try:
            action()
        except MissionError as exc:
            print("error", label, exc.status, str(exc))
        print(copies * 3, label, Counter(calls), time.monotonic() - start, flush=True)
