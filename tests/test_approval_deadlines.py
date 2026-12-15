"""Approval claims, including old installations running without a scheduler."""

from __future__ import annotations

import pytest

from forven.db import (
    ApprovalTransitionConflict,
    get_approval,
    get_db,
    insert_approval,
    list_approvals,
    update_approval,
)


@pytest.mark.parametrize("expires_at", ["2001-01-01T00:00:00Z", "invalid"])
def test_expired_or_invalid_deadline_cannot_be_claimed(forven_db, expires_at: str) -> None:
    request = insert_approval("code_change", expires_at=expires_at)
    with pytest.raises(ApprovalTransitionConflict, match="expired"):
        update_approval(request, status="approved", require_unexpired=True)
    assert get_approval(request)["status"] == "pending_approval"


@pytest.mark.parametrize("expires_at", [None, "", "2099-01-01T00:00:00Z"])
def test_legacy_and_open_requests_can_be_claimed(forven_db, expires_at: str | None) -> None:
    request = insert_approval("code_change", expires_at=expires_at)
    assert update_approval(request, status="approved", require_unexpired=True)["status"] == "approved"


def test_tied_approval_pages_are_stable_newest_first(forven_db) -> None:
    ids = [insert_approval("code_change") for _ in range(3)]
    with get_db() as conn:
        conn.execute("UPDATE approvals SET created_at='2020-01-01'")
    assert [list_approvals(limit=1, offset=i)[0]["id"] for i in range(3)] == ids[::-1]


@pytest.mark.parametrize("action", ["approve", "deny", "handoff", "revise", "user_complete"])
@pytest.mark.parametrize("expired", [True, False])
def test_decisions_cannot_overwrite_elapsed_or_closed_requests(
    forven_db, action: str, expired: bool
) -> None:
    from fastapi import HTTPException

    from forven.control_plane import approvals
    from forven.control_plane.models import ApprovalDecisionBody, ApprovalHandoffBody

    approval_id = insert_approval(
        "code_change",
        status="pending_approval" if expired else "denied",
        expires_at="2001-01-01T00:00:00Z" if expired else None,
        owner="brain",
    )
    handler = getattr(approvals, f"post_{action}_approval")
    body = ApprovalHandoffBody(to_owner="ceo") if action == "handoff" else ApprovalDecisionBody()
    with pytest.raises(HTTPException) as conflict:
        handler(approval_id, body)
    assert conflict.value.status_code == 409
    assert "Refresh decisions" in conflict.value.detail
    row = get_approval(approval_id)
    assert row["status"] == ("expired" if expired else "denied")
    assert row["owner"] == "brain"
    assert row["decision"] is None


def test_manual_task_completion_cannot_mark_a_live_decision_approved(forven_db) -> None:
    from fastapi import HTTPException

    from forven.control_plane.approvals import post_user_complete_approval
    from forven.control_plane.models import ApprovalDecisionBody

    request = insert_approval("strategy_promotion_approval", requested_status="live_graduated")
    with pytest.raises(HTTPException) as conflict:
        post_user_complete_approval(request, ApprovalDecisionBody())
    assert conflict.value.status_code == 409
    assert get_approval(request)["status"] == "pending_approval"
