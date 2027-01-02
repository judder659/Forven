from __future__ import annotations

import json
import logging
from typing import Any

from forven.gauntlet.models import ROBUSTNESS_STEP_KEYS, STEP_TERMINAL_STATUSES
from forven.gauntlet.settings import required_steps, workflow_required_tests
from forven.gauntlet.store import get_latest_workflow_for_strategy, get_workflow_detail
from forven.transition_evidence import (
    VALIDATION_PENDING_STATUSES, is_errored_validation_row, result_object, validation_artifacts, validation_job_status,
    validation_placeholder_current,
)
from forven.util import normalize_stage, params_fingerprint

log = logging.getLogger("forven.gauntlet.status")

_RESULT_TYPE_TO_STEP = {
    "walk_forward": "walk_forward",
    "monte_carlo": "monte_carlo",
    "param_jitter": "parameter_jitter",
    "parameter_jitter": "parameter_jitter",
    "cost_stress": "cost_stress",
    "regime_split": "regime_split",
}

_STEP_TO_RESULT_TYPE = {
    "walk_forward": "walk_forward",
    "monte_carlo": "monte_carlo",
    "parameter_jitter": "param_jitter",
    "cost_stress": "cost_stress",
    "regime_split": "regime_split",
}


def _parse_json(value: object, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return default
    text = value.strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _workflow_status_from_steps(steps: list[dict[str, Any]]) -> str:
    statuses = [str(step.get("status") or "").strip().lower() for step in steps]
    blocking = [status for status in statuses if status in {"blocked_data", "blocked_runtime", "blocked_operator"}]
    if blocking:
        return blocking[0]
    if any(status == "failed_gate" for status in statuses):
        return "failed_gate"
    # A workflow with any cancelled step is cancelled, not passed — mirror the engine's
    # authoritative _refresh_workflow_status so the status API and the engine agree.
    if any(status == "cancelled" for status in statuses):
        return "cancelled"
    if statuses and all(status in STEP_TERMINAL_STATUSES for status in statuses) and any(
        status == "passed" for status in statuses
    ):
        return "passed"
    if any(status == "running" for status in statuses):
        return "running"
    return "pending"


def _step_payload(step: dict[str, Any]) -> dict[str, Any]:
    output = _parse_json(step.get("output_json"), {})
    error = _parse_json(step.get("error_json"), None)
    return {
        "step_key": step.get("step_key"),
        "status": step.get("status"),
        "required": bool(step.get("required")),
        "attempt_count": int(step.get("attempt_count") or 0),
        "max_attempts": int(step.get("max_attempts") or 0),
        "result_id": step.get("result_id") or output.get("result_id") if isinstance(output, dict) else step.get("result_id"),
        "output": output if isinstance(output, dict) else {},
        "error": error if isinstance(error, dict) else None,
        "started_at": step.get("started_at"),
        "completed_at": step.get("completed_at"),
        "updated_at": step.get("updated_at"),
    }


def _result_status_to_step_status(config_status: str, verdict: str | None) -> str:
    status = str(config_status or "").strip().lower()
    normalized_verdict = str(verdict or "").strip().upper()
    if status in VALIDATION_PENDING_STATUSES:
        return {"started": "running", "submitted": "queued"}.get(status, status)
    # An explicit FAIL verdict is a merit failure regardless of run status.
    if normalized_verdict == "FAIL":
        return "failed_gate"
    # An ERRORED run carries NO verdict — the test never judged the strategy
    # (worker crash, data gap, incompatible timeframe). That is absence of
    # evidence: a retryable block, never a merit failed_gate. Mapping errors to
    # failed_gate let a crashed validation read as "the strategy failed the
    # gauntlet" and feed the archive path (the S03523 family).
    if status in {"failed", "error"}:
        return "blocked_runtime"
    if status in {"succeeded", "success", "passed", "pass", "done", "completed", "complete"}:
        return "passed" if normalized_verdict == "PASS" else "blocked_runtime"
    return "not_started"


def _latest_robustness_results(
    strategy_id: str, current_hash: str | None = None, *, policy: dict | None = None,
) -> dict[str, dict[str, Any]]:
    from forven.db import get_db
    from forven.policy import is_nonresult_wfa_row, measured_validation_payload, validation_staleness

    with get_db() as conn:
        rows = validation_artifacts(conn, strategy_id, current_hash, show_stale=True)

    latest: dict[str, dict[str, Any]] = {}
    for row, config in rows:
        result_type = str(row["result_type"] or "").strip().lower()
        step_key = _RESULT_TYPE_TO_STEP.get(result_type)
        if not step_key:
            continue
        previous = latest.get(step_key)
        if previous and previous["status"] in VALIDATION_PENDING_STATUSES:
            continue
        metrics = result_object(row["metrics_json"])
        if metrics is None or is_errored_validation_row(metrics, config):
            continue
        # Show a pending run without publishing a stale verdict. A failed or
        # malformed retry cannot displace a genuine earlier measurement.
        run_status = validation_job_status(metrics, config)
        pending = run_status in VALIDATION_PENDING_STATUSES
        if pending and not validation_placeholder_current(row["created_at"], policy):
            continue
        if previous and not pending:
            continue
        if not pending and step_key == "walk_forward" and is_nonresult_wfa_row(metrics):
            continue
        verdict = None if pending else metrics.get("verdict")
        not_applicable = (
            step_key == "parameter_jitter"
            and metrics.get("not_applicable") is True
            and str(verdict or "").upper() == "NOT_APPLICABLE"
        )
        # A walk-forward run where EVERY fold is below wfa_min_fold_trades judged
        # nothing — the window was too short for the strategy's trade rate. Its
        # PASS/FAIL verdict is noise either way: surface it as retryable absence
        # (blocked_runtime) so run_paper_promotion_gate buckets it as
        # absent_missing (re-queue) instead of merit failed_gate or a pass.
        measured = {} if pending else measured_validation_payload(result_type, metrics, config, pipeline=policy)
        insufficient_wfa = bool(measured.get("insufficient_fold_evidence"))
        error = measured.get("error") or config.get("error")
        if error:
            verdict = None
            not_applicable = False
        latest[step_key] = {
            "result_id": row["result_id"],
            "result_type": result_type,
            "status": (
                "blocked_runtime"
                if insufficient_wfa or error
                else _result_status_to_step_status(run_status, "PASS" if not_applicable else verdict)
            ),
            "verdict": "INSUFFICIENT" if insufficient_wfa else ("PASS" if not_applicable else (str(verdict).upper() if verdict else None)),
            "not_applicable": not_applicable,
            "insufficient_fold_evidence": insufficient_wfa or None,
            "submitted_at": config.get("submitted_at") if isinstance(config, dict) else None,
            "completed_at": config.get("completed_at") if isinstance(config, dict) else None,
            "created_at": row["created_at"],
            "error": error,
            # Fingerprint of the params this validation ran against (stamped at
            # submission by the robustness router; absent on legacy rows).
            "params_hash": config.get("params_hash") if isinstance(config, dict) else None,
            # Engine that produced this verdict (engine_provenance stamp; absent
            # on pre-provenance rows).
            "engine_version": config.get("engine_version") if isinstance(config, dict) else None,
            "execution_identity": config.get("execution_identity") if isinstance(config, dict) else None,
            **validation_staleness(row, config),
        }
    return latest


def _strategy_row(strategy_id: str) -> dict[str, Any] | None:
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            """SELECT s.id, s.stage, s.status, s.metrics, s.params,
                      (SELECT a.id FROM approvals a
                       WHERE a.target_type='strategy' AND a.target_id=s.id
                         AND a.approval_type='strategy_promotion_approval'
                         AND a.status IN ('pending_approval','pending')
                         AND LOWER(TRIM(a.requested_status))='paper'
                       ORDER BY a.id DESC LIMIT 1) AS pending_paper_approval_id
               FROM strategies s WHERE s.id=?""",
            (strategy_id,),
        ).fetchone()
    return dict(row) if row else None


def _confidence_policy(config: dict) -> dict[str, object] | None:
    """Return the live gate setting separately from the score frozen on promotion."""
    from forven import paper_door

    limits = config.get("robustness_thresholds")
    if not isinstance(limits, dict):
        return None
    enabled = limits.get("deflated_sharpe_gate_enabled")
    minimum = limits.get("min_deflated_sharpe")
    if not isinstance(enabled, bool) or type(minimum) not in (float, int) or not 0 <= minimum <= 1:
        return None
    return {
        "minimum": minimum,
        "paper": paper_door.resolve(config)["deflated_sharpe"] if enabled else "off",
        "probation": enabled,
    }


def get_strategy_gauntlet_status(strategy_id: str, *, dry_run: bool = True) -> dict[str, Any]:
    """Gauntlet status for one strategy.

    STATUS-READONLY-1: ``dry_run`` defaults to TRUE, i.e. this is a read.

    That default is the fix, not a convenience. Every caller of this function
    bar one is a read surface — two GET endpoints (routers/gauntlet.py,
    routers/lifecycle.py), the assistant's read tool, and the pipeline-explain
    board, which polls it for EVERY gauntlet strategy in the fleet on every
    refresh. Yet the two gates below both write when left at their own defaults:
    compute_strategy_dsr() stamps strategies.deflated_sharpe, and
    evaluate_promotion() auto-assigns a symbol/timeframe for a blank/GENERIC
    strategy and QUEUES A DETHRONE APPROVAL against a live incumbent a
    challenger beats. So opening a status view could reassign a strategy's
    trading pair and file a request to demote live capital.

    policy.evaluate_promotion states the rule this restores: "Read-only
    status/explain surfaces that may be polled fleet-wide must use it — a poll
    must never mutate pipeline state." Defaulting to dry_run makes every read
    caller correct without each having to remember, and leaves exactly one
    caller — run_paper_promotion_gate, the actual gate step — to opt IN with
    dry_run=False. Getting that wrong now fails toward not writing.

    DSR-FREEZE-1 already froze this write-through for locked (paper/live)
    stages after a live strategy's headline DSR flipped 0.46 -> 0.01 on a
    status read (S06325, 2026-07-21). This closes the same hole for the
    unlocked stages that freeze deliberately leaves computable.
    """
    clean_strategy_id = str(strategy_id or "").strip()
    if not clean_strategy_id:
        return {"ok": False, "error": "strategy_id_required", "strategy_id": strategy_id}

    strategy = _strategy_row(clean_strategy_id)
    if not strategy:
        return {"ok": False, "error": "strategy_not_found", "strategy_id": clean_strategy_id}

    from forven.policy import assessment_config, load_pipeline_config

    try:
        current_policy = load_pipeline_config()
        if not current_policy:
            raise ValueError("policy unavailable")
    except Exception:
        log.warning("Cannot verify current paper policy for %s", clean_strategy_id, exc_info=True)
        current_policy = {}
    with assessment_config(current_policy):
        return _assemble_status(clean_strategy_id, strategy, current_policy, dry_run=dry_run)


def _assemble_status(
    clean_strategy_id: str, strategy: dict[str, Any], current_policy: dict, *, dry_run: bool,
) -> dict[str, Any]:
    policy_available = bool(current_policy)
    workflow = get_latest_workflow_for_strategy(clean_strategy_id)
    detail = get_workflow_detail(workflow["id"], include_history=False) if workflow else {"workflow": None, "steps": []}
    workflow_row = detail.get("workflow")
    steps = [_step_payload(step) for step in detail.get("steps", [])]
    step_by_key = {str(step.get("step_key")): step for step in steps}
    current_params_hash = params_fingerprint(strategy.get("params"))
    latest_results = _latest_robustness_results(clean_strategy_id, current_params_hash, policy=current_policy)

    settings_snapshot = _parse_json(workflow_row.get("settings_snapshot_json"), {}) if workflow_row else {}
    if not isinstance(settings_snapshot, dict) or not settings_snapshot:
        settings_snapshot = current_policy
    gauntlet_cfg = settings_snapshot.get("gauntlet") if isinstance(settings_snapshot.get("gauntlet"), dict) else {}
    required_tests = required_steps(gauntlet_cfg)
    if normalize_stage(strategy.get("stage")) in {"quick_screen", "gauntlet"}:
        required_tests = workflow_required_tests(settings_snapshot, current_policy)

    tests: dict[str, dict[str, Any]] = {}
    passed_tests: set[str] = set()
    completed_tests = 0
    for step_key in ROBUSTNESS_STEP_KEYS:
        step = dict(step_by_key.get(step_key) or {"step_key": step_key, "status": "not_started"})
        result = latest_results.get(step_key)
        payload = {
            "step_key": step_key,
            "result_type": _STEP_TO_RESULT_TYPE.get(step_key, step_key),
            "status": step.get("status") or "not_started",
            "verdict": None,
            "result_id": step.get("result_id"),
            "error": step.get("error"),
            "completed_at": step.get("completed_at"),
        }
        # An accepted fold rescue only applies to the exact completed raw
        # FAIL it judged, never an absent, hidden or newly running result.
        step_result_id = str(step.get("result_id") or "").strip()
        step_already_passed = (
            str(step.get("status") or "").lower() == "passed"
            and result is not None and bool(step_result_id)
            and step_result_id == str(result.get("result_id") or "").strip()
            and result.get("status") == "failed_gate" and result.get("verdict") == "FAIL"
        )
        if result:
            payload.update(result)
        elif payload["status"] == "passed":
            # Preserve historical workflow completion, but never leave a
            # missing result waiting indefinitely without a repair action.
            payload["error"] = "No completed validation is available. Check its history and retry the test."
        # Fold-rescue transparency (issue #18): a rescued walk_forward step passed the
        # workflow even though the raw WFA verdict was FAIL (its fold pass rate cleared
        # the floor). Without these fields the step renders as an outright PASS while
        # the persisted artifact still says FAIL — indistinguishable and contradictory.
        # Keyed off wfa_verdict_raw so rescued rows persisted before the explicit flag
        # existed surface retroactively.
        step_output = step.get("output") if isinstance(step.get("output"), dict) else {}
        if step_key == "walk_forward" and step_already_passed and (
            step_output.get("rescued_by_fold_pass_rate") or step_output.get("wfa_verdict_raw")
        ):
            payload["status"] = "passed"
            payload["verdict"] = "PASS"
            payload["rescued_by_fold_pass_rate"] = True
            payload["verdict_raw"] = str(step_output.get("wfa_verdict_raw") or "FAIL").upper()
            if step_output.get("fold_pass_rate") is not None:
                try:
                    payload["fold_pass_rate"] = float(step_output["fold_pass_rate"])
                except (TypeError, ValueError):
                    pass
        # stale=True only when BOTH hashes are known and differ; legacy rows
        # without a stamped hash stay None ("unknown") rather than crying wolf.
        stored_hash = payload.get("params_hash")
        payload["stale"] = (stored_hash != current_params_hash) if (stored_hash and current_params_hash) else None
        payload.setdefault("stale_source", False)
        payload.setdefault("stale_engine", None)
        payload.setdefault("stale_data", False)
        if payload["stale_source"] or payload["stale_engine"] or payload["stale_data"]:
            payload["stale"] = True
        if payload["status"] in STEP_TERMINAL_STATUSES:
            completed_tests += 1
        if payload["status"] == "passed" and payload.get("verdict") == "PASS" and not payload.get("stale"):
            passed_tests.add(step_key)
        tests[step_key] = payload

    missing_required = [key for key in required_tests if key not in passed_tests]
    current_step = None
    for step in steps:
        if str(step.get("status") or "") not in {"passed", "skipped", "cancelled"}:
            current_step = step.get("step_key")
            break

    strategy_metrics = _parse_json(strategy.get("metrics"), {})
    if not isinstance(strategy_metrics, dict):
        strategy_metrics = {}
    # LIVE composite: score the CURRENT artifacts instead of trusting the stored
    # stamp. Paper/live strategies have FROZEN stored metrics (the recalc's
    # metric-sync deliberately skips operator-owned stages), so the stored value
    # pins at its pre-promotion state forever while the per-test chips above read
    # the live artifacts — ~40 prod strategies rendered "0.0 / 100" beside 5/5
    # PASS chips. The stored value stays as the fallback for scorer errors and
    # strategies with no artifacts.
    composite = None
    try:
        # ARCH-03: import the scorer from where it LIVES (forven.robustness.engine),
        # not from forven.routers.robustness, which only re-exports it. The gauntlet
        # must never reach up through the web layer to reach engine code — importing
        # a router drags FastAPI, the auth dependency and every sibling endpoint
        # module into a background worker that has no business owning them.
        # tests/test_finish_shims.py holds this line down with an AST walk, and
        # tests/test_gauntlet_status_live_composite.py patches the ENGINE attribute
        # (patching the router re-export would not rebind this import and the four
        # live-composite regression tests would silently stop exercising anything).
        from forven.robustness.engine import compute_composite_robustness_score

        computed = compute_composite_robustness_score(clean_strategy_id)
        if computed is not None:
            composite = float(computed["score"])
    except Exception as exc:
        log.debug("live composite computation failed for %s: %s", clean_strategy_id, exc)
    if composite is None:
        # Only the historical ratio fields use a fraction. Modern points
        # (including a measured zero or one) already use a 0–100 scale.
        from forven.policy import measured_robustness_points

        composite = measured_robustness_points(strategy_metrics)
        if composite is not None:
            composite = round(composite, 8)

    # Frozen run settings describe which steps ran. The live and paper
    # promotion checks instead evaluate today's required pass percentage.
    # Never compare the weighted ranking to that threshold in the UI.
    from forven.policy import robustness_score_floor

    try:
        min_robustness = robustness_score_floor(current_policy["gauntlet"], current_policy["safety_floors"])
        if not 0 <= min_robustness <= 100:
            min_robustness = None
    except (KeyError, TypeError, ValueError, OverflowError):
        min_robustness = None

    workflow_status = str(workflow_row.get("status")) if workflow_row else "not_started"
    if workflow_row:
        workflow_status = _workflow_status_from_steps(detail.get("steps", []))

    # Stored step payloads can carry Infinity/NaN written before the dump-side
    # sanitizer existed (e.g. regime-split profit_factor=inf) — scrub on the way
    # out or FastAPI's strict JSON encoder 500s the whole endpoint.
    from forven.gauntlet.store import sanitize_non_finite

    try:
        from forven.gauntlet.deflated_sharpe import compute_strategy_dsr

        if policy_available:
            deflated_sharpe = compute_strategy_dsr(clean_strategy_id, dry_run=dry_run, pipeline_config=current_policy)
        else:
            from forven.brain import stage_is_param_locked

            # A locked score was measured at promotion. Its value is still
            # knowable without a current floor. Never rescore an unlocked row.
            deflated_sharpe = None
            if stage_is_param_locked(strategy.get("stage") or strategy.get("status")):
                saved = compute_strategy_dsr(clean_strategy_id, dry_run=True, pipeline_config={})
                if saved and saved.get("frozen_stamp") is True:
                    deflated_sharpe = saved
    except Exception:
        deflated_sharpe = None

    ready_for_paper = False
    promotion_reason: str | None = None
    checks = None
    if not policy_available:
        from forven.gauntlet import paper_evidence

        checks = paper_evidence.evaluate(clean_strategy_id, {}, None, None, failure="policy_unavailable")
    pending_paper_approval_id = None
    review_retry = None
    recovery = None
    operator_hold = workflow_status == "blocked_operator" or any(
        step.get("status") == "blocked_operator" for step in steps
    )
    if operator_hold and strategy.get("stage") in {"quick_screen", "gauntlet"}:
        from forven.db import get_db
        from forven.gauntlet.engine import operator_recovery

        with get_db() as conn:
            recovery = operator_recovery(conn, clean_strategy_id)
    if normalize_stage(strategy.get("stage")) == "gauntlet":
        pending_paper_approval_id = strategy.get("pending_paper_approval_id")
        if not policy_available:
            from forven.policy import GateRejection

            promotion_reason = GateRejection(
                "Cannot read the current paper policy. Check settings and retry.", reason_code="verification_failure",
            )
        else:
            try:
                from forven.policy import evaluate_promotion

                ready_for_paper, promotion_reason = evaluate_promotion(
                    clean_strategy_id,
                    "gauntlet",
                    "paper",
                    record_rejection=False,
                    dry_run=dry_run or operator_hold or pending_paper_approval_id is not None,
                )
            except Exception as exc:
                from forven.policy import GateRejection

                promotion_reason = GateRejection(f"Promotion gate unavailable: {exc}", reason_code="verification_failure")
            checks = getattr(promotion_reason, "paper_evidence", None)
        if pending_paper_approval_id is not None:
            from forven.policy import GateRejection

            review = f"Paper approval #{pending_paper_approval_id} is pending. Review the existing request."
            if not ready_for_paper and promotion_reason:
                review += f" Current check: {promotion_reason}"
            ready_for_paper = False
            promotion_reason = GateRejection(
                review, reason_code="operator_promotion_approval_required",
                validation_steps=getattr(promotion_reason, "validation_steps", ()),
            )
        elif operator_hold:
            from forven.db import get_db
            from forven.gauntlet.engine import ended_paper_review
            from forven.policy import GateRejection

            with get_db() as conn:
                review_retry = ended_paper_review(conn, clean_strategy_id)
            reason = "Review the operator hold in the Gauntlet before requesting paper promotion."
            if review_retry:
                reason = (
                    f"Paper approval #{review_retry['approval_id']} was {review_retry['decision']}. "
                    "Retry the promotion gate to request a new decision on the same evidence."
                )
            if not ready_for_paper and promotion_reason:
                reason += f" Current check: {promotion_reason}"
            ready_for_paper = False
            promotion_reason = GateRejection(reason, reason_code="workflow_owns_transition")
        elif workflow_status in {"pending", "running"} and current_step == "paper_promotion_gate":
            from forven.policy import GateRejection

            if ready_for_paper:
                ready_for_paper = False
                promotion_reason = GateRejection(
                    "The workflow is checking the promotion gate.", reason_code="validation_in_flight",
                )

    if checks is None:
        from forven.policy import paper_evidence_status

        checks = paper_evidence_status(clean_strategy_id, current_policy)
    return sanitize_non_finite({
        "ok": True,
        "strategy_id": clean_strategy_id,
        "workflow_id": workflow_row.get("id") if workflow_row else None,
        "definition_version": workflow_row.get("definition_version") if workflow_row else None,
        "workflow_status": workflow_status,
        "current_step": current_step,
        "stage": strategy.get("stage"),
        "status": strategy.get("status"),
        "composite_robustness_score": composite,
        "min_robustness_score": min_robustness,
        "deflated_sharpe": deflated_sharpe,
        "deflated_sharpe_policy": _confidence_policy(current_policy),
        "cost_coverage": checks.cost,
        "portfolio_fit": checks.portfolio,
        "paper_evidence": checks.receipt,
        "steps": steps,
        "tests": tests,
        "tests_completed": completed_tests,
        "tests_passed": len(passed_tests),
        "tests_total": len(ROBUSTNESS_STEP_KEYS),
        "required_tests": required_tests,
        "missing_required": missing_required,
        "ready_for_paper": ready_for_paper,
        "pending_paper_approval_id": pending_paper_approval_id,
        "paper_review_retry": review_retry,
        "operator_recovery": recovery,
        "promotion_reason": str(promotion_reason) if promotion_reason is not None else None,
        "promotion_reason_code": getattr(promotion_reason, "reason_code", None),
        "validation_steps": list(getattr(promotion_reason, "validation_steps", ())),
    })
