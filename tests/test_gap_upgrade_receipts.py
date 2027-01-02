"""Compatibility for persisted gap assignments from before snapshot receipts."""

import json
from pathlib import Path

import pandas as pd
import pytest

from forven import db, runtime_worker
from forven.agent_context import Claim, current_claim
from forven.agents.tools_core import _tool_inspect_gap_evidence
from forven.research_missions import brain_feedback as feedback, gap_resolution as gaps, mission_evidence
from forven.workspace import write_workspace
from tests.test_brain_missions import _gap_row
from tests.test_brain_missions import seeded_env as seeded_env
from tests.test_gap_investigation import feed as feed

pytestmark = pytest.mark.usefixtures("seeded_env")


def _launch(gap: dict) -> tuple[dict, dict, dict]:
    runtime_worker._process_data_gaps()
    state = db.kv_get(gaps.key(gap["id"]))
    assert state["status"] == "reviewing", state
    with db.get_db() as conn:
        request = feedback.parent(conn, state["child_id"])
    proof = db.kv_get(feedback.gap_receipt_key(state["child_id"]))
    assert request["gap_receipt_version"] == 1
    return state, request, proof


def _previous_shape(gap: dict, state: dict, request: dict, *, legacy_title: bool) -> None:
    """Persist the previous dispatcher shape without rewinding any claim or scope."""
    mid = state["child_id"]
    request.pop("gap_receipt_version")
    state.pop("review_sources")
    with db.get_db_immediate() as conn:
        task = json.loads(conn.execute("SELECT input_data FROM agent_tasks WHERE id=?", (state["task_id"],)).fetchone()[0])
        task["evidence_request"] = request
        conn.execute("UPDATE agent_tasks SET input_data=? WHERE id=?", (json.dumps(task), state["task_id"]))
        conn.execute("UPDATE kv SET value=? WHERE key=?", (json.dumps(request), feedback.parent_key(mid)))
        conn.execute("DELETE FROM kv WHERE key=?", (feedback.gap_receipt_key(mid),))
        if legacy_title:
            title = " ".join(f"Verify {gap['id']} · {gap['title']}"[:160].split())
            conn.execute("UPDATE brain_research_missions SET title=? WHERE id=?", (title, mid))
        gaps.save(conn, gap["id"], state)


@pytest.mark.parametrize("receipt", ["legacy", "versioned_missing", "unversioned_new_title", "versioned_corrupt"])
def test_old_completed_read_survives_but_new_missing_or_corrupt_receipts_do_not(receipt: str) -> None:
    write_workspace("controls.md", "Matching dated control observations.")
    gap = _gap_row("Controls\nSource: workspace:controls.md")
    state, request, proof = _launch(gap)
    mid, tid = state["child_id"], state["task_id"]
    if receipt in {"legacy", "unversioned_new_title"}:
        _previous_shape(gap, state, request, legacy_title=receipt == "legacy")
    elif receipt == "versioned_missing":
        with db.get_db_immediate() as conn:
            conn.execute("DELETE FROM kv WHERE key=?", (feedback.gap_receipt_key(mid),))
    else:
        db.kv_set(feedback.gap_receipt_key(mid), {**proof, "evidence": "Different observations."})
    with db.get_db_immediate() as conn:
        task = conn.execute("SELECT display_id,agent_id FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        conn.execute("UPDATE agent_tasks SET status='done' WHERE id=?", (tid,))
        conn.execute("UPDATE brain_research_missions SET state='completed' WHERE id=?", (mid,))
    db.log_tool_call(task[0], task[1], "inspect_gap_evidence", {"gap_id": gap["id"]},
                     json.dumps({"gap_id": gap["id"], **proof}), 1)
    with db.get_db() as conn:
        packet = {"mission_id": mid}
        assert feedback.current_parent(conn, mid, request)
        feedback.add_request(conn, packet, request, tid)
    assert packet["read_receipts"][0]["primary"] is (receipt == "legacy")
    assert "primary_evidence" not in packet


@pytest.mark.parametrize("legacy", [True, False])
def test_queued_legacy_alignment_recomputes_only_its_exact_old_fingerprint(feed: Path, legacy: bool) -> None:
    gap = _gap_row("Funding from 2025-01-01 through 2025-01-01", ["funding_rate"])
    source = "aligned:funding:DOT/USDT@4h"
    version = gap["updated_at"]
    db.kv_set(gaps.key(gap["id"]), gaps.changed(
        {"version": version, "plan_version": version, "plan": {"sources": [source], "reason": "Read original funding."}},
        "pending", "Verify the closed target bars.", 0,
    ))
    state, request, proof = _launch(gap)
    # The R12 market projection did not include the additional diagnostics.
    diagnostic_fields = {
        "first_bar_open", "last_bar_open", "matched_bars", "unmatched_bars", "null_counts",
        "future_observations", "availability_delay_seconds", "allowed_age_seconds",
    }
    evidence = proof["evidence"]
    old_proof = mission_evidence.gap_proof(source, {
        **evidence, "markets": [{k: v for k, v in row.items() if k not in diagnostic_fields}
                                for row in evidence["markets"]],
    })
    assert old_proof["fingerprint"] != proof["fingerprint"]
    state["fingerprint"] = request["gap_fingerprint"] = old_proof["fingerprint"]
    state["seen"] = [old_proof["fingerprint"]]
    if legacy:
        _previous_shape(gap, state, request, legacy_title=True)
    else:
        # A new request missing its receipt must not take the legacy path.
        _previous_shape(gap, state, request, legacy_title=False)
    task, = db.claim_pending_agent_tasks("quant-researcher")
    token = current_claim.set(Claim(task["id"], "quant-researcher", task["started_at"]))
    try:
        read = json.loads(_tool_inspect_gap_evidence(gap["id"]))
        if legacy:
            assert read == {"gap_id": gap["id"], **old_proof}
        else:
            assert "blocked" in read
        assert "blocked" in json.loads(_tool_inspect_gap_evidence("GAP-different"))
        frame = pd.read_parquet(feed)
        frame["funding_rate"] += 0.1
        frame.to_parquet(feed)
        assert "blocked" in json.loads(_tool_inspect_gap_evidence(gap["id"]))
    finally:
        current_claim.reset(token)
