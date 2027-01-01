"""Duplicate reports increase demand without invalidating matching research receipts."""

import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from forven import db
from forven.hypotheses import _save_gap
from forven.research_missions import gap_investigation as planner
from forven.research_missions import gap_resolution as gaps

pytestmark = pytest.mark.usefixtures("forven_db")

_FIRST_REPORT = "2026-12-30T12:00:00+00:00"
_REPEAT_REPORT = "2026-12-30T12:03:00+00:00"


def _report(
    conn: sqlite3.Connection,
    at: str,
    *,
    fields: tuple[str, ...] = ("funding_rate",),
    rationale: str | None = None,
    priority: float = 1,
) -> dict:
    return _save_gap(
        conn,
        "Verify original exchange funding",
        "data_audit",
        "Historical funding source",
        list(fields),
        rationale,
        priority,
        at,
    )


@pytest.mark.parametrize("status", ["operator", "resolved"])
def test_repeat_preserves_completed_gap_investigation(status: str) -> None:
    with db.get_db() as conn:
        first = _report(conn, _FIRST_REPORT)
        gap_id = first["id"]
        state = {"version": first["updated_at"], "plan_version": first["updated_at"]}
        sources = []
        if status == "resolved":
            sources = ["workspace:research/funding.md"]
            state.update(source=sources[0], child_id="accepted-review", decision_id=7)
        state["plan"] = {"sources": sources, "reason": "Completed investigation."}
        state = gaps.changed(state, status, "Completed investigation.", 86400)
        gaps.save(conn, gap_id, state)

        repeat = _report(conn, _REPEAT_REPORT, priority=5)

        assert repeat["id"] == gap_id
        assert repeat["request_count"] == 2
        assert repeat["priority_score"] == 5
        # Even with a future next-check time, a changed revision would make this
        # due immediately and discard the plan or reopen the completed review.
        assert not gaps.due(conn, {})
        assert not planner.select_batch(conn)
        page = gaps.listing(conn, status=status)
        assert page["total"] == 1
        assert page["items"][0]["id"] == gap_id
        assert gaps.get(conn, gap_id) == state


def test_repeat_keeps_running_planner_receipt_current() -> None:
    with db.get_db() as conn:
        first = _report(conn, _FIRST_REPORT)
        gap_id = first["id"]
        task_id = 41
        conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
            (planner.QUEUE, json.dumps({"task_id": task_id, "ids": [gap_id]}), _FIRST_REPORT),
        )
        gaps.save(
            conn,
            gap_id,
            gaps.changed(
                {"version": first["updated_at"], "plan_task_id": task_id},
                "investigating",
                "Brain is evaluating alternative evidence sources.",
                86400,
            ),
        )

        _report(conn, _REPEAT_REPORT)

        plans = {gap_id: {"sources": [], "reason": "No verified alternate source."}}
        assert planner.apply(conn, task_id, plans, "fixture-model") == 1
        assert gaps.get(conn, gap_id)["status"] == "operator"


def test_added_scope_and_first_rationale_still_get_a_fresh_revision() -> None:
    with db.get_db() as conn:
        first = _report(conn, _FIRST_REPORT)
        clarified = _report(conn, _REPEAT_REPORT, rationale="Confirm publication timing.")
        broader = _report(conn, _REPEAT_REPORT, fields=("funding_rate", "publication_time"))

        assert first["updated_at"] == _FIRST_REPORT
        assert clarified["id"] == first["id"]
        assert clarified["why_it_matters"] == "Confirm publication timing."
        assert clarified["updated_at"] == _REPEAT_REPORT
        assert broader["id"] != first["id"]
        assert broader["request_count"] == 1


def test_repeat_preserves_operator_source_and_does_not_restore_old_revision() -> None:
    with db.get_db() as conn:
        first = _report(conn, _FIRST_REPORT)
        gap_id = first["id"]
        source = "workspace:research/funding.md"
        gaps.supply(conn, gap_id, source, first["updated_at"])
        override = gaps.get(conn, gap_id)

        later = datetime.fromisoformat(override["version"]) + timedelta(minutes=3)
        repeat = _report(conn, later.isoformat())

        assert repeat["updated_at"] == override["version"]
        assert gaps.get(conn, gap_id)["override"] == source
        with pytest.raises(ValueError, match="This gap changed"):
            gaps.supply(conn, gap_id, "workspace:research/funding-older.md", first["updated_at"])
