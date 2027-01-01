"""Operator-only declaration lineage, immutable version receipts and prior observations."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.research_missions import retrieval, worker
from tests.mission_helpers import scalar, start
from tests.test_research_findings import (
    PREVIEW, ROOT, _save, _snapshot, client as client, consumer_index as consumer_index, favorable_lake as favorable_lake,
    isolated as isolated, lake_root as lake_root, original as original, profile as profile, recorded as recorded,
)
from tests.test_research_reviews import _compare, _id, _queue


def _prior(mission: dict) -> str:
    return f"/api/research/missions/{mission['id']}/experiments/{_id(mission)}/prior-evidence"


def _compare_url(finding: dict) -> str:
    return f"{ROOT}/{finding['id']}/comparison"


def test_prior_evidence_requires_saved_versions_in_the_frozen_scope(client: TestClient, original: dict) -> None:
    old, = _save(client)
    second = _compare("private second")
    more, = _save(client)
    late = _compare("private late")
    target = _compare("private new")
    _save(client)
    _compare("private future")
    _save(client)
    before = _snapshot()
    assert client.get(_prior(original)).json()["study_count"] == 0
    assert client.get(_prior(second)).json()["related"][0]["finding"] == old
    response = client.get(_prior(target))
    assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
    assert "private" not in response.text and _id(late) not in response.text
    page = response.json()
    assert page["as_of"] == scalar("SELECT frozen_at FROM research_experiments WHERE id=?", _id(target))
    assert page["study_count"] == 2 and page["input_count"] == 1
    row, = page["related"]
    assert row["finding"] == more and row["shared_input"] and row["relationship"] == "supports"
    assert _snapshot() == before
    # Post-declaration concerns and revised reviews cannot pass as prior observations.
    assert client.post(f"{ROOT}/{more['id']}/correction", json={"reason": "source"}).status_code == 200
    assert client.get(_prior(target)).json()["study_count"] == 1
    _queue(original)
    assert worker.process_one()
    changed, = _save(client)
    withdrawn = client.get(_prior(target))
    assert withdrawn.json()["study_count"] == 0
    assert old["id"] not in withdrawn.text and changed["id"] not in withdrawn.text


def test_prior_evidence_is_scope_bound_and_operator_only(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)
    target = _compare()
    url = _prior(target)
    assert client.get(url.replace(target["id"], original["id"])).status_code == 404
    assert client.get(url, params={"as_of": "2999-01-01T00:00:00Z"}).status_code == 422
    with monkeypatch.context() as off:
        off.setenv("FORVEN_RESEARCH_PHASE3", "0")
        assert client.get(url).status_code == 503
    client.headers.pop("x-operator-key")
    assert client.get(url).status_code == 401


def test_version_trail_checks_supersession_review_and_flag_without_reviving_old_claims(
    client: TestClient, original: dict,
) -> None:
    first, = _save(client)
    assert client.post(f"{ROOT}/{first['id']}/correction", json={"reason": "scope"}).status_code == 200
    _queue(original)
    queued, = _save(client)
    assert worker.process_one()
    reviewed, = _save(client)
    before = _snapshot()
    response = client.get(_compare_url(reviewed))
    assert response.status_code == 200 and "This story" not in response.text
    provenance = response.json()["provenance"]
    assert provenance["author"] == "simulation-agent" and "queue" in provenance["sample"]
    assert "worker" in provenance["question"]
    assert any("synthetic" in note for note in provenance["conditions"])
    versions = provenance["versions"]
    for item, version in zip((first, queued, reviewed), versions, strict=True):
        assert version["id"] == item["id"] and version["version"] == item["version"]
        assert version["review_version"] == item["review_version"]
        assert version["supersedes"] == version["refines"] == item["previous_id"]
        assert version["correction_reason"] == ("scope" if item == first else None)
        assert "summary" not in version and "conclusion" not in version
    assert client.get(_compare_url(first)).status_code == 404
    assert client.get(_compare_url(queued)).status_code == 404
    assert _snapshot() == before
    with db.get_db_immediate() as conn:
        conn.execute("DROP TRIGGER research_finding_evidence_deny_DELETE")
        conn.execute("DELETE FROM research_finding_evidence WHERE finding_id=?", (first["id"],))
    response = client.get(_compare_url(reviewed))
    assert response.status_code == 404 and first["id"] not in response.text


def test_withdrawn_local_source_cannot_supply_provenance_or_prior_citations(
    client: TestClient, favorable_lake: None, recorded: str,
) -> None:
    start(source="local", strategy_id=recorded)
    assert worker.process_one()
    local, = _save(client)
    provenance = client.get(_compare_url(local)).json()["provenance"]
    assert "closed trades" in provenance["sample"]
    assert "selection sample" in provenance["conditions"][0]
    assert "private-reference" not in str(provenance)
    url = f"/api/research/missions/{local['mission_id']}/experiments/{local['experiment_id']}/prior-evidence"
    assert client.get(url).status_code == 200
    db.kv_set("forven:settings", {"research_settings": {"external_benchmarking_enabled": False}})
    for path in (_compare_url(local), url):
        reply = client.get(path)
        assert reply.status_code == 404 and local["id"] not in reply.text


def test_search_rechecks_local_files_for_cursor_returned_item_and_lookahead(
    client: TestClient, favorable_lake: None, lake_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _compare()
    first, = _save(client)
    start(source="local")
    assert worker.process_one()
    local, = _save(client)
    _compare()
    last, = _save(client)
    path = lake_root / "ohlcv/BTC-USDT/4h.parquet"
    current = retrieval._current

    def swap(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple | None:
        checked = current(conn, row)
        if row["id"] == change_at:
            path.touch()
        return checked

    for params, change_at in (
        ({"limit": 1}, local["id"]), ({"limit": 2}, first["id"]),
        ({"cursor": local["id"]}, first["id"]), ({"limit": 10}, first["id"]),
    ):
        with monkeypatch.context() as changed:
            changed.setattr(retrieval, "_current", swap)
            reply = client.get(ROOT, params=params)
            assert reply.status_code == 409 and "no-store" in reply.headers["Cache-Control"]
            assert all(item["id"] not in reply.text for item in (first, local, last))
    assert client.get(ROOT).json()["items"] == [last, local, first]


def test_flag_projection_obeys_cutoff_in_search_detail_comparison_and_prior(
    client: TestClient, original: dict,
) -> None:
    item, = _save(client)
    cutoff = scalar("SELECT created_at FROM research_finding_imports")
    target = _compare()
    detail = f"{ROOT}/{item['id']}"
    assert client.post(detail + "/correction", json={"reason": "measurement"}).status_code == 200
    for params, flagged in (({"as_of": cutoff}, False), ({}, True)):
        expected = {**item, "correction_reason": "measurement"} if flagged else item
        assert client.get(ROOT, params=params).json()["items"] == [expected]
        assert client.get(detail, params=params).json() == expected
        comparison = client.get(_compare_url(item), params=params).json()
        assert comparison["anchor"] == expected
        assert comparison["provenance"]["versions"][0]["correction_reason"] == expected.get("correction_reason")
        assert sum(row["flagged"] for row in comparison["coverage"]) == int(flagged)
        assert ("correction request" in comparison["explanation"]) == flagged
    assert client.get(_prior(target)).json()["study_count"] == 0


def test_review_before_import_is_required_on_every_lookup(client: TestClient, original: dict) -> None:
    target = _compare()
    _queue(original)
    assert worker.process_one()
    item, = _save(client, mission_id=original["id"])
    url = f"{ROOT}/{item['id']}"
    assert client.get(url).status_code == 200
    assert client.get(_compare_url(item)).json()["provenance"]["declared_at"] == scalar(
        "SELECT frozen_at FROM research_experiments WHERE id=?", _id(original),
    )
    # Simulate an inconsistent restore with a receipt from before the review.
    with db.get_db_immediate() as conn:
        conn.execute("DROP TRIGGER research_finding_imports_deny_UPDATE")
        conn.execute("UPDATE research_finding_imports SET created_at=?", (item["measured_at"],))
    for params in ({}, {"as_of": item["measured_at"]}):
        assert client.get(url, params=params).status_code == 404
        assert client.get(_compare_url(item), params=params).status_code == 404
        assert client.get(ROOT, params=params).json()["items"] == []
    assert client.get(_prior(target)).json()["study_count"] == 0
    preview = client.get(PREVIEW, params={"mission_id": original["id"]}).json()
    assert preview["unavailable"] == 1 and not preview["items"]
    assert retrieval.rebuild()["indexed"] == 0


def test_another_review_does_not_resolve_a_measurement_correction(client: TestClient, original: dict) -> None:
    first, = _save(client)
    assert client.post(f"{ROOT}/{first['id']}/correction", json={"reason": "measurement"}).status_code == 200
    _queue(original)
    assert worker.process_one()
    latest, = _save(client)
    assert latest["evidence_ids"] == first["evidence_ids"]
    with db.get_db() as conn:
        assert retrieval.has_correction(conn, latest["experiment_id"])
    target = _compare()
    assert client.get(_prior(target)).json()["study_count"] == 0
    # The flag remains attributed to the exact original version.
    versions = client.get(_compare_url(latest)).json()["provenance"]["versions"]
    assert [v["correction_reason"] for v in versions] == ["measurement", None]


def test_distinct_review_versions_can_share_the_same_clock_tick(
    client: TestClient, original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import policy

    at = policy.now()
    monkeypatch.setattr(policy, "now", lambda: at)
    old, = _save(client)
    _queue(original)
    queued, = _save(client)
    assert queued["review_state"] == "queued"
    versions = client.get(_compare_url(queued)).json()["provenance"]["versions"]
    assert [v["id"] for v in versions] == [old["id"], queued["id"]]
    assert {v["saved_at"] for v in versions} == {at}
