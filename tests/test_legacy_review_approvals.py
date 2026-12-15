"""Retired review decisions never authorize deployment or resume historical execution tasks."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from forven import db
from tests.test_control_plane_approvals import _insert_blocked_agent_task


@pytest.mark.parametrize(("kind", "requested", "payload"), [
    ("deploy_strategy", "live_graduated", {}),
    ("strategy_promotion_approval", "review", {}),
    ("strategy_promotion_approval", " CEO_REVIEW ", {}),
    ("strategy_promotion_approval", None, {"requested_status": "ceoreview"}),
    ("strategy_promotion_approval", None, {"recommended_target_stage": "ceo-review"}),
])
@pytest.mark.parametrize("action", ["approve", "user-complete"])
def test_historical_deployment_cannot_be_replayed_from_an_approval(
    forven_db: Path, kind: str, requested: str | None, payload: dict, action: str,
) -> None:
    from forven.api import app

    _insert_blocked_agent_task(101, "AT0101")
    with db.get_db() as conn:
        conn.execute("""
            INSERT INTO strategies(id, name, type, symbol, timeframe, params, stage, status, owner)
            VALUES ('S00042', 'Pending review', 'rsi_momentum', 'BTC/USDT', '1h', '{}', 'paper', 'paper', 'risk-manager')
        """)
    request = db.insert_approval(
        kind, target_id="S00042", requested_status=requested,
        payload={**payload, "task_id": 101, "strategy_id": "S00042"},
    )
    before = db.get_approval(request)
    client = TestClient(app, raise_server_exceptions=False)
    try:
        response = client.post(f"/api/approvals/{request}/{action}", json={})
    finally:
        client.close()
    assert response.status_code == 409, response.text
    assert response.json()["detail"]
    assert db.get_approval(request) == before
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=101").fetchone()[0] == "blocked"
        assert conn.execute("SELECT stage FROM strategies WHERE id='S00042'").fetchone()[0] == "paper"
