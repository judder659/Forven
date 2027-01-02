"""Real operator API, disposable SQLite paper history and a controlled UTC clock."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import sqlite3

from fastapi.testclient import TestClient
import pytest

from forven import db, migrations
from forven.research_missions import paper_observation, policy, queries
from forven.research_missions.models import MissionError
from forven.work_budget import WorkDeadlineExceeded
from tests.mission_helpers import act, scalar
from tests.mission_paper_helpers import A, seed_book
from tests.test_research_findings import client as client, isolated as isolated, profile as profile

OBS = "/api/research/observations"
PROPOSALS = "/api/research/proposals"
DAY = datetime.fromisoformat("2026-11-01T00:00:00+00:00")


def at(day: int) -> str:
    return (DAY + timedelta(days=day)).isoformat(timespec="microseconds")


@pytest.fixture(autouse=True)
def book(profile: None, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")
    monkeypatch.setenv("FORVEN_RESEARCH_PORTFOLIO", "1")
    monkeypatch.setenv("FORVEN_RESEARCH_PROPOSALS", "1")
    clock = [0]
    monkeypatch.setattr(policy, "now", lambda: at(clock[0]))
    with db.get_db_immediate() as conn:
        seed_book(conn, at(21), windows=6)
    return clock


def snapshot() -> dict:
    with db.get_db() as conn:
        return {name: [tuple(r) for r in conn.execute(f'SELECT * FROM "{name}"')]
                for name, in conn.execute("""SELECT name FROM sqlite_master WHERE type='table'
                    AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'research_proposal%'
                    AND name NOT IN ('research_portfolio_observations','research_missions','research_events',
                                     'research_commands')""")}


def scan(client: TestClient, both: bool = True) -> dict:
    res = client.post(OBS, json={"include_previous": both})
    assert res.status_code == 200, res.text
    return res.json()


def only(client: TestClient) -> dict:
    response = client.get(PROPOSALS)
    assert response.headers["cache-control"] == "no-store, private"
    item, = response.json()["items"]
    return item


def command(row: dict, **updates: object) -> dict:
    return {"action": "draft", "expected_version": row["version"], "evidence_digest": row["evidence_digest"], **updates}


def url(row: dict) -> str:
    return f"{PROPOSALS}/{row['id']}/commands"


def draft(client: TestClient) -> dict:
    scan(client)
    item = only(client)
    result = client.post(url(item), json=command(item)).json()
    return queries.detail(result["mission_id"])


def test_two_distinct_windows_one_proposal_no_source_writes(client: TestClient, book: list[int]) -> None:
    before = snapshot()
    book[0] = -7
    first = scan(client, False)
    assert first == scan(client, False)
    assert not client.get(PROPOSALS).json()["items"]
    book[0] = 0
    second = scan(client, False)
    assert second["previous_id"] == first["id"]
    assert second == scan(client)
    assert scalar("SELECT COUNT(*) FROM research_portfolio_observations") == 2
    item = only(client)
    assert item["version"] == 1 and item["state"] == "open"
    issue = item["issue"]
    assert issue["key"] == "overlap:S81001:S81002" and issue["cost_microusd"] == 0
    assert issue["previous_evidence"] and issue["falsifier"] and issue["alternative"] and issue["stop"]
    assert issue["finding_ids"] == [] and "No qualified" in issue["contrary"]
    for ref in (first, second):
        obs = client.get(f"{OBS}/{ref['id']}").json()
        assert obs["environment"] == "paper" and obs["metrics"]["trades"] == 42
    assert scalar("SELECT COUNT(*) FROM research_missions") == 0
    assert before == snapshot()


def test_dismiss_until_two_new_windows(client: TestClient, book: list[int]) -> None:
    scan(client)
    row = only(client)
    body = command(row, action="dismiss", reason="outside_scope")
    for _ in range(2):
        assert client.post(url(row), json=body).json() == {"state": "dismissed", "mission_id": None}
    assert client.post(url(row), json=command(row)).status_code == 409
    for day in [0, 1, 14]:
        book[0] = day
        scan(client)
        assert only(client)["version"] == 2 and only(client)["recheck_at"] == at(15)
    book[0] = 15
    scan(client)
    fresh = only(client)
    assert fresh["id"] == row["id"] and fresh["version"] == 3
    assert fresh["state"] == "open" and fresh["evidence_digest"] != row["evidence_digest"]
    assert fresh["prior_decision"] == {"reason": "outside_scope", "recheck_at": at(15)}
    assert client.post(url(row), json=body).status_code == 409


def test_duplicate_conversion_separate_start_and_frozen_week(client: TestClient, book: list[int]) -> None:
    before = snapshot()
    scan(client)
    row = only(client)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: client.post(url(row), json=command(row)).json(), range(2)))
    assert results[0] == results[1] and results[0]["state"] == "drafted"
    mid = results[0]["mission_id"]
    assert scalar("SELECT COUNT(*) FROM research_missions") == 1
    item = queries.detail(mid)
    assert item["subject"] == "portfolio" and item["proposal_id"] == row["id"]
    assert item["state"] == "draft" and item["limits"]["max_tokens"] == 0
    assert not item["attempts"] and not item["reservations"] and not item["experiments"]
    for action in ("edit", "resume", "handoff"):
        with pytest.raises(MissionError):
            act(item, action, **({"objective": "Change question"} if action == "edit" else {"reason": "No"}))
    started = act(item, "start")
    assert started["state"] == "active" and started["allowed_actions"] == ["cancel"]
    book[0] = 7
    assert only(client)["follow_up"] == "unresolved"
    with pytest.raises(MissionError):
        act(started, "close", reason="Too soon")
    book[0] = 10
    assert "close" in queries.detail(mid)["allowed_actions"]
    done = act(started, "close", reason="Check the predeclared week")
    assert done["state"] == "completed" and only(client)["follow_up"] == "persisted"
    assert scalar("""SELECT window_end FROM research_portfolio_observations
        JOIN research_proposal_outcomes ON observation_id=id""") == at(8)
    report = only(client)["follow_up_id"]
    scan(client)
    assert client.get(f"{OBS}/{report}").json()["end"] == at(8)
    assert only(client)["follow_up_id"] == report
    assert snapshot() == before
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=? AND opened_at>?", (A, at(1)))
    assert only(client)["stale"] and only(client)["follow_up"] is None and only(client)["follow_up_id"] is None


def test_unmeasured_future_is_unresolved(client: TestClient, book: list[int]) -> None:
    started = act(draft(client), "start")
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM trades WHERE opened_at>?", (at(1),))
    book[0] = 8
    act(started, "close", reason="Missing history")
    assert only(client)["follow_up"] == "unresolved"


def test_expiration_and_cancel_keep_old_link(client: TestClient, book: list[int]) -> None:
    item = draft(client)
    book[0] = 1
    with pytest.raises(MissionError):
        act(item, "start")
    act(item, "cancel", reason="Expired evidence")
    book[0] = 16
    scan(client)
    assert only(client)["state"] == "open"
    prior = client.get(PROPOSALS, params={"proposal_id": item["proposal_id"], "version": item["proposal_version"]})
    assert prior.json()["items"][0]["mission_id"] == item["id"]
    assert queries.detail(item["id"])["state"] == "cancelled"


def test_recheck_after_correction_before_draft_and_start(client: TestClient) -> None:
    scan(client)
    item = only(client)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=?", (A,))
    assert client.get(f"{OBS}/{item['issue']['current_id']}").status_code == 409
    assert client.post(url(item), json=command(item)).status_code == 409
    assert only(client)["stale"] and only(client)["issue"] is None
    assert scalar("SELECT COUNT(*) FROM research_missions") == 0


def test_changed_data_blocks_start_but_allows_cancel(client: TestClient) -> None:
    item = draft(client)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=?", (A,))
    with pytest.raises(MissionError):
        act(item, "start")
    assert act(item, "cancel", reason="Recheck evidence")["state"] == "cancelled"


def test_rollbacks_permissions_and_no_partial_results(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as off:
        off.setenv("FORVEN_RESEARCH_PORTFOLIO", "0")
        assert not client.get(PROPOSALS).json()["enabled"]
        assert client.post(OBS, json={}).status_code == 503
    with monkeypatch.context() as off:
        off.setenv("FORVEN_RESEARCH_PROPOSALS", "0")
        scan(client)
        assert not client.get(PROPOSALS).json()["items"]
    scan(client)
    item = only(client)
    for updates in ({"force": True}, {"reason": "outside_scope"}, {"action": "dismiss"}, {"action": "start"}):
        assert client.post(url(item), json=command(item, **updates)).status_code == 422
    for setting, value in (("FORVEN_RESEARCH_PHASE3", "0"), ("FORVEN_ALLOW_MAINNET", "1"),
                           ("FORVEN_RESEARCH_PROPOSALS", "0"), ("FORVEN_API_CONTROL_PLANE_ONLY", "0")):
        with monkeypatch.context() as off:
            off.setenv(setting, value)
            assert not client.get(PROPOSALS).json()["items"]
            assert client.post(url(item), json=command(item)).status_code == 503
    for error, status in [(WorkDeadlineExceeded(), 408), (ImportError(), 503)]:
        with monkeypatch.context() as broken:
            def fail(*args: object) -> None:
                raise error
            broken.setattr(paper_observation, "observe", fail)
            assert client.post(OBS, json={}).status_code == status
            assert client.post(url(item), json=command(item)).status_code == status
            assert client.get("/api/research/findings").json()["enabled"]
    assert scalar("SELECT COUNT(*) FROM research_proposals") == 1
    assert scalar("SELECT COUNT(*) FROM research_missions") == 0
    client.headers.pop("x-operator-key")
    for r in (client.get(PROPOSALS), client.post(OBS, json={}), client.post(url(item), json=command(item)),
              client.get(f"{OBS}/{item['issue']['current_id']}")):
        assert r.status_code == 401


def test_idempotent_migration_and_append_only(client: TestClient) -> None:
    draft(client)
    with db.get_db_immediate() as conn:
        migrations._install_research_history(conn)
        migrations._install_research_history(conn)
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        for table in ("research_portfolio_observations", "research_proposals"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(f"DELETE FROM {table}")


def test_reverted_receipts_select_saved_digest_instead_of_last_insert(client: TestClient, book: list[int]) -> None:
    original = scan(client)
    for price in (101, 100):
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE scanner_signal_results SET price=? WHERE strategy_id=? "
                         "AND ts LIKE '2026-10-31T01%'", (price, A))
        saved = scan(client)
        assert (saved == original) == (price == 100)
        assert client.get(PROPOSALS).json()["observation"]["id"] == saved["id"]
        assert not only(client)["stale"]
    book[0] = 7
    assert scan(client, False)["previous_id"] == original["id"]


def test_repeated_missing_terms_have_distinct_revisions(client: TestClient) -> None:
    for day in (-6, -5):
        with db.get_db_immediate() as conn:
            conn.execute("""UPDATE trades SET signal_data=json_remove(signal_data,'$.execution_assumptions')
                          WHERE strategy_id=? AND opened_at LIKE ?""", (A, at(day)[:10] + "%"))
        saved = scan(client)
        item = client.get(f"{OBS}/{saved['id']}").json()
        assert item["metrics"]["trades"] == (40 if day == -6 else 38)
        assert not client.get(PROPOSALS).json()["items"]


def test_dormant_draft_does_not_block_fresh_evidence_without_a_worker(client: TestClient, book: list[int]) -> None:
    previous = draft(client)
    book[0] = 14
    scan(client)
    assert only(client)["state"] == "drafted"
    book[0] = 15
    scan(client)
    item = only(client)
    assert item["state"] == "open" and item["prior_mission_id"] == previous["id"]
    assert queries.detail(previous["id"])["deadline_elapsed"]
    assert queries.detail(previous["id"])["allowed_actions"] == []
    assert scalar("SELECT COUNT(*) FROM research_missions") == 1


def test_revised_forward_week_can_reopen_once_after_two_fresh_weeks(client: TestClient, book: list[int]) -> None:
    book[0] = -7
    previous = draft(client)
    started = act(previous, "start")
    book[0] = 1
    act(started, "close", reason="Check declared week")
    assert only(client)["follow_up"] == "persisted"
    with db.get_db_immediate() as conn:
        corrected = conn.execute("""UPDATE scanner_signal_results SET price=101
            WHERE strategy_id=? AND ts LIKE '2026-10-26T01%'""", (A,))
        assert corrected.rowcount == 1
    book[0] = 15
    scan(client)
    assert only(client)["stale"] and only(client)["version"] == 2
    book[0] = 16
    for _ in range(2):
        scan(client)
        reopened = only(client)
        assert reopened["state"] == "open" and reopened["version"] == 3
        assert reopened["id"] == previous["proposal_id"] and reopened["prior_mission_id"] == previous["id"]
    old = client.get(PROPOSALS, params={"proposal_id": reopened["id"], "version": 2}).json()["items"][0]
    assert old["stale"] and old["mission_id"] == previous["id"] and old["follow_up"] is None
    assert scalar("SELECT count(*) FROM research_missions") == 1
    assert scalar("SELECT outcome FROM research_proposal_outcomes") == "persisted"


def test_completed_outcome_remains_suppressed_even_if_temporarily_unreadable(
    client: TestClient, book: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    book[0] = -7
    started = act(draft(client), "start")
    book[0] = 1
    act(started, "close", reason="Check declared week")
    book[0] = 17
    original = paper_observation.observe

    def unavailable(conn: sqlite3.Connection, end: str) -> dict:
        if end == at(1):
            raise OSError("temporary reader failure")
        return original(conn, end)

    with monkeypatch.context() as broken:
        broken.setattr(paper_observation, "observe", unavailable)
        result = client.post(OBS, json={"include_previous": True})
        assert result.status_code == 503 and "temporary reader failure" not in result.text
    scan(client)
    row = only(client)
    assert row["state"] == "drafted" and row["version"] == 2 and row["follow_up"] == "persisted"


def test_single_week_survives_a_changed_preceding_week(client: TestClient, book: list[int]) -> None:
    book[0] = -7
    previous = scan(client, False)
    with db.get_db_immediate() as conn:
        changed = conn.execute("""UPDATE scanner_signal_results SET price=101
            WHERE strategy_id=? AND ts LIKE '2026-10-20T01%'""", (A,))
        assert changed.rowcount == 1
    book[0] = 0
    current = scan(client, False)
    assert current["previous_id"] is None and current["previous_changed"]
    assert client.get(f"{OBS}/{current['id']}").json()["end"] == at(0)
    assert scalar("SELECT count(*) FROM research_portfolio_observations") == 2
    assert not client.get(PROPOSALS).json()["items"]
    both = scan(client)
    assert both["id"] == current["id"] and both["previous_id"] != previous["id"]
    assert not both["previous_changed"] and only(client)["version"] == 1


def test_slow_verification_does_not_block_identical_confirmation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Event

    scan(client)
    row = only(client)
    started, release = Event(), Event()
    original = paper_observation.observe

    def delay_first(conn: sqlite3.Connection, end: str) -> dict:
        if not started.is_set():
            started.set()
            assert release.wait(6)
        return original(conn, end)

    monkeypatch.setattr(paper_observation, "observe", delay_first)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(client.post, url(row), json=command(row))
        try:
            assert started.wait(4)
            second = client.post(url(row), json=command(row))
        finally:
            release.set()
        response = first.result()
    assert response.status_code == second.status_code == 200
    assert response.json() == second.json() and response.json()["mission_id"]
    assert scalar("SELECT count(*) FROM research_missions") == 1


def test_writer_contention_is_retryable_and_never_duplicates_a_draft(client: TestClient) -> None:
    scan(client)
    row = only(client)
    with db.get_db_immediate():
        result = client.post(url(row), json=command(row))
        assert result.status_code == 423 and "busy" in result.json()["detail"]
    assert scalar("SELECT count(*) FROM research_missions") == 0
    receipt = client.post(url(row), json=command(row))
    assert receipt.status_code == 200
    assert client.post(url(row), json=command(row)).json() == receipt.json()
    assert scalar("SELECT count(*) FROM research_missions") == 1


@pytest.mark.parametrize("change", ["correction", "expiry"])
def test_change_during_decision_verification_leaves_no_draft(
    client: TestClient, book: list[int], change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scan(client)
    row = only(client)
    original = paper_observation.observe

    def change_after_read(conn: sqlite3.Connection, end: str) -> dict:
        data = original(conn, end)
        if end == at(0):
            if change == "expiry":
                book[0] = 1
            else:
                with db.get_db_immediate() as writer:
                    writer.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=?", (A,))
        return data

    monkeypatch.setattr(paper_observation, "observe", change_after_read)
    assert client.post(url(row), json=command(row)).status_code == 409
    assert scalar("SELECT count(*) FROM research_missions") == 0
    assert scalar("SELECT count(*) FROM research_proposals") == 1


def test_rollback_allows_cancellation_without_new_evidence(
    client: TestClient, book: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = act(draft(client), "start")
    for switch in ("FORVEN_RESEARCH_PROPOSALS", "FORVEN_RESEARCH_PORTFOLIO", "FORVEN_RESEARCH_PHASE3"):
        monkeypatch.setenv(switch, "0")
    book[0] = 9
    detail = queries.detail(started["id"])
    assert detail["allowed_actions"] == ["cancel"]
    assert act(started, "cancel", reason="Stop during rollback")["state"] == "cancelled"
    assert scalar("SELECT count(*) FROM research_proposal_outcomes") == 0
    assert scalar("SELECT count(*) FROM research_proposals") == 2
    assert scalar("SELECT count(*) FROM research_portfolio_observations") == 2
    assert scalar("SELECT mission_id FROM research_proposals WHERE state='drafted'") == started["id"]
