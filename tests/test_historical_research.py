"""Retrospective pointers stay separate from results, publication and agent memory."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from forven import db, hypotheses, research_holdout
from forven.research_missions import historical, policy
from forven.research_missions.models import MissionError
from forven.routers.research_missions import router
from tests.mission_helpers import enable, scalar

ROOT = "/api/research/history"
SEAL = {"enabled": True, "roll": "manual", "cutoff": "2026-01-01"}


@pytest.fixture
def profile(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE3", "1")
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("Unexpected network access"))
    monkeypatch.setattr(research_holdout, "unsealed", lambda: pytest.fail("No held-back test"))
    db.kv_set("forven:settings", {"research_settings": {"research_holdout": SEAL}})


def _backtest(conn: sqlite3.Connection, key: str, **changes: str) -> None:
    conn.execute("""
        INSERT INTO backtest_results(result_id,strategy_id,timeframe,result_type,start_date,end_date,created_at,
                                     metrics_json,config_json)
        VALUES(:id,'S00001',:timeframe,:kind,:start,:end,:recorded,'{"return":987654,"winner":"private"}',:config)
    """, {
        "id": key, "kind": "backtest", "timeframe": "4h", "start": "2024-01-01", "end": "2024-07-30",
        "recorded": "2025-08-01T00:00:00Z", "config": '{"strategy_id":"S00001"}', **changes,
    })


@pytest.fixture
def idea(profile: None) -> str:
    with db.get_db_immediate() as conn:
        conn.execute("""
            INSERT INTO hypotheses(id,display_id,lane,source_type,mechanism,title,market_thesis,target_assets,
                                   target_timeframes,operator_notes,verdict_memo,verdict_memo_at,created_at)
            VALUES('HYP-0123456789ab','H00001','exploration','agent_original','private mechanism','private title',
                   'private thesis','[]','[]','private draft','{"outcome":"private"}','2025-10-01T00:00:00Z',
                   '2025-01-01T00:00:00Z')
        """)
        conn.execute("""
            INSERT INTO hypothesis_verdict_memos(id,hypothesis_id,payload,written_at,written_by)
            VALUES('private memo identifier','HYP-0123456789ab','{"outcome":"private"}',
                   '2025-10-01T00:00:00+00:00','private reviewer')
        """)
        conn.execute("""
            INSERT INTO strategies(id,hypothesis_id,name,type,created_at)
            VALUES('S00001','HYP-0123456789ab','private name','custom','2025-01-02T00:00:00Z')
        """)
        _backtest(conn, "private winner")
        _backtest(conn, "private alternate", config='{"strategy_id":"S00002"}')
    return "HYP-0123456789ab"


def _save(query: historical.Query) -> tuple[dict, historical.Save]:
    page = historical.preview(query)
    command = historical.Save(**query.model_dump(), preview_digest=page["preview_digest"])
    assert historical.save(command) == historical.save(command) == {"saved": len(page["items"])}
    return page, command


def _snapshot() -> dict[str, list[tuple]]:
    with db.get_db() as conn:
        return {
            name: [tuple(row) for row in conn.execute(f'SELECT * FROM "{name}"')]
            for name, in conn.execute(
                """SELECT name FROM sqlite_master WHERE type='table'
                   AND name NOT LIKE 'research_historical_%' AND name NOT LIKE 'sqlite_%'"""
            )
        }


def test_import_in_three_sessions_deduplicates_inline_memos_and_never_certifies_results(idea: str) -> None:
    before = _snapshot()
    query = historical.Query()
    expected = historical.preview(query)
    assert [row["kind"] for row in expected["items"]] == ["hypothesis", "memo", "backtest", "backtest"]
    assert [row["issue"] for row in expected["items"]] == [None, None, "registration_link", None]
    assert all(not row["trusted"] and row["hypothesis"] == "H00001" for row in expected["items"])
    assert not any(text in json.dumps(expected) for text in ("private", "987654", "2024-", "2025-", "2026-"))
    first, _ = _save(historical.Query(limit=1))
    # Continue once via the page key and once by simply reopening the importer.
    second, _ = _save(historical.Query(limit=1, cursor=first["next_cursor"]))
    last, _ = _save(query)
    assert first["items"] + second["items"] + last["items"] == expected["items"]
    assert historical.preview(query)["items"] == []
    assert historical.list_history(query)["items"] == expected["items"]
    assert _snapshot() == before
    with db.get_db_immediate() as conn:
        historical.install_schema(conn)
        for table in ("research_historical_imports", "research_historical_references"):
            assert "private" not in str([tuple(row) for row in conn.execute(f"SELECT * FROM {table}")])
            for action in (f"DELETE FROM {table}", f"UPDATE {table} SET rowid=rowid"):
                with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                    conn.execute(action)
    assert scalar("SELECT COUNT(*) FROM research_historical_references") == 4
    assert scalar("SELECT COUNT(*) FROM research_historical_imports") == 3
    assert scalar("SELECT COUNT(*) FROM research_findings") == 0


def test_sealed_future_trashed_and_unverifiable_rows_do_not_affect_page_or_digest(idea: str) -> None:
    query = historical.Query()
    original = historical.preview(query)
    with db.get_db_immediate() as conn:
        _backtest(conn, "private shot", kind="holdout")
        _backtest(conn, "sealed", end="2026-02-01", recorded="2026-03-01T00:00:00Z")
        _backtest(conn, "crosses", end="2025-12-31T22:00:00Z", recorded="2026-03-01T00:00:00Z")
        _backtest(conn, "week", timeframe="1w", end="2025-12-31", recorded="2026-03-01T00:00:00Z")
        _backtest(conn, "future", recorded="2999-01-01T00:00:00Z")
        _backtest(conn, "no date", end="")
        _backtest(conn, "trashed")
        conn.execute("INSERT INTO backtest_result_trash VALUES('trashed','2025-12-31T12:00:00Z')")
        _backtest(conn, "what if", config='{"what_if":true}')
        _backtest(conn, "pending", config='{"status":"queued"}')
        _backtest(conn, "malformed", config="invalid")
        _backtest(conn, "non-text", config='{"strategy_id":1e999}')
        _backtest(conn, "invalid date")
        conn.execute("UPDATE backtest_results SET end_date=x'0a00' WHERE result_id='invalid date'")
        _backtest(conn, "spent", config='{"holdout_spent":true}')
        conn.execute("""INSERT INTO hypothesis_verdict_memos VALUES(
            'future row',?,'{"verdict":"private"}','2999-01-01T00:00:00Z','private')""", (idea,))
    assert historical.preview(query) == original
    _save(query)
    assert historical.list_history(query)["items"] == original["items"]
    db.kv_set("forven:settings", {"research_settings": {"research_holdout": {**SEAL, "cutoff": "2024-04-01"}}})
    assert [row["kind"] for row in historical.list_history(query)["items"]] == ["hypothesis"]
    db.kv_set("forven:settings", {"research_settings": {"research_holdout": {**SEAL, "cutoff": "invalid"}}})
    with pytest.raises(MissionError, match="permissions"):
        historical.list_history(query)


def test_recheck_source_permissions_on_preview_save_lookup_and_cursor(idea: str) -> None:
    query = historical.Query()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE hypotheses SET lane='benchmarking',source_type='public_benchmark' WHERE id=?", (idea,))
    assert historical.preview(query)["items"] == []
    artifact = hypotheses.add_hypothesis_artifact(
        hypothesis_id=idea, source_type="blog", source_title="private", source_ref="https://private.invalid",
        claimed_edge="private", implementation_summary="private", cached_content="private content",
    )
    page, _ = _save(historical.Query(limit=2))
    assert page["items"][1]["artifact"] == artifact["id"]
    assert "private" not in json.dumps(page)
    pending = historical.preview(query)
    cursor = historical.list_history(historical.Query(limit=1))["next_cursor"]
    for denied in (
        {"research_sources": {"blog": {"enabled": False}}},
        {"external_benchmarking_enabled": False},
        {"allowed_external_source_types": ["book"]},
        {"allowed_external_source_types": "book"},
        {"allowed_external_source_types": None},
        {"allowed_external_source_types": {}},
        {"allowed_external_source_types": ["blog", 1]},
    ):
        db.kv_set("forven:settings", {"research_settings": {"research_holdout": SEAL, **denied}})
        assert historical.list_history(query)["items"] == historical.preview(query)["items"] == []
        with pytest.raises(MissionError, match="changed"):
            historical.list_history(historical.Query(cursor=cursor))
        with pytest.raises(MissionError, match="changed"):
            historical.save(historical.Save(preview_digest=pending["preview_digest"]))
    db.kv_set("forven:settings", {"research_settings": {"research_holdout": SEAL}})
    assert historical.list_history(query)["items"] == page["items"]
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM hypothesis_artifacts WHERE id=?", (artifact["id"],))
    assert not historical.list_history(query)["items"]
    assert not historical.preview(query)["items"]
    assert scalar("SELECT COUNT(*) FROM research_historical_references") == 2


def test_cutoffs_and_independent_profiles(idea: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = datetime.now(timezone.utc) - timedelta(minutes=1)
    query = historical.Query(as_of=before)
    page, _ = _save(query)
    assert not historical.list_history(query)["items"]
    after = historical.Query()
    assert historical.list_history(after)["items"] == page["items"]
    with monkeypatch.context() as another:
        another.setattr(db, "FORVEN_DB", tmp_path / "independent.db")
        another.setattr("forven.config.FORVEN_DB", db.FORVEN_DB)
        db.init_runtime_db()
        assert not historical.list_history(after)["items"]
        assert not historical.preview(after)["items"]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE hypotheses SET deleted_at=? WHERE id=?", (policy.now(), idea))
    assert historical.list_history(after)["items"] == []
    assert historical.preview(after)["items"] == []


def test_operator_commands_require_strict_scope_and_opt_in(idea: str, monkeypatch: pytest.MonkeyPatch) -> None:
    key, operator = "disposable-key", "disposable-operator"
    monkeypatch.setenv("FORVEN_API_KEY", key)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, headers={"x-api-key": key, "x-operator-key": operator})
    preview = ROOT + "/preview"
    save = ROOT + "/import"
    read = client.get(preview, params={"limit": 2})
    assert read.status_code == 200 and "no-store" in read.headers["Cache-Control"]
    cmd = {"preview_digest": read.json()["preview_digest"], "limit": 2}
    for path in (ROOT, preview):
        for scope in ({"trusted": True}, {"cursor": "-1"}, {"limit": 21}, {"as_of": "2025-01-01"}):
            assert client.get(path, params=scope).status_code == 422
        assert client.get(path, params=[("limit", 1), ("limit", 2)]).status_code == 422
    assert client.post(save, json={**cmd, "owner": "brain"}).status_code == 422
    assert client.post(save, json={**cmd, "limit": 1}).status_code == 409
    assert client.post(save, json=cmd).json() == {"saved": 2}
    assert client.post(save, json=cmd).json() == {"saved": 2}
    assert client.get(ROOT).json()["items"] == read.json()["items"]
    with monkeypatch.context() as off:
        off.setenv("FORVEN_RESEARCH_PHASE3", "0")
        for response in (client.get(ROOT), client.get(preview), client.post(save, json=cmd)):
            assert response.status_code == 503
    client.headers.pop("x-operator-key")
    for response in (client.get(ROOT), client.get(preview), client.post(save, json=cmd)):
        assert response.status_code == 401


def test_profile_restart_preserves_confirmations_and_excludes_duplicates(idea: str) -> None:
    scope = historical.Query(limit=1)
    full = historical.preview(historical.Query())
    for expected in full["items"][:2]:
        batch, confirmation = _save(scope)
        assert batch["items"] == [expected]
        db.init_runtime_db()
        assert historical.save(confirmation) == {"saved": 1}
    assert historical.preview(historical.Query())["items"] == full["items"][2:]
    assert historical.list_history(historical.Query())["items"] == full["items"][:2]
    assert scalar("SELECT COUNT(*) FROM research_historical_references") == 2


def test_concurrent_withdrawal_invalidates_the_entire_confirmation(idea: str, monkeypatch: pytest.MonkeyPatch) -> None:
    original = historical._preview
    digest = historical.preview(historical.Query())["preview_digest"]

    def withdraw(conn: sqlite3.Connection, query: historical.Query) -> dict:
        result = original(conn, query)
        with db.get_db_immediate() as writer:
            writer.execute("UPDATE hypotheses SET archived_at=? WHERE id=?", (policy.now(), idea))
        return result

    with monkeypatch.context() as race:
        race.setattr(historical, "_preview", withdraw)
        with pytest.raises(MissionError, match="changed"):
            historical.save(historical.Save(preview_digest=digest))
    assert not historical.preview(historical.Query())["items"]
    assert scalar("SELECT COUNT(*) FROM research_historical_references") == 0
    assert scalar("SELECT COUNT(*) FROM research_historical_imports") == 0


def test_job_headers_must_agree_on_completion_and_window_on_every_read(idea: str) -> None:
    query = historical.Query()
    original = historical.preview(query)
    with db.get_db_immediate() as conn:
        for side in ("config_json", "metrics_json"):
            for key, value in (
                ("status", "queued"), ("status", "failed"), ("error", "private error"),
                ("offline_example", True), ("holdout", True), ("what_if", True),
                ("end", "2026-01-01"), ("end_date", "2025-07-28"),
                ("start_date", "2024-01-02"), ("start", 123), ("timeframe", "5m"),
            ):
                rid = f"{side}-{key}-{value}"
                _backtest(conn, rid, config='{"strategy_id":"S00001","status":"completed"}')
                conn.execute(f"UPDATE backtest_results SET {side}=? WHERE result_id=?",
                             (json.dumps({"strategy_id": "S00001", key: value}), rid))
        _backtest(conn, "malformed metrics")
        conn.execute("UPDATE backtest_results SET metrics_json='x' WHERE result_id='malformed metrics'")
        # Matching fields preserve the identity of a pointer with legacy headers.
        conn.execute("""UPDATE backtest_results SET metrics_json=json_set(metrics_json,
            '$.status','completed','$.start_date',start_date,'$.end',end_date) WHERE result_id='private winner'""")
    assert historical.preview(query) == original
    page, _ = _save(query)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=json_object('status','cancelled')")
    assert historical.list_history(query)["items"] == page["items"][:2]
    assert historical.preview(query)["items"] == []
