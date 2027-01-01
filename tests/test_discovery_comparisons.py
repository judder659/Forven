"""Exercise the operator paths against closed studies in disposable profiles."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from forven import db, migrations
from forven.research_missions import finding_index, policy, retrieval, worker
from forven.research_missions.models import MissionError
from forven.work_budget import WorkDeadlineExceeded
from tests.mission_helpers import scalar, start
from tests.test_research_findings import (
    ROOT, _save, _snapshot, client as client, consumer_index as consumer_index, favorable_lake as favorable_lake,
    isolated as isolated, lake_root as lake_root, original as original, profile as profile, recorded as recorded,
)
from tests.test_research_reviews import _compare, _queue

REBUILD = ROOT + "/rebuild"


def _url(item: dict) -> str:
    return f"{ROOT}/{item['id']}"


def test_opposite_rule_results_with_source_withdrawal_and_rebuild(
    client: TestClient, favorable_lake: None, recorded: str, lake_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    start()
    assert worker.process_one()
    start(source="local", strategy_id=recorded)
    assert worker.process_one()
    _compare("Unrelated private question")
    before = _snapshot()
    saved = _save(client)
    anchor, = [item for item in saved if item["subject"] == "strategy" and item["source"] == "synthetic"]
    opposite, = [item for item in saved if item["source"] == "local"]
    assert anchor["conclusion"] == "contradicted" and opposite["conclusion"] == "supported_in_scope"
    link = _url(anchor) + "/comparison"
    assert [item["id"] for item in client.get(ROOT, params={
        "mission_id": anchor["mission_id"], "conclusion": "contradicted",
    }).json()["items"]] == [anchor["id"]]
    response = client.get(link)
    assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
    assert not any(text in response.text for text in (
        "private-reference", "Persuasive author", "Unrelated private", "rule_digest", "data_digest", "plan_json",
    ))
    result = response.json()
    assert result["anchor"] == anchor
    assert (result["study_count"], result["input_count"], result["conflict"]) == (2, 2, True)
    row, = result["related"]
    assert row["relationship"] == "contradicts" and not row["shared_input"] and row["finding"] == opposite
    assert "synthetic" in row["reason"] and "local" in row["reason"]
    assert client.get(_url(opposite) + "/comparison").json()["related"][0]["finding"] == anchor
    assert client.post(REBUILD, json={}).status_code == 200
    assert _snapshot() == before
    # A newly protected period excludes the old result before any local
    # candle read, even when the original postings remain in the index.
    with monkeypatch.context() as restricted:
        restricted.setattr("forven.research_contract.research_holdout_settings",
                           lambda *_a, **_k: {"roll": "manual", "cutoff": "2025-01-01"})
        restricted.setattr("forven.research_missions.experiments.load_inputs",
                           lambda *_a, **_k: pytest.fail("Unexpected access to sealed candles"))
        withheld = client.get(link)
        assert withheld.json()["study_count"] == 1 and opposite["id"] not in withheld.text
        assert client.get(_url(opposite)).status_code == 404
        assert client.get(ROOT, params={"q": "local"}).json()["items"] == []
        assert client.post(REBUILD, json={}).status_code == 200
    assert client.get(link).json() == result
    assert client.get(ROOT, params={"q": "local"}).json()["items"] == [opposite]
    # A real data gap cannot become a negative observation. Restore the exact
    # input, then independently withdraw permission with the old index intact.
    path = lake_root / "ohlcv/BTC-USDT/4h.parquet"
    moved = path.rename(path.with_suffix(".absent"))
    assert client.get(link).json()["related"] == []
    moved.rename(path)
    assert client.get(link).json() == result
    db.kv_set("forven:settings", {"research_settings": {"external_benchmarking_enabled": False}})
    held = _snapshot()
    for _ in range(2):
        current = client.get(link)
        assert opposite["id"] not in current.text and opposite["summary"] not in current.text
        assert not current.json()["conflict"] and current.json()["study_count"] == 1
        assert client.get(_url(opposite) + "/comparison").status_code == 404
        assert client.post(_url(opposite) + "/correction", json={"reason": "source"}).status_code == 404
        assert client.get(ROOT, params={"q": "local"}).json()["items"] == []
        rebuild = client.post(REBUILD, json={}).json()
        assert rebuild["indexed"] == (2 if rebuild["available"] else 0)
    assert _snapshot() == held


def test_repeated_queue_studies_count_one_input_and_keep_cutoff(client: TestClient, original: dict) -> None:
    anchor, = _save(client)
    stamp = scalar("SELECT created_at FROM research_finding_imports")
    _compare()
    _compare()
    newest, other = _save(client)
    link = _url(anchor) + "/comparison"
    body = client.get(link).json()
    assert (body["study_count"], body["input_count"], body["conflict"]) == (3, 1, False)
    example, = body["related"]
    assert example["finding"] == newest and example["shared_input"] and example["relationship"] == "supports"
    assert other["id"] != newest["id"]
    limited = client.get(link, params={"as_of": stamp}).json()
    assert limited["study_count"] == 1 and not limited["related"]
    earlier = (datetime.fromisoformat(stamp) - timedelta(microseconds=1)).isoformat()
    for url in (link, _url(anchor)):
        assert client.get(url, params={"as_of": earlier}).status_code == 404
        assert client.get(url, params={"unknown": "value"}).status_code == 422
        assert client.get(url, params=[("as_of", stamp), ("as_of", stamp)]).status_code == 422
        assert client.get(url, params={"as_of": "0001-01-01"}).status_code == 422
    assert client.get(_url(newest), params={"as_of": stamp}).status_code == 404
    _queue(original)
    assert worker.process_one()
    changed, = _save(client)
    assert changed["previous_id"] == anchor["id"]
    assert client.get(link, params={"as_of": stamp}).status_code == 404
    new_cohort = client.get(_url(changed) + "/comparison").json()
    assert new_cohort["study_count"] == 3
    assert new_cohort["coverage"] == [
        {"outcome": "supported_in_scope", "studies": 0, "reviewed": 0, "flagged": 0},
        {"outcome": "contradicted", "studies": 3, "reviewed": 1, "flagged": 0},
        {"outcome": "inconclusive", "studies": 0, "reviewed": 0, "flagged": 0},
    ]


def test_version_flag_is_append_only_idempotent_and_cannot_review_or_dispatch(
    client: TestClient, original: dict,
) -> None:
    item, = _save(client)
    before = _snapshot()
    flag = _url(item) + "/correction"
    command = {"reason": "scope"}
    for invalid in ({}, {"reason": "force"}, {**command, "approved": True}, {**command, "text": "private"}):
        assert client.post(flag, json=invalid).status_code == 422
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: retrieval.flag(item["id"], retrieval.Correction(**command)), range(2)))
    assert replies == [command, command]
    assert client.post(flag, json=command).json() == command
    assert client.post(flag, json={"reason": "source"}).status_code == 409
    flagged = {**item, "correction_reason": "scope"}
    assert client.get(_url(item)).json() == flagged
    assert client.get(ROOT).json()["items"] == [flagged]
    assert client.get(_url(item) + "/comparison").json()["anchor"] == flagged
    with db.get_db_immediate() as conn:
        for sql in ("DELETE FROM research_finding_corrections", "UPDATE research_finding_corrections SET reason='source'"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(sql)
    assert _snapshot() == before
    _queue(original)
    assert worker.process_one()
    updated, = _save(client)
    assert not updated.get("correction_reason") and updated["previous_id"] == item["id"]
    assert client.post(flag, json=command).status_code == 404
    assert scalar("SELECT COUNT(*) FROM research_finding_corrections") == 1


def test_operator_and_paper_gate_on_new_paths(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    item, = _save(client)

    def denied(status: int) -> None:
        for reply in (
            client.get(_url(item) + "/comparison"),
            client.post(_url(item) + "/correction", json={"reason": "measurement"}),
            client.post(REBUILD, json={}),
        ):
            assert reply.status_code == status and item["summary"] not in reply.text

    assert client.post(REBUILD, json={"include_sealed": True}).status_code == 422
    with monkeypatch.context() as unsafe:
        unsafe.setenv("FORVEN_ALLOW_MAINNET", "1")
        denied(503)
    client.headers.pop("x-operator-key")
    denied(401)
    assert scalar("SELECT COUNT(*) FROM research_finding_corrections") == 0


def test_migration_and_restored_profile_with_and_without_search_index(
    client: TestClient, original: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor, = _save(client)
    with db.get_db_immediate() as conn:
        conn.execute("DROP TABLE research_finding_corrections")
        conn.execute("DELETE FROM schema_migrations WHERE name='2026_12_finding_corrections'")
        assert migrations.apply_pending(conn) == ["2026_12_finding_corrections"]
        assert migrations.apply_pending(conn) == []
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    _compare("A private story for this test")
    second, = _save(client)
    before = _snapshot()
    params = {"q": "QuEuEs", "limit": 1}
    expected = client.get(ROOT, params=params).json()
    assert expected["items"] == [second] and expected["next_cursor"] == second["id"]
    result = client.get(_url(anchor) + "/comparison").json()
    restored = tmp_path / "restored.db"
    db.backup_db(restored)
    with monkeypatch.context() as other:
        other.setattr(db, "FORVEN_DB", tmp_path / "independent.db")
        other.setattr("forven.config.FORVEN_DB", db.FORVEN_DB)
        db.init_db()
        assert client.get(_url(anchor) + "/comparison").status_code == 404
        assert client.post(_url(second) + "/correction", json={"reason": "scope"}).status_code == 404
        assert not client.get(ROOT, params=params).json()["items"]
        assert client.post(REBUILD, json={}).json()["indexed"] == 0
    monkeypatch.setattr(db, "FORVEN_DB", restored)
    monkeypatch.setattr("forven.config.FORVEN_DB", restored)
    with db.get_db_immediate() as conn:
        conn.execute("DROP TABLE IF EXISTS research_finding_fts")
    with monkeypatch.context() as absent:
        absent.setattr(finding_index, "install_schema", lambda _: False)
        assert client.post(REBUILD, json={}).json() == {"indexed": 0, "available": False}
        assert client.get(ROOT, params=params).json() == expected
    for _ in range(2):
        state = client.post(REBUILD, json={}).json()
        assert state["indexed"] == (2 if state["available"] else 0)
        assert client.get(ROOT, params=params).json() == expected
        assert client.get(ROOT, params={**params, "cursor": second["id"]}).json()["items"] == [anchor]
        assert client.get(_url(anchor) + "/comparison").json() == result
        assert not client.get(ROOT, params={"q": "private story"}).json()["items"]
        assert _snapshot() == before


def test_stale_rebuild_and_interrupted_comparison_cannot_return_partial_history(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, = _save(client)
    later = _compare()
    _save(client)
    verify = retrieval._verified

    def concurrent_write(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple | None:
        value = verify(conn, row)
        with db.get_db_immediate() as other:
            other.execute("UPDATE research_missions SET owner='different' WHERE id=?", (later["id"],))
        return value

    with monkeypatch.context() as changed:
        changed.setattr(retrieval, "_verified", concurrent_write)
        assert client.post(REBUILD, json={}).status_code == 409
    assert client.get(_url(first) + "/comparison").json()["study_count"] == 1

    def interrupted() -> None:
        raise WorkDeadlineExceeded()

    with monkeypatch.context() as expiring:
        expiring.setattr(retrieval, "check_work_budget", interrupted)
        for reply in (client.post(REBUILD, json={}), client.get(_url(first) + "/comparison")):
            assert reply.status_code == 408 and first["id"] not in reply.text
    assert client.post(REBUILD, json={}).status_code == 200


def test_changed_files_during_comparison_or_flag_are_never_mixed(
    client: TestClient, favorable_lake: None, lake_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    start(source="local")
    assert worker.process_one()
    saved, = _save(client)
    path = lake_root / "ohlcv/BTC-USDT/4h.parquet"
    compare = retrieval.finding_comparison.compare

    def touch_after_read(anchor: tuple, others: list) -> dict:
        path.touch()
        return compare(anchor, others)

    monkeypatch.setattr(retrieval.finding_comparison, "compare", touch_after_read)
    reply = client.get(_url(saved) + "/comparison")
    assert reply.status_code == 409 and saved["summary"] not in reply.text
    writer = db.get_db_immediate

    def touching_writer() -> object:
        path.touch()
        return writer()

    monkeypatch.setattr(retrieval, "get_db_immediate", touching_writer)
    assert client.post(_url(saved) + "/correction", json={"reason": "source"}).status_code == 404
    assert scalar("SELECT COUNT(*) FROM research_finding_corrections") == 0


def test_corrupt_or_future_flag_does_not_supply_searchable_text(
    client: TestClient, original: dict,
) -> None:
    item, = _save(client)
    retrieval.flag(item["id"], retrieval.Correction(reason="measurement"))
    now = datetime.fromisoformat(policy.now())
    with db.get_db_immediate() as conn:
        conn.execute("DROP TRIGGER research_finding_corrections_deny_UPDATE")
        conn.execute("UPDATE research_finding_corrections SET created_at=?", ((now + timedelta(days=1)).isoformat(),))
    with pytest.raises(MissionError, match="unavailable"):
        retrieval.detail(item["id"])
    with db.get_db_immediate() as conn:
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute("UPDATE research_finding_corrections SET created_at=?,reason='private text'", (now.isoformat(),))
    assert client.get(_url(item) + "/comparison").status_code == 404
    assert not client.get(ROOT).json()["items"]
