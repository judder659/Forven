"""Recovery across gap discovery, mission completion and Brain decisions."""

from __future__ import annotations

import json

import pytest

from forven import db, runtime_worker
from forven.research_missions import brain_feedback as feedback
from forven.research_missions import brain_missions as missions
from forven.research_missions import gap_resolution as gaps
from forven.workspace import write_workspace
from tests.test_brain_missions import _blocked_mission, _gap_row, _review_for_brain
from tests.test_brain_missions import seeded_env as seeded_env

pytestmark = pytest.mark.usefixtures("seeded_env")


@pytest.mark.parametrize("status", ["pending", "running", "done"])
def test_gap_and_revisit_do_not_duplicate_a_specialist(status: str) -> None:
    mid = _blocked_mission("Missing observations.")
    source = "workspace:initial.md" if status == "done" else "workspace:matched-sample.md"
    gid = _gap_row(source)["id"]
    with db.get_db_immediate() as conn:
        tid = conn.execute("SELECT task_id FROM brain_research_missions WHERE id=?", (mid,)).fetchone()[0]
        # An earlier version could have resumed a checkpoint on a closed mission.
        conn.execute("UPDATE agent_tasks SET status=? WHERE id=?", (status, tid))
    db.kv_set("brain:mission_gaps:" + mid, {gid: {"task_id": tid}})
    runtime_worker._dispatch_evidence()
    runtime_worker._process_data_gaps()
    saved = db.kv_get(gaps.key(gid))
    assert not saved.get("child_id")
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 1
    if status == "done":
        # A different tool reading the same material is not new evidence.
        write_workspace("initial.md", "Additional observations from an independent period.")
        db.kv_set(gaps.key(gid), {**saved, "next": 0})
        runtime_worker._process_data_gaps()
        assert db.kv_get(gaps.key(gid))["status"] == "reviewing"


def test_exhausted_decision_releases_other_reviews_without_replay() -> None:
    first = _gap_row("workspace:matched-sample.md")["id"]
    runtime_worker._process_data_gaps()
    saved = db.kv_get(gaps.key(first))
    mid = saved["child_id"]
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agent_tasks SET status='done',completed_at=datetime('now'),output_data=? WHERE id=?",
            (json.dumps({"response": "Verdict: inconclusive\nMissing coverage."}), saved["task_id"]),
        )
        assert missions.sync_missions(conn) == 1
        claim = missions.claim_skeptic_review(conn, mid)
        assert claim
        missions.record_skeptic_review(
            conn, mid, claim=claim[1], model="synthetic", status="concern",
            notes="Insufficient evidence about costs.",
        )
    runtime_worker._enqueue_skeptic_feedback()
    decision = db.kv_get(feedback.key(mid))["task_id"]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE tasks SET status='failed' WHERE id=?", (decision,))
    db.kv_set(gaps.key(first), {**saved, "next": 0})
    second = _gap_row("workspace:regimes.md")["id"]
    runtime_worker._process_data_gaps()
    held = db.kv_get(gaps.key(first))
    assert held["status"] == "operator" and held["stopped"]
    assert db.kv_get(gaps.key(second))["status"] == "reviewing"
    runtime_worker._enqueue_skeptic_feedback()
    with db.get_db() as conn:
        assert [tuple(r) for r in conn.execute("SELECT id,status FROM tasks WHERE type='brain_invoke'")] == [
            (decision, "failed")
        ]


@pytest.mark.parametrize("status", ["reviewing", "collecting"])
def test_incomplete_receipts_yield_the_slot_without_replaying_work(status: str) -> None:
    first = _gap_row("workspace:matched-sample.md")["id"]
    db.kv_set(gaps.key(first), {"status": status})
    second = _gap_row("workspace:regimes.md")["id"]
    runtime_worker._process_data_gaps()
    saved = db.kv_get(gaps.key(first))
    assert saved["status"] == "operator"
    if status == "reviewing":
        assert saved["stopped"]
    else:
        assert saved["attempts"] == gaps.MAX_JOBS
    assert db.kv_get(gaps.key(second))["status"] == "reviewing"
    with db.get_db() as conn:
        assert not gaps.busy(conn, "collecting")
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 1


def test_removed_gap_receipt_does_not_reserve_the_only_slot() -> None:
    first = _gap_row("workspace:matched-sample.md")["id"]
    runtime_worker._process_data_gaps()
    saved = db.kv_get(gaps.key(first))
    with db.get_db_immediate() as conn:
        missions.cancel_mission(conn, saved["child_id"])
        conn.execute("DELETE FROM data_gaps WHERE id=?", (first,))
    second = _gap_row("workspace:regimes.md")["id"]
    runtime_worker._process_data_gaps()
    assert db.kv_get(gaps.key(first)) == saved
    assert db.kv_get(gaps.key(second))["status"] == "reviewing"


def test_incomplete_gap_parent_holds_only_its_own_brain_review() -> None:
    healthy = _review_for_brain()
    bad = _review_for_brain(title="Broken link", target_symbol="SOL/USDT")
    db.kv_set(feedback.parent_key(bad), {
        "mission_id": "GAP-abc", "root_id": "GAP-abc", "round": 1, "revisit": True,
        "decision_id": None, "gap_id": "GAP-abc",
        "answer": {"next_step": "Inspect report.", "evidence_source": "workspace:initial.md"},
    })
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE brain_mission_memory SET updated_at='2099-01-01' WHERE mission_id=?", (bad,))
        assert feedback.candidate(conn)[0] == healthy
        assert feedback.parent(conn, bad)["unreadable"]


@pytest.mark.parametrize("status", ["OPEN", "CLOSED"])
def test_ledger_excludes_marks_and_realized_pnl_after_the_request_cutoff(status: str) -> None:
    with db.get_db_immediate() as conn:
        for book in ("paper", "live"):
            stamp = "2025-01-07T00:00:00.500001Z" if book == "live" else "2025-01-06T20:00:00.500001-04:00"
            signal = json.dumps({"funding_usd": 0, "mark_timestamp": stamp})
            conn.execute(
                """INSERT INTO trades(id,strategy,asset,direction,status,execution_type,signal_data,
                                     opened_at,closed_at,pnl_pct,pnl_usd,fees_pct)
                   VALUES(?,?,'BTC','long',?,?,?,'2025-01-01',?,25,100,0.5)""",
                (book, f"synthetic-{book}", status, book, signal, stamp if status == "CLOSED" else None),
            )
        with pytest.raises(ValueError, match="2 live/paper ledger rows"):
            gaps.ledger_coverage(conn, "2025-01-07T00:00:00.500000Z")
        cutoff = "2025-01-07T00:00:00.500001+00:00"
        assert gaps.ledger_coverage(conn, cutoff)["through"] == cutoff
        if status == "CLOSED":
            assert gaps.ledger_coverage(conn, "2025-01-21T00:00:00.500001Z")["days"] == 14
            with pytest.raises(ValueError, match="0 live/paper ledger rows"):
                gaps.ledger_coverage(conn, "2025-01-21T00:00:00.500002Z")
        else:
            conn.execute("UPDATE trades SET opened_at='2025-01-07T00:00:00.500002Z'")
            with pytest.raises(ValueError, match="0 live/paper ledger rows"):
                gaps.ledger_coverage(conn, cutoff)


def test_operator_cannot_overwrite_a_newer_source_from_an_old_tab() -> None:
    gid = _gap_row("Missing control observations")["id"]
    with db.get_db_immediate() as conn:
        before = gaps.listing(conn)["items"][0]["updated_at"]
        gaps.supply(conn, gid, "workspace:initial.md", before)
    with db.get_db_immediate() as conn:
        with pytest.raises(ValueError, match="Refresh the queue"):
            gaps.supply(conn, gid, "workspace:regimes.md", before)
        item = gaps.listing(conn)["items"][0]
        assert item["source"] == "workspace:initial.md"
        assert item["updated_at"] != before


def test_parallel_gap_assignments_obey_shared_limits_and_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.agents import tools_core
    from forven.research_missions import mission_evidence

    monkeypatch.setattr(tools_core, "gap_sample", lambda conn, row, source, agent:
                        mission_evidence.gap_proof(source, {"bars": 6}))
    gids = [_gap_row(f"series:ohlcv:{s}/USDT@4h")["id"] for s in ("BTC", "SOL", "ETH")]
    runtime_worker._process_data_gaps()
    assert all(db.kv_get(gaps.key(gid))["status"] == "reviewing" for gid in gids)
    with db.get_db() as conn:
        assert missions.active_summary(conn)["active"] == missions.MAX_CONCURRENT_ACTIVE
        assert gaps._review_hold(conn, ["aligned:funding:DOT/USDT,BTC/USDT@4h"], {}, 4)
        assert not gaps._review_hold(conn, ["aligned:funding:DOT/USDT,BTC/USDT@1h"], {}, 4)
    fourth = _gap_row("series:ohlcv:AVAX/USDT@4h")["id"]
    runtime_worker._process_data_gaps()
    assert db.kv_get(gaps.key(fourth))["status"] == "waiting"
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 3


@pytest.mark.parametrize("legacy", [False, True])
def test_standalone_gap_rechecks_remaining_sources_once(legacy: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from forven import reporter
    from forven.agents import runner, tools_brain
    from tests.test_brain_missions import _decision

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    monkeypatch.setattr(missions, "SKEPTIC_SETTLE_SECONDS", 0)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda _: True)
    monkeypatch.setattr(runner, "append_workspace", lambda *a: None)
    monkeypatch.setattr(reporter, "broadcast_agent_task", AsyncMock())
    gap = _gap_row("Records for the missing window")
    gid = gap["id"]
    key = gaps.key(gid)
    sources = ["workspace:initial.md", "workspace:matched-sample.md", "workspace:regimes.md"]
    plan = {"sources": sources, "reason": "Verify three local sources."}
    db.kv_set(key, gaps.changed({"version": gap["updated_at"], "plan_version": gap["updated_at"],
                                 "plan_index": 0, "plan": plan}, "pending", "Ready", 0))
    packets = []

    async def respond(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        if kwargs["agent_id"] == "quant-researcher":
            read = json.loads(await runner._execute_tool("inspect_gap_evidence", {"gap_id": gid}))
            assert read["source"] == sources[0 if not packets else 1]
            if packets:
                assert read["additional"][0]["source"] == sources[2]
            return "Verdict: inconclusive\nThe report lacks dates for the controls.", {}
        data = json.loads(messages[0]["content"])
        req = data["evidence_request"]
        assert data["primary_evidence"] == packets[-1]["primary_evidence"]
        return _decision(data["mission_id"], collect_more="no", evidence_source="unavailable",
                         gap_verdict="missing", reason=f"{req['mission_id']} and {gid} still lack dates."), {}

    async def assess(packet: dict) -> tuple[str, str, str]:
        packets.append(packet)
        assert packet["read_receipts"][0]["primary"]
        return "concern", "Only 12 paired observations. Missing dates.", "gpt-6.2-sol"

    monkeypatch.setattr(runner, "_call_with_tools", respond)
    monkeypatch.setattr(tools_brain, "_assess_skeptic_packet", assess)

    def run_review() -> dict:
        task, = db.claim_pending_agent_tasks("quant-researcher")
        assert "Your verdict evaluates the mission Hypothesis" in task["description"]
        result = asyncio.run(runner.run_agent_task(
            {"id": "quant-researcher", "model": "openai", "model_id": "gpt-6.2-sol"}, task,
        ))
        assert "lacks dates" in result.get("response", ""), result
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
        return db.kv_get(key)

    runtime_worker._process_data_gaps()
    first = run_review()
    assert first["status"] == "pending" and first["plan_remaining"] == sources[1:], first
    if legacy:
        saved = {k: v for k, v in first.items() if k not in {"plan_remaining", "review_sources"}}
        db.kv_set(key, {**saved, "status": "operator", "plan_index": 0, "source": sources[0]})
        runtime_worker._process_data_gaps()
        assert db.kv_get(key)["plan_remaining"] == sources[1:]
    runtime_worker._process_data_gaps()
    second = db.kv_get(key)
    assert second["status"] == "reviewing" and second["child_id"] != first["child_id"], second
    with db.get_db() as conn:
        link = feedback.parent(conn, second["child_id"])
        assert link["decision_id"] == first["decision_id"] and link["round"] == 2
        assert feedback.current_parent(conn, second["child_id"], link)
    final = run_review()
    assert final["status"] == "operator" and final["plan_remaining"] == [], final
    assert len(packets) == 2 and packets[1]["primary_evidence"]["additional"][0]["source"] == sources[2]
    db.kv_set(key, {**final, "next": 0})
    runtime_worker._process_data_gaps()
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 2


def test_gap_read_needs_both_matching_audit_and_intact_receipt() -> None:
    gid = _gap_row("workspace:matched-sample.md")["id"]
    runtime_worker._process_data_gaps()
    state = db.kv_get(gaps.key(gid))
    mid = state["child_id"]
    key = feedback.gap_receipt_key(mid)
    proof = db.kv_get(key)

    def packet() -> dict:
        data = {"mission_id": mid}
        with db.get_db() as conn:
            feedback.add_request(conn, data, feedback.parent(conn, mid), state["task_id"])
        return data

    assert "primary_evidence" not in packet()
    with db.get_db() as conn:
        display, agent = conn.execute("SELECT display_id,agent_id FROM agent_tasks WHERE id=?",
                                      (state["task_id"],)).fetchone()
    output = json.dumps({"gap_id": gid, **proof})
    db.log_tool_call(display, agent, "inspect_gap_evidence", {"gap_id": "GAP-other"}, output, 0)
    assert "primary_evidence" not in packet()
    db.log_tool_call(display, agent, "inspect_gap_evidence", {"gap_id": gid}, output, 0)
    verified = packet()
    assert verified["primary_evidence"] == proof
    assert verified["read_receipts"][0]["full_output_field"] == "primary_evidence"
    assert "excerpt" not in verified["read_receipts"][0]
    db.kv_set(key, {**proof, "evidence": "Changed measurements"})
    assert "primary_evidence" not in packet() and not any(r["primary"] for r in packet()["read_receipts"])
    db.kv_delete(key)
    assert "primary_evidence" not in packet()


@pytest.mark.parametrize("disposition", ["defer", "exclude"])
def test_excluded_or_already_read_leads_never_replay(disposition: str) -> None:
    gap = _gap_row("Control study")
    gid = gap["id"]
    sources = ["workspace:initial.md", "workspace:matched-sample.md", "workspace:regimes.md"]
    plan = {"sources": sources, "reason": "Check evidence."}
    key = gaps.key(gid)
    db.kv_set(key, gaps.changed({"version": gap["updated_at"], "plan_version": gap["updated_at"],
                                 "plan": plan}, "pending", "Ready", 0))
    runtime_worker._process_data_gaps()
    state = db.kv_get(key)
    with db.get_db() as conn:
        display, agent = conn.execute("SELECT display_id,agent_id FROM agent_tasks WHERE id=?",
                                      (state["task_id"],)).fetchone()
    db.log_tool_call(display, agent, "read_file", {"path": "matched-sample.md"}, "Control records.", 0)
    db.log_tool_call(display, agent, "read_file", {"path": "regimes.md"}, "Error: File missing.", 0)
    with db.kv_write_scope() as conn:
        link = feedback.parent(conn, state["child_id"])
        gaps.finish(conn, link, {"disposition": disposition, "gap_verdict": "missing", "next_step": "Check dates."}, 3)
    saved = db.kv_get(key)
    if disposition == "exclude":
        assert saved["status"] == "operator" and saved["stopped"] and not saved.get("plan_remaining")
    else:
        assert saved["status"] == "pending" and saved["plan_remaining"] == sources[2:]


def test_deferred_plan_retains_priority_when_review_slots_were_full() -> None:
    first = _gap_row("workspace:regimes.md")
    with db.kv_write_scope() as conn:
        gaps.save(conn, first["id"], gaps.changed(
            {"version": first["updated_at"], "plan_remaining": ["workspace:regimes.md"]},
            "waiting", "Waiting for an available gap review slot.", 0,
        ))
    second = _gap_row("workspace:initial.md")
    with db.kv_write_scope() as conn:
        gaps.save(conn, second["id"], gaps.changed(
            {"version": second["updated_at"]}, "pending", "Waiting for the first read.", -300,
        ))
        assert [row["id"] for row in gaps.due(conn, {})] == [first["id"], second["id"]]
