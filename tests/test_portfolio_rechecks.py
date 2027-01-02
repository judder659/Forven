"""Adversarial timing around paper scans, authorization and later measured outcomes."""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.research_missions import paper_observation, queries
from forven.research_missions.models import MissionError
from forven.research_missions.paper_records import membership_changed
from tests.mission_helpers import act, scalar
from tests.mission_paper_helpers import A, B, change_fills
from tests.test_research_portfolio_proposals import (
    OBS, at, book as book, client as client, command, draft, isolated as isolated, only,
    profile as profile, scan, url,
)


def _depart(day: int) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE strategies SET stage='probation', status='probation' WHERE id=?", (A,))
        conn.execute("INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at) "
                     "VALUES(?,'paper','probation',?)", (A, at(day)))


def test_new_membership_invalidates_conversion_without_rewriting_history(client: TestClient) -> None:
    saved = scan(client)
    row = only(client)
    _depart(0)
    assert client.get(f"{OBS}/{saved['id']}").status_code == 200
    assert only(client)["stale"] and not only(client)["issue"]
    assert client.post(url(row), json=command(row)).status_code == 409
    assert not scalar("SELECT count(*) FROM research_missions")


def test_recheck_after_conversion_blocks_start_but_cancel_remains(client: TestClient) -> None:
    item = draft(client)
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO strategy_events(strategy_id,from_state,to_state,details_json,created_at) "
                     "SELECT strategy_id,'paper','paper',json_set(details_json,"
                     "'$.execution_validation.result_id','rechecked'),? "
                     "FROM strategy_events WHERE strategy_id=?", (at(0), A))
    with pytest.raises(MissionError):
        act(item, "start")
    assert queries.detail(item["id"])["state"] == "draft"
    assert act(item, "cancel", reason="Outdated membership")["state"] == "cancelled"


def test_transition_guard_preserves_microseconds_and_ignores_notes(book: list[int]) -> None:
    with db.get_db_immediate() as conn:
        for target, timestamp in (("probation", at(-1)), ("paper", at(0)),
                                  ("probation", "2026-11-01 00:00:00.000001")):
            conn.execute("INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at,details_json) "
                         "VALUES(?,'paper',?,?,?)", (A, target, timestamp, '{"note":"audit"}'))
        assert not membership_changed(conn, at(0), at(0))
        assert membership_changed(conn, at(0), "2026-11-01T00:00:00.000001+00:00")


def test_membership_change_after_start_is_unresolved(client: TestClient, book: list[int]) -> None:
    started = act(draft(client), "start")
    _depart(3)
    book[0] = 8
    assert act(started, "close", reason="Cohort changed")["state"] == "completed"
    assert only(client)["follow_up"] == "unresolved"


def test_nonrepetition_requires_full_fresh_evidence(client: TestClient, book: list[int]) -> None:
    started = act(draft(client), "start")
    with db.get_db_immediate() as conn:
        # Same verified two-sided rule, same markets and dates. The entries are now opposite.
        change_fills(conn, B, at(1), direction="short")
    book[0] = 8
    act(started, "close", reason="Measure the declared week")
    assert only(client)["follow_up"] == "not_repeated"
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=? AND opened_at>=?", (B, at(1)))
    assert only(client)["stale"] and only(client)["follow_up"] is None


def test_valid_price_correction_invalidates_prior_version(client: TestClient) -> None:
    original = scan(client)
    row = only(client)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE scanner_signal_results SET price=101 WHERE strategy_id=? "
                     "AND ts LIKE '2026-10-31T01%'", (B,))
    assert client.get(f"{OBS}/{original['id']}").status_code == 409
    assert only(client)["stale"]
    assert scan(client)["id"] != original["id"]
    revised = only(client)
    assert revised["id"] == row["id"] and revised["version"] == row["version"] + 1
    assert revised["evidence_digest"] != row["evidence_digest"]
    assert client.post(url(row), json=command(row)).status_code == 409
    assert client.post(url(revised), json=command(revised)).status_code == 200


def test_concurrent_receipt_correction_cannot_publish_partial_scan(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = paper_observation.observe
    corrected = False

    def correct_after_read(conn: sqlite3.Connection, as_of: str) -> dict:
        nonlocal corrected
        snapshot = original(conn, as_of)
        if not corrected:
            with db.get_db_immediate() as writer:
                writer.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=?", (A,))
            corrected = True
        return snapshot

    with monkeypatch.context() as correction:
        correction.setattr(paper_observation, "observe", correct_after_read)
        response = client.post(OBS, json={"include_previous": True})
    assert corrected and response.status_code == 409
    assert not scalar("SELECT count(*) FROM research_portfolio_observations")
    assert not scalar("SELECT count(*) FROM research_proposals")
    assert scan(client)["id"]
    assert not scalar("SELECT count(*) FROM research_proposals")
