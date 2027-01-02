"""Disposable settings experiments use the scheduler but never run a real model."""

from __future__ import annotations

import asyncio
import json
import math
import subprocess
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from forven import db
from forven.research_missions import declarations, repository as repo
from forven.research_missions import settings_study as study
from forven.research_missions import settings_study_replay as replay
from forven.research_missions.models import Blocked, SettingsStudy
from forven.work_budget import WorkDeadlineExceeded, work_budget

AS_OF = "2026-12-30T00:00:00+00:00"


def _forbid(*args: Any, **kwargs: Any) -> None:
    pytest.fail("Unexpected access outside the disposable study.")


def _counts() -> tuple[int, ...]:
    with db.get_db() as conn:
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in (
            "agent_tasks", "agent_model_calls", "strategies", "backtest_results", "backtest_runs",
        ))


@pytest.mark.parametrize("index", range(4))
@pytest.mark.parametrize("limit", [2, 4])
def test_replay_matches_headless_worker_claims_and_scan_times(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, index: int, limit: int,
) -> None:
    """Drive the actual dispatcher independently. Substitute only the timed task body."""
    from forven import runtime_worker as worker, strategy_creation as scheduler
    from forven.agent_claims import start_claim
    from forven.api_core import put_settings_section
    from forven.system_pause import set_system_mode

    monkeypatch.setattr("socket.socket.connect", _forbid)
    monkeypatch.setattr(worker, "_AGENT_TASK_COMPLETION_GRACE_SECONDS", 0)
    monkeypatch.setattr(worker, "_agent_claim_lock", None)
    monkeypatch.setattr(worker, "_agent_claim_cursor", 0)
    monkeypatch.setattr(worker, "_active_agent_tasks", set())
    monkeypatch.setattr(worker, "_mission_handlers", None)
    identity = scheduler.CREATION_AGENT_ID
    with db.get_db_immediate() as conn:
        conn.execute("INSERT OR IGNORE INTO agents(id,name,role,enabled) VALUES(?,?,?,1)",
                     (identity, "Strategy Developer", identity))
    set_system_mode("auto")
    put_settings_section("research", {"research_settings": {
        "strategy_creation_max_in_flight": limit, "strategy_creation_daily_budget": 12, "outside_idea_share_pct": 0,
    }})
    tape = replay.workload(index)
    admissions: list[int] = []
    starts: list[int] = []
    ids: list[int] = []
    active: dict[int, asyncio.Event] = {}
    started = asyncio.Event()
    minute = 0

    async def synthetic_task(agent: dict, task: dict) -> dict:
        assert agent["id"] == identity and task["id"] == ids[len(starts)]
        with db.get_db_immediate() as conn:
            claim = start_claim(conn, identity, task, pending_handoff=False)
        end = minute + tape["queue"][len(starts)]["minutes"]
        starts.append(minute)
        active[end] = asyncio.Event()
        started.set()
        await active[end].wait()
        with db.get_db_immediate() as conn:
            assert conn.execute(
                "UPDATE agent_tasks SET status='done' WHERE id=? AND agent_id=? AND status='running' AND started_at=?",
                (claim.task_id, identity, claim.started_at),
            ).rowcount == 1
        del active[end]
        return {"ok": True}

    async def measure() -> None:
        nonlocal minute
        for minute in range(600):
            if minute not in active and minute % 15:
                continue
            if minute in active:
                active[minute].set()
                await asyncio.wait_for(asyncio.gather(*worker._active_agent_tasks), timeout=5)
            if minute % 15 == 0:
                added = scheduler.run_creation_cycle().get("task_ids", [])
                admissions.append(len(added))
                ids.extend(added)
            started.clear()
            count = await worker.process_agent_tasks_once(concurrency=4)
            if count:
                assert count == 1
                await asyncio.wait_for(started.wait(), timeout=5)
                assert len(active) == 1
            if minute == 0:
                assert await worker.process_agent_tasks_once(concurrency=4) == 0
            if not active and len(starts) == 12:
                return
        pytest.fail("The headless worker failed to drain the fixed workload.")

    monkeypatch.setattr(worker, "_run_agent_task", synthetic_task)
    asyncio.run(measure())
    assert scheduler.creation_task_counts() == {"created_today": 12, "in_flight": 0}
    leg = replay.replay(tape, limit)
    assert leg["claim_minutes"] == starts and leg["admissions"] == admissions
    assert leg["elapsed_min"] == minute
    delays = sorted(tape["writer_ms_per_claim"] if t in starts else 0 for t in range(0, minute, 5))
    assert leg["scan_p95_ms"] == delays[math.ceil(.95 * len(delays)) - 1]


def test_real_scheduler_admits_claims_restores_and_resumes_without_touching_parent(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _counts()
    sentinel = {"research_settings": {"strategy_creation_max_in_flight": 7}}
    db.kv_set("forven:settings", sentinel)
    monkeypatch.setenv("FORVEN_DEFAULT_SEED_DATA", str(forven_db))
    monkeypatch.setenv("FORVEN_API_KEY", "test-sentinel")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "parent-sentinel")
    monkeypatch.setattr("forven.api_core.put_settings_section", _forbid)
    monkeypatch.setattr("forven.research_holdout.unsealed", _forbid)
    monkeypatch.setattr("forven.strategy_creation.run_creation_cycle", _forbid)
    plan = study.build_plan(as_of=AS_OF, study=SettingsStudy())
    plan["prior_evidence_ids"] = ["prior-attempt"]
    plan["declaration"] = declarations.declare(plan)
    digest = repo.digest(plan)
    roots = []
    launch = subprocess.Popen

    def observe(cmd: list[str], **kwargs: Any) -> subprocess.Popen:
        work = kwargs["cwd"]
        env = kwargs["env"]
        assert env["HOME"] == str(work) and Path(env["FORVEN_HOME"]).parent == work
        assert env["FORVEN_EXECUTION_MODE"] == "paper" and not env["FORVEN_DEFAULT_SEED_DATA"]
        assert "FORVEN_API_KEY" not in env and "PYTHONPATH" not in env
        assert Path(env["FORVEN_REPO_RESULTS_DIR"]).is_relative_to(work)
        assert Path(env["FORVEN_DATA_DIR"]).is_relative_to(work)
        root = work.parent
        roots.append(root)
        assert root.name.startswith("forven-settings-") and not root.is_relative_to(forven_db.parent)
        assert not (root / "forven" / "strategies" / "custom").exists()
        assert not (root / "forven" / "strategies" / "imported").exists()
        return launch(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    boundaries, receipts = [], []

    def before_pair() -> None:
        if len(receipts) == 2:
            raise Blocked("paused", "Paused before confirmation.")
        boundaries.append(len(receipts))

    with pytest.raises(Blocked, match="Paused"):
        study.execute(plan, expected_digest=digest, boundary=before_pair, record_preview=receipts.append)
    assert [r["scenario"] for r in receipts] == ["primary", "primary"]
    report = study.execute(plan, expected_digest=digest, completed=receipts,
                           boundary=lambda: boundaries.append(len(receipts)), record_preview=receipts.append)
    assert boundaries == [0, 1, 2, 3] and len(roots) == 8 and not any(root.exists() for root in roots)
    assert db.kv_get("forven:settings") == sentinel and _counts() == before
    assert report["simulated"] and report["rollback_verified"] and report["simulation_count"] == 8
    assert report["conclusion"] == "contradicted" and report["preview_trials"] == 2
    assert report["reason"] == "gain_below_minimum" and "missed the required 10% gain on 4 of 4" in report["summary"]
    assert report["worker_policy"] == plan["worker_policy"] and report["resources"] == plan["resources"]
    assert all(d["status"] == "pass" and d["required"] for d in report["diagnostics"])
    assert [d["code"] for d in report["diagnostics"] if "gain was missed" in d["message"]] == [
        "throughput", "confirmation",
    ]
    assert [(r["scenario"], r["leg"]) for r in receipts] == list(replay.ORDER)
    assert len({r["preview_id"] for r in receipts}) == 4
    assert len({r["workload_digest"] for r in receipts}) == 4
    times = [(176, 176), (187, 183), (215, 215), (216, 215)]
    for pair, expected in zip(receipts, times, strict=True):
        assert (pair["baseline"]["elapsed_min"], pair["variant"]["elapsed_min"]) == expected
        for side, value in (("baseline", 2), ("variant", 4)):
            leg = pair[side]
            assert pair["restored_limit"] == 2 and leg["effective_limit"] == leg["peak_in_flight"] == value
            assert sum(leg["admissions"]) == leg["attempts"] == leg["claims"] == replay.DAILY
            assert leg["peak_queued"] == value - 1 and leg["peak_running"] == 1
            assert leg["valid"] == 11 and leg["valid_rejections"] >= 3
            assert leg["cost_microusd"] == replay.SPEND_CAP
    assert report["primary"]["gain_pct"] == pytest.approx((363 / 359 - 1) * 100)
    assert report["confirmation"]["gain_pct"] == pytest.approx((431 / 430 - 1) * 100, abs=1e-6)
    assert report["primary"]["repeat_gains_pct"] == [0, 2.185792]
    assert report["confirmation"]["repeat_gains_pct"] == [0, 0.465116]
    for side in ("baseline", "variant"):
        assert report["confirmation"][side]["scan_p95_ms"] == 24
        assert report["primary"][side]["claims"] == 24
    assert report["confirmation"]["baseline"]["max_queue_wait_min"] == 28
    assert report["confirmation"]["variant"]["max_queue_wait_min"] == 59
    assert report["primary"]["baseline"]["valid"] == report["primary"]["variant"]["valid"] == 22
    assert study.execute(plan, expected_digest=digest, completed=receipts, boundary=_forbid) == report
    monkeypatch.setattr(study, "_code_digest", _forbid)
    assert study.report_from_receipts(plan, json.loads(json.dumps(receipts)), digest) == report


@pytest.mark.parametrize("change", [
    {"baseline": "2"}, {"baseline": True}, {"variant": 5}, {"variant": 4.0},
    {"setting": "execution_mode"}, {"override": True},
])
def test_no_undeclared_variants(change: dict) -> None:
    with pytest.raises(ValidationError):
        SettingsStudy.model_validate(change)


def test_known_workload_and_one_changed_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "kv_get", _forbid)
    monkeypatch.setattr(db, "get_db", _forbid)
    plan = study.build_plan(as_of=AS_OF)
    assert plan["rule_digest"] == study.rule_digest()
    assert plan["params"] == {study.SETTING: 4} and plan["control_params"] == {study.SETTING: 2}
    assert not {"market", "minimum_trades", "timeframe"}.intersection(plan)
    assert plan["resources"]["spend_cap_microusd"] == replay.SPEND_CAP
    assert plan["resources"]["host_slots"] == 4 and plan["resources"]["tick_minutes"] == 15
    assert plan["worker_policy"] == {
        "mode": "headless", "identities": 1, "max_running_per_identity": 1, "execution_slots": 1,
        "dispatch": "tick_or_completion", "order": "fifo",
    }
    queue_ids = [{job["id"] for job in replay.workload(i)["queue"]} for i in range(4)]
    assert len(set().union(*queue_ids)) == 4 * replay.DAILY
    assert [w["digest"] for w in plan["workloads"]] == [repo.digest(replay.workload(i)) for i in range(4)]
    study.verify_policy(plan)
    old = deepcopy(plan)
    del old["worker_policy"]
    with pytest.raises(Blocked, match="changed"):
        study.execute(old, expected_digest=repo.digest(old), boundary=_forbid)
    parallel = deepcopy(plan)
    parallel["worker_policy"]["execution_slots"] = 4
    with pytest.raises(Blocked, match="changed"):
        study.verify_policy(parallel)
    bad = deepcopy(plan)
    bad["limits"]["max_scan_p95_ms"] += 1
    with pytest.raises(Blocked, match="changed"):
        study.execute(bad, expected_digest=repo.digest(bad), boundary=_forbid)
    with pytest.raises(Blocked, match="changed"):
        study.execute(plan, expected_digest="0" * 64, boundary=_forbid)
    monkeypatch.setattr(study, "_code_digest", lambda _: "1" * 64)
    with pytest.raises(Blocked, match="changed"):
        study.execute(plan, expected_digest=repo.digest(plan), boundary=_forbid)


def _pairs() -> list[dict]:
    return [study._receipt(i, "a" * 64) for i in range(4)]


def test_headless_dispatch_code_is_bound_to_the_declaration(tmp_path: Path) -> None:
    for name in study._SOURCES:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((study._PACKAGE / name).read_bytes())
    plan = study.build_plan(as_of=AS_OF)
    assert study._code_digest(tmp_path) == plan["code_digest"]
    (tmp_path / "runtime_worker.py").write_text("# changed dispatch policy")
    assert study._code_digest(tmp_path) != plan["code_digest"]


def test_review_conditions_distinguish_real_policy_from_hypothetical_calibration() -> None:
    from tests.research_review_cases import headless_setting, packet, setting

    plan, result = headless_setting()
    alternate, parallel = setting(24)
    assert plan["data_digest"] == alternate["data_digest"] and plan["rule_digest"] != alternate["rule_digest"]
    assert result["conclusion"] == "contradicted" and parallel["conclusion"] == "supported_in_scope"
    with pytest.raises(Blocked, match="changed"):
        study.verify_policy(alternate)
    for name, spec, report, slots in (("H", plan, result, 1), ("R", alternate, parallel, 4)):
        evidence = packet(name, spec, report)
        conditions = evidence["conditions"]
        assert conditions["resources"]["host_slots"] == 4
        assert conditions["worker_policy"] == spec["worker_policy"]
        assert conditions["worker_policy"]["execution_slots"] == slots
        for pair in evidence["evidence"]:
            assert pair["variant"]["claims"] == 12
            assert pair["variant"]["peak_running"] == slots
            assert pair["variant"]["peak_queued"] == 4 - slots


def test_wrong_receipts_cannot_be_relabelled_as_a_completed_run() -> None:
    plan = study.build_plan(as_of=AS_OF)
    digest = repo.digest(plan)
    rows = [study._receipt(i, digest) for i in range(4)]
    with pytest.raises(Blocked, match="four"):
        study.report_from_receipts(plan, rows[:2], digest)
    for wrong in (rows[::-1], [rows[0]] * 4, rows + rows[:1], _pairs()):
        with pytest.raises(Blocked, match="saved replays"):
            study.execute(plan, expected_digest=digest, completed=wrong, boundary=_forbid)
    for key, value in (("effective_limit", 2), ("valid", 12), ("admissions", []), ("claims", 11),
                       ("peak_running", 4), ("peak_queued", 0), ("claim_minutes", []), ("max_queue_wait_min", 0),
                       ("failures", False), ("scan_p95_ms", None)):
        changed = deepcopy(rows)
        changed[-1]["variant"][key] = value
        del changed[-1]["receipt_digest"]
        changed[-1]["receipt_digest"] = repo.digest(changed[-1])
        with pytest.raises(Blocked, match="saved replays"):
            study.report_from_receipts(plan, changed, digest)


def test_missing_effect_or_rollback_invalidates_the_comparison() -> None:
    pair = _pairs()[0]
    evidence = {k: pair[k] for k in ("baseline", "variant", "restored_limit")}
    for changed in ({**evidence, "variant": evidence["baseline"]}, {**evidence, "restored_limit": 4}):
        with pytest.raises(Blocked) as exc:
            study._receipt(0, "a" * 64, changed)
        assert exc.value.code == "implementation_defect"
    for wrong in ((2, 1), (4, 4), (4, 0), (4, True)):
        with pytest.raises(Blocked, match="capacity"):
            replay.replay(replay.workload(0), 4, lambda minute, finished: wrong)


def _fast_pairs() -> list[dict]:
    # These short jobs regularly exhaust the control backlog before the next tick.
    pairs = _pairs()
    for index, pair in enumerate(pairs):
        tape = replay.workload(index)
        for job in tape["queue"]:
            job["minutes"] = 5
        for side, limit in (("baseline", 2), ("variant", 4)):
            pair[side] = replay.replay(tape, limit)
    return pairs


def test_speedup_rejected_if_one_reserved_queue_breaches_scan_limit() -> None:
    pairs = _fast_pairs()
    assert replay.classify(pairs)["conclusion"] == "supported_in_scope"
    tape = {**replay.workload(3), "writer_ms_per_claim": 120}
    for job in tape["queue"]:
        job["minutes"] = 5
    for side, limit in (("baseline", 2), ("variant", 4)):
        pairs[3][side] = replay.replay(tape, limit)
    result = replay.classify(pairs)
    assert result["confirmation"]["gain_pct"] > replay.MIN_GAIN_PCT
    assert result["conclusion"] == "contradicted" and result["reason"] == "workload_limit"
    assert [d["code"] for d in result["diagnostics"] if d["status"] != "pass"] == ["scan_delay"]
    assert result["confirmation"]["variant"]["scan_p95_ms"] == 120


def test_insufficient_evidence_is_unavailable_and_never_imputes_zero_cost() -> None:
    pairs = _pairs()
    tape = replay.workload(1)
    for job in tape["queue"]:
        job["paired_observations"] = 9
    for side, limit in (("baseline", 2), ("variant", 4)):
        pairs[1][side] = replay.replay(tape, limit)
        assert pairs[1][side]["valid"] == 0 and pairs[1][side]["cost_per_valid_microusd"] is None
    result = replay.classify(pairs)
    assert result["conclusion"] == "inconclusive" and result["reason"] == "insufficient_sample"
    checks = {item["code"]: item for item in result["diagnostics"]}
    assert checks["cost"]["status"] == checks["throughput"]["status"] == "unavailable"
    assert checks["cost"]["value"] is checks["throughput"]["value"] is None


def test_no_gain_on_one_repeat_cannot_be_hidden_by_a_positive_average() -> None:
    pairs = _fast_pairs()
    pairs[0] = _pairs()[0]
    result = replay.classify(pairs)
    assert result["primary"]["gain_pct"] > replay.MIN_GAIN_PCT and result["primary"]["repeat_gains_pct"][0] == 0
    assert result["conclusion"] == "contradicted" and result["reason"] == "gain_below_minimum"
    pairs[0]["variant"]["peak_in_flight"] = 2
    assert replay.classify(pairs)["reason"] == "capacity_unused"


@pytest.mark.parametrize("field", ["duplicates", "failures"])
def test_wasted_attempts_are_charged_and_cannot_pass(field: str) -> None:
    tape = replay.workload(0)
    if field == "duplicates":
        tape["queue"][2]["id"] = tape["queue"][1]["id"]
    else:
        tape["queue"][2]["reply"] = "failure"
    rows = _pairs()
    for side, limit in (("baseline", 2), ("variant", 4)):
        leg = rows[0][side] = replay.replay(tape, limit)
        assert leg[field] == 1 and leg["valid"] == 10 and leg["cost_per_valid_microusd"] == 2400
    assert replay.classify(rows)["reason"] == "workload_limit"
    tape["queue"][0]["cost_microusd"] += 1
    with pytest.raises(Blocked, match="budget"):
        replay.replay(tape, 2)


def test_stop_during_worker_cleans_up_and_preserves_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = study.build_plan(as_of=AS_OF)
    digest = repo.digest(plan)
    with work_budget(time.monotonic() - 1), pytest.raises(WorkDeadlineExceeded):
        study.execute(plan, expected_digest=digest, boundary=_forbid)
    roots = []
    processes = []
    popen = subprocess.Popen

    def observe(cmd: list[str], **kwargs: Any) -> subprocess.Popen:
        proc = popen(cmd, **kwargs)
        processes.append(proc)
        roots.append(kwargs["cwd"].parent)
        return proc

    monkeypatch.setattr(subprocess, "Popen", observe)

    def stop_after_launch() -> None:
        if processes:
            raise Blocked("stopped", "Operator paused.")

    with pytest.raises(Blocked, match="Operator paused"):
        study.execute(plan, expected_digest=digest, boundary=lambda: None,
                      record_preview=_forbid, check_active=stop_after_launch)
    assert len(processes) == 1 and processes[0].poll() is not None and not roots[0].exists()


def test_imported_worker_cannot_apply_settings_or_create_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.research_missions import settings_study_worker as child

    monkeypatch.setattr(db, "init_db", _forbid)
    monkeypatch.setattr(db, "get_db", _forbid)
    monkeypatch.setattr(db, "kv_get", _forbid)
    for operation in (child._pair, child._apply, child._effective):
        with pytest.raises(RuntimeError, match="verified disposable profile"):
            operation(2)
    with pytest.raises(RuntimeError, match="verified disposable profile"):
        child._measure(0, 2)


@pytest.mark.parametrize("field", ["scan_p95_ms", "cost_per_valid_microusd"])
def test_missing_required_guardrail_is_never_a_pass(field: str) -> None:
    rows = _pairs()
    rows[3]["variant"][field] = None
    result = replay.classify(rows)
    assert result["conclusion"] == "inconclusive" and result["reason"] == "missing_evidence"
    assert result["confirmation"]["variant"][field] is None


def test_copy_keeps_only_package_code_and_skips_custom_imports_and_symlinks(tmp_path: Path) -> None:
    package = tmp_path / "input"
    for directory in ("core", "custom", "imported"):
        target = package / directory
        target.mkdir(parents=True)
        (target / "__init__.py").touch()
        (target / "code.py").write_text("pass")
        (target / "profile.db").touch()
    try:
        (package / "linked.py").symlink_to(package / "custom" / "code.py")
    except OSError:
        pass  # Creating symlinks requires additional privileges on some Windows installations.
    study._copy_package(package, tmp_path / "output")
    assert sorted(path.name for path in (tmp_path / "output").rglob("*")) == ["__init__.py", "code.py", "core"]
