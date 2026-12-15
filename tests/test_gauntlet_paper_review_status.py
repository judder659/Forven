"""One status read should identify an actual pending paper request, never its contents."""

from __future__ import annotations

import json

import pytest

from forven import db
from forven.gauntlet.status import get_strategy_gauntlet_status
from tests.test_gauntlet_workflow_status import _create_strategy


@pytest.mark.parametrize("state", ["pending_approval", "pending"])
def test_status_names_only_current_pending_paper_request(forven_db: object, state: str) -> None:
    sid = _create_strategy()
    args = dict(approval_type="strategy_promotion_approval", target_type="strategy",
                target_id=sid, requested_status="paper", status=state)
    db.insert_approval(**{**args, "target_id": "other"})
    db.insert_approval(**{**args, "requested_status": "live_graduated"})
    db.insert_approval(**{**args, "status": "approved"})
    db.insert_approval(**{**args, "approval_type": "deploy_strategy"})
    assert get_strategy_gauntlet_status(sid)["pending_paper_approval_id"] is None

    aid = db.insert_approval(**args, payload={"private": "approval details"})
    response = get_strategy_gauntlet_status(sid)
    assert response["pending_paper_approval_id"] == aid
    assert not response["ready_for_paper"]
    assert response["promotion_reason_code"] == "operator_promotion_approval_required"
    assert "approval details" not in json.dumps(response, allow_nan=False)
    with db.get_db() as conn:
        conn.execute("UPDATE approvals SET status='denied' WHERE id=?", (aid,))
    assert get_strategy_gauntlet_status(sid)["pending_paper_approval_id"] is None


def test_post_promotion_status_does_not_revive_an_old_queue(forven_db: object) -> None:
    sid = _create_strategy()
    db.insert_approval("strategy_promotion_approval", target_id=sid, requested_status="paper")
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='paper', status='paper' WHERE id=?", (sid,))
    assert get_strategy_gauntlet_status(sid)["pending_paper_approval_id"] is None
