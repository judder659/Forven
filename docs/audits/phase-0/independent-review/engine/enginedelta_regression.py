"""P0-03/F13. An identical replay requires sound evidence on both sides."""
import json
import socket
from typing import Any, NoReturn

import pytest

from forven import api_core, data_provenance, db
from forven.portfolio import engine_replay, engine_review, pool_access
from tests.test_live_engine_review import pool as pool


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Unexpected network call")

    for attr in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, attr, deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)


def _damage(rid: str, field: str) -> None:
    with db.get_db() as conn:
        report = conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (rid,)).fetchone()
        cfg = json.loads(report["config_json"])
        if field == "fingerprint":
            assert data_provenance.data_artifact_status(cfg, "ETH", "1h") == "current"
            cfg["data_fingerprint"] = "000000000000"
            assert data_provenance.data_artifact_status(cfg, "ETH", "1h") == "conflicting"
        elif field == "leverage":
            cfg["leverage"] = cfg["execution_contract"]["leverage"] + 1
        elif field == "pin":
            cfg["data_identity"] = {"symbol": "ETH", "timeframe": "1h", "as_of": "2023-01-01T00:00:00Z"}
        else:
            cfg["data_identity"] = {"symbol": "BTC", "timeframe": "1h"}
        conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id=?", (json.dumps(cfg), rid))


@pytest.mark.parametrize("side", ["baseline", "fresh"])
@pytest.mark.parametrize("field", ["fingerprint", "leverage", "market", "pin"])
def test_conflicting_evidence_cannot_renew(
    pool: list[str], monkeypatch: pytest.MonkeyPatch, side: str, field: str,
) -> None:
    sid, good = pool
    submit = api_core.post_backtest_submit  # Synthetic recorder from the pool fixture.
    if side == "baseline":
        _damage(sid + "-baseline", field)

    def fake_submit(body: Any, *, live_replay: bool) -> dict[str, Any]:
        response = submit(body, live_replay=live_replay)
        if side == "fresh" and body.strategy_id == sid:
            _damage(response["result_id"], field)
        return response

    monkeypatch.setattr(api_core, "post_backtest_submit", fake_submit)
    before = db.kv_get(pool_access.APPROVALS)
    engine_replay.run_pass()
    view = engine_review.overview()
    states = {i["strategy_id"]: i["status"] for i in view["items"]}
    assert states[good] == "matched"
    renewed = engine_review.approve(view["review_id"], engine_review.CONFIRM)
    after = db.kv_get(pool_access.APPROVALS)
    assert after[good] != before[good]
    assert (states[sid], renewed, after[sid] == before[sid]) == ("held", 1, True)


def test_newly_overlapping_cutoff_invalidates_approval(
    pool: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import research_contract

    settings = {"enabled": True, "roll": "manual", "cutoff": "2025-01-02"}
    monkeypatch.setattr(research_contract, "get_effective_research_settings",
                        lambda: {"research_holdout": settings})
    before = db.kv_get(pool_access.APPROVALS)
    assert engine_replay.run_pass() == 2
    token = engine_review.overview()["review_id"]
    assert token
    settings["cutoff"] = "2025-01-01"  # Exactly the synthetic report's end.
    with db.get_db() as conn, pytest.raises(ValueError, match="held-back"):
        engine_review.replay_request(conn, pool[0])
    unchanged_token = engine_review.overview()["review_id"] == token
    try:
        renewed = engine_review.approve(token, engine_review.CONFIRM)
    except ValueError:
        renewed = 0
    assert (unchanged_token, renewed, db.kv_get(pool_access.APPROVALS) == before) == (False, 0, True)
