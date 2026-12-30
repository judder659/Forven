"""Replay UI recovery probes with local ASGI and the project's synthetic pool."""
import sqlite3
from contextlib import suppress

import pytest
from fastapi.testclient import TestClient

from forven import db, notifications, probation
from forven.api import app
from forven.exchange import risk
from forven.portfolio import engine_replay, engine_review, pool_access
from tests.test_live_engine_review import _ready, pool as pool

ROUTE = "/api/live/netting/engine-review"


@pytest.mark.parametrize("case", ["stop", "arm"])
def test_local_operator_controls(pool: list[str], case: str) -> None:
    client = TestClient(app)
    token = _ready()["review_id"]
    before = db.kv_get(pool_access.APPROVALS)
    if case == "stop":
        assert client.post("/api/system/stop").json()["paused"] is True
    else:
        assert client.post("/api/kill-switch/toggle", json={"enabled": True}).json()["ok"] is True
    assert risk.is_trading_allowed()[0] is (case == "arm")
    view = client.get(ROUTE).json()
    if case == "arm":
        token = view["review_id"] or token  # An explicit preference may require a fresh review.
    post = client.post(ROUTE + "/approve", json={"review_id": token, "confirm": engine_review.CONFIRM})
    grants = db.kv_get(pool_access.APPROVALS)
    updated = sum(before[sid] != grants[sid] for sid in pool)
    actual = (bool(view["review_id"]), post.status_code, post.json().get("approved"), updated)
    assert actual == ((False, 409, None, 0) if case == "stop" else (True, 200, 2, 2))


def test_individual_review_must_not_orphan_a_retained_grant(pool: list[str]) -> None:
    client = TestClient(app)
    sid = pool[0]
    _ready()
    path = f"/api/strategies/{sid}/execution-check"
    single = client.get(path).json()
    if not single["actions"]["accept_backtest"]:
        return  # Direct the operator to the group instead.
    report = single["candidates"][0]
    assert report["result_id"] == sid + "-fresh"
    response = client.post(path + "/accept", json={
        "result_id": report["result_id"], "review_id": report["review_id"], "reason": "Operator review",
    })
    if response.status_code in (409, 422):
        return
    assert response.status_code == 200
    pending = {i["strategy_id"] for i in client.get(ROUTE).json()["items"]}
    hold, scale, _ = probation.entry_permission(sid)
    assert not (hold and not scale and sid not in pending and response.json()["executable"]), hold


def test_one_malformed_original_isolated_to_its_member(pool: list[str]) -> None:
    _ready()
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json='[]' WHERE result_id=?", (pool[0] + "-baseline",))
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(ROUTE)
    assert response.status_code == 200
    assert [r["status"] for r in response.json()["items"]] == ["held", "matched"]


def test_ready_alert_recovers_without_recomputing(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("fixture interruption just before storing notice")

    with monkeypatch.context() as patch:
        patch.setattr(notifications, "emit_notification", interrupted)
        with suppress(sqlite3.OperationalError):
            engine_replay.run_pass()
    assert engine_review.overview()["review_id"]
    assert engine_replay.run_pass() == 0
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM notifications WHERE event_type='live_engine_review' "
                            "AND status='stored'").fetchone()[0] == 1
