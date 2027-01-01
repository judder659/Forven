"""Operator history must survive roster changes without becoming an input to an agent."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from threading import Barrier
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from forven import db, migrations
from forven.research_missions import (
    finding_schema, findings, policy, queries, retrieval, review_sources, worker,
)
from forven.research_missions.models import MissionError
from forven.routers.research_missions import router
from forven.work_budget import WorkDeadlineExceeded
from tests.mission_helpers import scalar, start
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root
from tests.test_research_mission_handoff import favorable_lake as favorable_lake
from tests.test_research_review_sources import recorded as recorded
from tests.test_research_reviews import _compare, _id, _queue
from tests.test_research_reviews import original as original
from tests.test_research_reviews import profile as profile

ROOT = "/api/research/findings"
PREVIEW, IMPORT = ROOT + "/preview", ROOT + "/import"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE3", "1")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network access"))


@pytest.fixture
def client(profile: None, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    key, operator = uuid4().hex, uuid4().hex
    monkeypatch.setenv("FORVEN_API_KEY", key)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator)
    return TestClient(app, headers={"x-api-key": key, "x-operator-key": operator})


def _save(client: TestClient, **params: object) -> list[dict]:
    page = client.get(PREVIEW, params=params).json()
    assert page["items"]
    result = client.post(IMPORT, json={**params, "preview_digest": page["preview_digest"]})
    assert result.status_code == 200 and result.json() == {"saved": len(page["items"])}
    return page["items"]


def _snapshot() -> dict[str, list[tuple]]:
    # No side effects in missions, usage, private notes, permissions, trials or trading.
    with db.get_db() as conn:
        return {
            name: [tuple(row) for row in conn.execute(f'SELECT * FROM "{name}"')]
            for name, in conn.execute(
                """SELECT name FROM sqlite_master WHERE type='table'
                   AND name NOT LIKE 'research_finding%' AND name NOT LIKE 'sqlite_%'"""
            )
        }


def test_history_requires_every_opt_in_and_operator_for_all_reads_and_retries(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd = {"preview_digest": client.get(PREVIEW).json()["preview_digest"]}
    saved = _save(client)[0]
    url = f"{ROOT}/{saved['id']}"
    assert saved["mission_id"] == original["id"]
    for key, value in (
        ("FORVEN_RESEARCH_PHASE3", "0"), ("FORVEN_RESEARCH_PHASE2", "0"), ("FORVEN_RESEARCH_MISSIONS", "0"),
        ("FORVEN_ALLOW_MAINNET", "1"), ("FORVEN_ALLOW_PROPR_LIVE", "1"), ("FORVEN_EXECUTION_MODE", "live"),
    ):
        with monkeypatch.context() as off:
            off.setenv(key, value)
            if key == "FORVEN_EXECUTION_MODE":
                off.setattr("forven.config.get_execution_mode", lambda: "live")
            state = client.get(ROOT).json()
            assert not state["enabled"] and state["disabled_reason"] and not state["items"]
            for res in (client.get(PREVIEW), client.get(url), client.post(IMPORT, json=cmd)):
                assert res.status_code == 503 and saved["id"] not in res.text
            assert queries.detail(original["id"])["state"] == "completed"
    assert client.get(url).json() == saved
    client.headers.pop("x-operator-key")
    for _ in range(2):
        for res in (client.get(ROOT), client.get(PREVIEW), client.get(url), client.post(IMPORT, json=cmd)):
            assert res.status_code == 401 and saved["summary"] not in res.text
        client.headers.pop("x-api-key", None)


def test_only_exact_preview_can_save_and_no_authority_can_be_asserted(client: TestClient, original: dict) -> None:
    for params in (
        {"limit": 0}, {"limit": 21}, {"q": "a" * 101}, {"conclusion": "approved"}, {"subject": "review"},
        {"mission_id": "../another"}, {"cursor": "0"}, {"as_of": "2025-01-01"},
        {"as_of": "0001-01-01T00:00:00+13:00"}, {"as_of": "9999-12-31T23:00:00-13:00"}, {"trusted": True},
    ):
        assert client.get(ROOT, params=params).status_code == 422
    for params in ({"limit": 0}, {"cursor": str(2**63)}, {"cursor": "-4"}, {"q": "x"}, {"owner": "operator"}):
        assert client.get(PREVIEW, params=params).status_code == 422
    for path in (ROOT, PREVIEW):
        assert client.get(path, params=[("limit", 1), ("limit", 2)]).status_code == 422
    scope = {"mission_id": original["id"], "limit": 2}
    page = client.get(PREVIEW, params=scope).json()
    cmd = {**scope, "preview_digest": page["preview_digest"]}
    for extra in ({"limit": True}, {"owner": "brain"}, {"reviewed": True}, {"force": True}, {"items": page["items"]}):
        assert client.post(IMPORT, json={**cmd, **extra}).status_code == 422
    for extra in ({"mission_id": "f" * 32}, {"preview_digest": "1" * 64}, {"limit": 1}, {"cursor": "5"}):
        assert client.post(IMPORT, json={**cmd, **extra}).status_code == 409
    assert scalar("SELECT COUNT(*) FROM research_finding_imports") == 0
    assert client.post(IMPORT, json=cmd).json() == {"saved": 1}
    assert client.post(IMPORT, json={**cmd, "limit": 3}).status_code == 409


def test_restart_pagination_no_new_calls_and_no_model_dependent_identity(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    later = _compare("SECRET OPERATOR MARKER")
    before = _snapshot()
    assert not client.get(ROOT).json()["items"]
    first = client.get(PREVIEW, params={"limit": 1})
    assert "no-store" in first.headers["Cache-Control"] and "SECRET" not in first.text
    cursor = first.json()["next_cursor"]
    assert first.json()["items"][0]["mission_id"] == later["id"] and cursor
    assert scalar("SELECT COUNT(*) FROM research_findings") == 0
    newest, = _save(client, limit=1)
    assert client.get(PREVIEW, params={"limit": 1}).json()["unchanged"] == 1
    other, = _save(client, cursor=cursor, limit=1)
    assert other["mission_id"] == original["id"] and other["trusted"] is False
    assert len(other["evidence_ids"]) == 4 and other["holds"]
    assert scalar("SELECT COUNT(*) FROM research_finding_evidence") == 8
    assert client.get(PREVIEW).json()["unchanged"] == 2
    assert _snapshot() == before
    db.init_db()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=0,model='different',model_id=NULL")
        conn.execute("INSERT INTO agents(id,name,role,enabled) VALUES('replacement','Skeptic','skeptic',1)")
    assert client.get(ROOT, params={"mission_id": later["id"]}).json()["items"] == [newest]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=0")
    assert client.get(f"{ROOT}/{other['id']}").json() == other
    assert client.get(ROOT, params={"subject": "strategy"}).json()["items"] == []
    assert client.get(ROOT, params={"conclusion": "supported_in_scope"}).json()["items"] == []
    for q in ("SECRET", "experiment_id", "trusted", other["review_id"] or other["experiment_id"], "%_", "unknown"):
        assert client.get(ROOT, params={"q": q}).json()["items"] == []
    history = client.get(ROOT, params={"subject": "setting", "q": "  QuEuES ", "limit": 1}).json()
    assert history["items"] == [other] and history["next_cursor"] == other["id"]
    rest = client.get(ROOT, params={"limit": 1, "cursor": history["next_cursor"]}).json()
    assert rest["items"] == [newest] and rest["next_cursor"] is None
    stamp = scalar("SELECT MIN(created_at) FROM research_finding_imports")
    earlier = datetime.fromisoformat(stamp) - timedelta(microseconds=1)
    assert client.get(ROOT, params={"as_of": earlier.isoformat()}).json()["items"] == []
    assert client.get(ROOT, params={"as_of": stamp}).json()["items"] == [newest]
    # Presentation changes are not a new research result. Never persist private free text.
    describe = findings._setting

    def reword(plan: dict, report: dict) -> tuple[str, str, list[str]]:
        summary, scope, limits = describe(plan, report)
        return summary + " Clarification.", scope, limits

    monkeypatch.setattr(findings, "_setting", reword)
    assert client.get(f"{ROOT}/{other['id']}").json()["summary"].endswith("Clarification.")
    assert client.get(PREVIEW).json()["unchanged"] == 2


def test_stale_or_superseded_results_never_fill_a_page_or_count_as_guidance(
    client: TestClient, original: dict,
) -> None:
    old, = _save(client)
    later = _compare()
    fresh, = _save(client)
    _queue(original)
    assert worker.process_one()
    assert client.get(f"{ROOT}/{old['id']}").status_code == 404
    history = client.get(ROOT, params={"limit": 1}).json()
    assert history["items"] == [fresh] and history["next_cursor"] is None
    updated, = _save(client, mission_id=original["id"])
    assert updated["previous_id"] == old["id"] and updated["version"] == 2
    assert updated["review_state"] == "reviewed" and updated["holds"] and not updated["trusted"]
    assert updated["evidence_ids"] == old["evidence_ids"]
    assert client.get(f"{ROOT}/{old['id']}").status_code == 404
    assert client.get(ROOT).json()["items"] == [updated, fresh]
    for cursor in (old["id"], "f" * 64):
        assert client.get(ROOT, params={"cursor": cursor}).status_code == 409
    assert client.get(ROOT, params={"cursor": updated["id"]}).json()["items"] == [fresh]
    assert scalar("SELECT COUNT(*) FROM research_findings") == 3
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE research_missions SET owner='different' WHERE id=?", (later["id"],))
    assert client.get(ROOT, params={"limit": 1}).json()["items"] == [updated]
    assert not client.get(ROOT, params={"limit": 1}).json()["next_cursor"]
    assert client.get(f"{ROOT}/{fresh['id']}").status_code == 404
    assert client.get(ROOT, params={"cursor": fresh["id"]}).status_code == 409
    assert client.get(PREVIEW).json()["unchanged"] == 1
    # Withdrawing the older study also invalidates the repeated study's
    # declaration of prior exposure, even though that study is still ours.
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE research_missions SET owner='operator' WHERE id=?", (later["id"],))
        conn.execute("UPDATE research_missions SET owner='different' WHERE id=?", (original["id"],))
    assert not client.get(ROOT, params={"limit": 1}).json()["items"]
    assert client.get(f"{ROOT}/{fresh['id']}").status_code == 404
    assert client.get(PREVIEW).json()["unavailable"] == 1


def test_mid_save_change_rolls_back_the_whole_preview(
    original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _compare()
    preview = retrieval.preview(retrieval.Page())
    assert len(preview["items"]) == 2
    cmd = retrieval.SavePreview(preview_digest=preview["preview_digest"])
    writer = db.get_db_immediate

    @contextmanager
    def change_before_lock() -> Iterator[sqlite3.Connection]:
        _queue(original)
        with writer() as conn:
            yield conn

    monkeypatch.setattr(retrieval, "get_db_immediate", change_before_lock)
    with pytest.raises(MissionError, match="changed"):
        retrieval.save(cmd)
    assert scalar("SELECT COUNT(*) FROM research_findings") == 0
    assert scalar("SELECT COUNT(*) FROM research_finding_imports") == 0


def test_deadline_during_worker_downtime_blocks_the_review_without_a_new_result(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue(original)
    saved, = _save(client)
    assert saved["review_state"] == "queued"
    assert "No qualified independent review has been recorded." in saved["holds"]
    later = datetime.now(timezone.utc) + timedelta(days=7)
    monkeypatch.setattr(policy, "now", lambda: later.isoformat(timespec="microseconds"))
    after = client.get(f"{ROOT}/{saved['id']}").json()
    assert after["review_state"] == "blocked" and after["id"] == saved["id"]
    assert after["review_version"] == saved["review_version"] and after["summary"] == saved["summary"]
    assert any("deadline passed" in hold for hold in after["holds"])
    assert client.get(PREVIEW).json()["unchanged"] == 1
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1


def test_two_tabs_and_a_lost_reply_create_one_saved_version(original: dict) -> None:
    preview = retrieval.preview(retrieval.Page())
    command = retrieval.SavePreview(preview_digest=preview["preview_digest"])
    ready = Barrier(2)

    def submit() -> dict:
        ready.wait(timeout=10)
        return retrieval.save(command)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: submit(), range(2)))
    assert results == [retrieval.save(command)] * 2 == [{"saved": 1}] * 2
    assert scalar("SELECT COUNT(*) FROM research_findings") == 1
    assert scalar("SELECT COUNT(*) FROM research_finding_imports") == 1
    assert scalar("SELECT COUNT(*) FROM research_finding_evidence") == 4
    assert scalar("SELECT experiment_id FROM research_findings") == _id(original)


def test_migration_history_survives_two_upgrades_and_a_separate_profile(
    original: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = "2026_12_research_findings"
    with db.get_db_immediate() as conn:
        for table in ("research_finding_evidence", "research_findings", "research_finding_imports"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("DELETE FROM schema_migrations WHERE name=?", (migration,))
        assert migrations.apply_pending(conn) == [migration]
        assert migrations.apply_pending(conn) == []
    assert queries.detail(original["id"]) == original
    assert scalar("SELECT COUNT(*) FROM research_findings") == 0
    preview = retrieval.preview(retrieval.Page())
    stored, = preview["items"]
    command = retrieval.SavePreview(preview_digest=preview["preview_digest"])
    retrieval.save(command)
    with db.get_db_immediate() as conn:
        finding_schema.install_schema(conn)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table in ("research_findings", "research_finding_evidence", "research_finding_imports"):
            for statement in (f"DELETE FROM {table}", f"UPDATE {table} SET rowid=rowid"):
                with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                    conn.execute(statement)
    backup = tmp_path / "second-profile.db"
    # A different profile has no implicit access to snapshots from the previous one.
    with monkeypatch.context() as change:
        change.setattr(db, "FORVEN_DB", backup)
        change.setattr("forven.config.FORVEN_DB", backup)
        db.init_db()
        assert retrieval.search(retrieval.Search())["items"] == []
        with pytest.raises(MissionError, match="unavailable"):
            retrieval.detail(stored["id"])
        with pytest.raises(MissionError, match="changed"):
            retrieval.save(command)
    assert retrieval.detail(stored["id"]) == stored


def test_damaged_record_or_import_stamp_stays_out_of_all_lookup_results(client: TestClient, original: dict) -> None:
    ok, = _save(client)
    second = _compare()
    broken, = _save(client)
    # Damage the independent later record, leaving the first experiment unchanged.
    with db.get_db_immediate() as conn:
        conn.execute("DROP TRIGGER research_declaration_immutable")
        conn.execute("UPDATE research_experiments SET plan_json='[]' WHERE id=?", (_id(second),))
    preview = client.get(PREVIEW).json()
    assert (preview["unavailable"], preview["unchanged"], preview["items"]) == (1, 1, [])
    page = client.get(ROOT, params={"q": "queue", "limit": 1}).json()
    assert page["items"] == [ok] and not page["next_cursor"]
    assert client.get(f"{ROOT}/{broken['id']}").status_code == 404
    with db.get_db_immediate() as conn:
        conn.execute("DROP TRIGGER research_finding_imports_deny_UPDATE")
        conn.execute("UPDATE research_finding_imports SET created_at='1'")
    assert client.get(ROOT).json()["items"] == []
    assert client.get(f"{ROOT}/{ok['id']}").status_code == 404


def test_search_deadline_returns_no_partial_results_and_releases_the_snapshot(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _compare()
    items = _save(client)
    assert len(items) == 2
    visited = 0
    current = retrieval._current

    def count(conn: sqlite3.Connection, row: sqlite3.Row) -> dict | None:
        nonlocal visited
        visited += 1
        return current(conn, row)

    def deadline() -> None:
        if visited >= 2:
            raise WorkDeadlineExceeded()

    with monkeypatch.context() as slow:
        slow.setattr(retrieval, "_current", count)
        slow.setattr(retrieval, "check_work_budget", deadline)
        for phrase in ("", "no matching comparison"):
            visited = 0
            result = client.get(ROOT, params={"q": phrase})
            assert result.status_code == 408 and "timed out" in result.text
            assert "no-store" in result.headers["Cache-Control"]
            assert all(i["id"] not in result.text and i["summary"] not in result.text for i in items)
    assert len(client.get(ROOT).json()["items"]) == 2


def test_disarm_during_a_write_undoes_the_saved_versions(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    preview = client.get(PREVIEW).json()
    insert = retrieval._insert

    def disarm(conn: sqlite3.Connection, digest: str, item: dict) -> None:
        insert(conn, digest, item)
        monkeypatch.setenv("FORVEN_RESEARCH_PHASE3", "0")

    monkeypatch.setattr(retrieval, "_insert", disarm)
    assert client.post(IMPORT, json={"preview_digest": preview["preview_digest"]}).status_code == 503
    assert scalar("SELECT COUNT(*) FROM research_finding_imports") == 0
    assert scalar("SELECT COUNT(*) FROM research_findings") == 0
    assert scalar("SELECT COUNT(*) FROM research_finding_evidence") == 0


def test_one_transaction_for_versions_and_links_even_on_interrupted_save(
    original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _compare()
    command = retrieval.SavePreview(preview_digest=retrieval.preview(retrieval.Page())["preview_digest"])
    insert = retrieval._insert

    def crash(conn: sqlite3.Connection, digest: str, item: dict) -> None:
        insert(conn, digest, item)
        raise RuntimeError("test interruption")

    with monkeypatch.context() as mock:
        mock.setattr(retrieval, "_insert", crash)
        with pytest.raises(RuntimeError, match="interruption"):
            retrieval.save(command)
    for table in ("research_findings", "research_finding_evidence", "research_finding_imports"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 0
    assert retrieval.save(command) == {"saved": 2}
    assert retrieval.search(retrieval.Search(mission_id=original["id"]))["items"][0]["review_id"] is None


def test_recheck_local_selection_inputs_before_save_then_revoke_without_losing_other_history(
    client: TestClient, favorable_lake: None, recorded: str, lake_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setting = _compare()
    strategy = start(source="local", strategy_id=recorded)
    assert worker.process_one()
    before = _snapshot()
    preview = client.get(PREVIEW).json()
    assert {x["conclusion"] for x in preview["items"]} == {"supported_in_scope", "contradicted"}
    assert all(not x["trusted"] for x in preview["items"])
    check = review_sources.check
    writer = db.get_db_immediate
    in_writer = False

    def checked(conn: sqlite3.Connection, exp: sqlite3.Row) -> review_sources.CheckedSource:
        assert not in_writer, "Local candles must be checked before the write lock"
        return check(conn, exp)

    @contextmanager
    def source_changed() -> Iterator[sqlite3.Connection]:
        nonlocal in_writer
        (lake_root / "ohlcv/BTC-USDT/4h.parquet").touch()
        try:
            in_writer = True
            with writer() as conn:
                yield conn
        finally:
            in_writer = False

    monkeypatch.setattr(review_sources, "check", checked)
    with monkeypatch.context() as race:
        race.setattr(retrieval, "get_db_immediate", source_changed)
        failed = client.post(IMPORT, json={"preview_digest": preview["preview_digest"]})
        assert failed.status_code == 409
    assert scalar("SELECT COUNT(*) FROM research_finding_imports") == 0
    items = _save(client)
    item = next(i for i in items if i["mission_id"] == strategy["id"])
    assert item["source"] == "local"
    assert client.get(ROOT, params={"subject": "strategy", "conclusion": "supported_in_scope"}).json()["items"] == [item]
    assert _snapshot() == before
    db.kv_set("forven:settings", {"research_settings": {"external_benchmarking_enabled": False}})
    assert client.get(f"{ROOT}/{item['id']}").status_code == 404
    assert not client.get(ROOT, params={"q": "volume filter"}).json()["items"]
    eligible = client.get(ROOT).json()["items"]
    assert [row["mission_id"] for row in eligible] == [setting["id"]]
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 0
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2


def test_no_inferred_study_from_a_phase_one_result(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as before:
        before.delenv("FORVEN_RESEARCH_PHASE2")
        mission = start()
        assert worker.process_one()
    assert queries.detail(mission["id"])["state"] == "completed"
    assert not client.get(PREVIEW).json()["items"]
    assert client.get(ROOT).json()["items"] == []


def test_unreadable_source_policy_excludes_registered_history_everywhere(
    client: TestClient, favorable_lake: None, recorded: str,
) -> None:
    start(source="local", strategy_id=recorded)
    assert worker.process_one()
    item, = _save(client)
    url = ROOT + "/" + item["id"]
    assert client.get(url).status_code == 200
    prior = f"/api/research/missions/{item['mission_id']}/experiments/{item['experiment_id']}/prior-evidence"
    for value in (["book"], "book", None, {}, ["paper", 3]):
        db.kv_set("forven:settings", {"research_settings": {"allowed_external_source_types": value}})
        assert client.get(PREVIEW).json()["unavailable"] == 1
        assert client.get(ROOT).json()["items"] == []
        assert client.get(url).status_code == 404
        assert client.get(url + "/comparison").status_code == 404
        assert client.get(prior).status_code == 404
    db.kv_set("forven:settings", {})
    assert client.get(url).json() == item


@pytest.mark.parametrize("field", ["created_at", "cached_at"])
def test_future_benchmark_source_cannot_start_a_comparison(
    client: TestClient, favorable_lake: None, recorded: str, field: str,
) -> None:
    with db.get_db_immediate() as conn:
        conn.execute(f"UPDATE hypothesis_artifacts SET {field}='2999-01-01T00:00:00Z'")
    start(source="local", strategy_id=recorded)
    assert worker.process_one()
    assert scalar("SELECT COUNT(*) FROM research_experiments WHERE frozen_at IS NOT NULL") == 0
    assert scalar("SELECT COUNT(*) FROM research_evidence WHERE kind='preview_started'") == 0
    assert client.get(PREVIEW).json()["items"] == []


def test_preview_and_save_recheck_first_source_after_last_study(
    client: TestClient, favorable_lake: None, lake_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _compare()
    start(source="local")
    assert worker.process_one()
    path = lake_root / "ohlcv/BTC-USDT/4h.parquet"
    page = client.get(PREVIEW).json()
    assert [item["source"] for item in page["items"]] == ["local", "synthetic"]
    verify = findings.verify_source

    def change(conn: sqlite3.Connection, exp: sqlite3.Row, **kwargs: object) -> tuple:
        result = verify(conn, exp, **kwargs)
        if result[0]["subject"] == "setting" and bool(kwargs.get("source")) == during_write:
            path.rename(path.with_suffix(".withdrawn"))
        return result

    monkeypatch.setattr(findings, "verify_source", change)
    for during_write in (False, True):
        response = (client.post(IMPORT, json={"preview_digest": page["preview_digest"]})
                    if during_write else client.get(PREVIEW))
        assert response.status_code == 409
        assert all(item["id"] not in response.text for item in page["items"])
        path.with_suffix(".withdrawn").rename(path)
    assert scalar("SELECT COUNT(*) FROM research_finding_imports") == 0
    assert scalar("SELECT COUNT(*) FROM research_findings") == 0
    assert scalar("SELECT COUNT(*) FROM research_finding_evidence") == 0
