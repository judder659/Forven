import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from forven.api_domains import tasks as tasks_domain
from forven.util import requested_stage
from forven.agent_context import experiment_review_active
from forven.roster import is_experiment_review
from forven.db import (
    NON_TASK_DECISIONS,
    PENDING_APPROVAL_SQL,
    ApprovalTransitionConflict,
    agent_task_is_mission,
    agent_task_is_retired,
    approval_task_ref,
    approval_task_row,
    create_pending_task,
    create_task_container,
    get_approval,
    get_db,
    get_db_immediate,
    insert_approval,
    latest_task_approval,
    list_approvals,
    log_activity,
    mark_approval_auto_approved,
    record_queue_reentry,
    reopen_approval_after_failed_apply,
    tool_outcome_unknown,
    unresolved_agent_call,
    update_approval,
)

# Imported as MODULES, not as names. Both were previously reached by
# function-local `from ... import name` statements inside forven.db; binding the
# module keeps the same late lookup, so tests that patch e.g.
# forven.control_plane.smart_approval.apply_smart_decision still intercept the
# call.
from forven.control_plane import approval_modes, smart_approval
from forven.control_plane.models import (
    ApprovalDecisionBody,
    ApprovalHandoffBody,
    ApprovalTroubleshootBody,
)
from forven.dethrone_cooldown import (
    clear_dethrone_cooldown,
    dethrone_cooldown_active_until,
    get_dethrone_cooldown_state,
    record_dethrone_deny,
)

_ACTIVE_TASK_STATUSES = {"pending", "running", "blocked"}
_DETHRONE_APPROVAL_TYPE = "strategy_dethrone_recommendation"
_PROMOTION_APPROVAL_TYPE = "strategy_promotion_approval"
_REGIME_CHAMPION_APPROVAL_TYPE = "regime_champion_promotion"
_SKILL_UPDATE_APPROVAL_TYPE = "skill_update_proposal"
_OPEN_REQUEST_STATES = ("pending", "pending_approval", "in_progress")
_TASK_SUMMARY_COLUMNS = """
    id,
    display_id,
    agent_id,
    type,
    title,
    description,
    status,
    priority,
    strategy_id,
    created_at,
    started_at,
    completed_at,
    error
"""


def _parse_json(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return value


def _normalize_task_status(value: object) -> str:
    return str(value or "pending").strip().lower() or "pending"


def _task_row_to_summary(row: Mapping[str, Any] | None) -> dict[str, object] | None:
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "display_id": str(row.get("display_id") or "").strip() or None,
        "agent_id": str(row.get("agent_id") or "").strip() or None,
        "type": str(row.get("type") or "").strip() or None,
        "title": str(row.get("title") or "").strip() or None,
        "description": str(row.get("description") or "").strip() or None,
        "status": _normalize_task_status(row.get("status")),
        "priority": int(row.get("priority") or 0),
        "strategy_id": str(row.get("strategy_id") or "").strip() or None,
        "created_at": str(row.get("created_at") or "") or None,
        "started_at": str(row.get("started_at") or "") or None,
        "completed_at": str(row.get("completed_at") or "") or None,
        "error": str(row.get("error") or "").strip() or None,
    }


def _approval_payload(approval: Mapping[str, object]) -> dict[str, object]:
    payload = approval.get("payload")
    return dict(payload) if isinstance(payload, dict) else {}


def _linked_task_map(approvals: list[dict[str, object]]) -> dict[int, dict[str, object] | None]:
    task_ids: set[int] = set()
    display_ids: set[str] = set()
    for approval in approvals:
        task_id, display_id = approval_task_ref(approval)
        if task_id is not None and task_id > 0:
            task_ids.add(task_id)
        elif display_id:
            display_ids.add(display_id)

    by_id: dict[int, dict[str, object]] = {}
    by_display: dict[str, dict[str, object] | None] = {}
    with get_db() as conn:
        if task_ids:
            placeholders = ",".join("?" for _ in sorted(task_ids))
            rows = conn.execute(
                f"SELECT {_TASK_SUMMARY_COLUMNS} FROM agent_tasks WHERE id IN ({placeholders})",
                tuple(sorted(task_ids)),
            ).fetchall()
            for row in rows:
                summary = _task_row_to_summary(dict(row))
                if not summary:
                    continue
                by_id[int(summary["id"])] = summary
        if display_ids:
            placeholders = ",".join("?" for _ in sorted(display_ids))
            rows = conn.execute(
                f"SELECT {_TASK_SUMMARY_COLUMNS} FROM agent_tasks WHERE display_id IN ({placeholders})",
                tuple(sorted(display_ids)),
            ).fetchall()
            for row in rows:
                summary = _task_row_to_summary(dict(row))
                if not summary:
                    continue
                display_id = str(row["display_id"])
                by_display[display_id] = None if display_id in by_display else summary

    mapped: dict[int, dict[str, object] | None] = {}
    for approval in approvals:
        task_id, display_id = approval_task_ref(approval)
        summary = by_id.get(task_id) if task_id is not None else None
        if task_id is None and display_id:
            summary = by_display.get(display_id)
        if summary and display_id and summary["display_id"] != display_id:
            summary = None
        mapped[int(approval["id"])] = summary
    return mapped


def _approval_troubleshoot_task_map(
    approval_ids: list[int],
    *,
    active_only: bool = False,
) -> dict[int, dict[str, object]]:
    wanted = {int(approval_id) for approval_id in approval_ids if int(approval_id) > 0}
    if not wanted:
        return {}

    mapped: dict[int, dict[str, object]] = {}
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT {_TASK_SUMMARY_COLUMNS}, input_data "
            "FROM agent_tasks WHERE type = 'approval_troubleshoot' ORDER BY id DESC LIMIT 1000"
        ).fetchall()

    for row in rows:
        payload = _parse_json(row["input_data"])
        if not isinstance(payload, Mapping):
            continue
        approval_id_raw = payload.get("approval_id")
        try:
            approval_id = int(approval_id_raw)
        except Exception:
            continue
        if approval_id not in wanted or approval_id in mapped:
            continue
        summary = _task_row_to_summary(dict(row))
        if summary is None:
            continue
        if active_only and str(summary.get("status") or "").strip().lower() not in _ACTIVE_TASK_STATUSES:
            continue
        mapped[approval_id] = summary
    return mapped


def _augment_approval_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    linked_tasks = _linked_task_map(rows)
    troubleshoot_tasks = _approval_troubleshoot_task_map([int(row["id"]) for row in rows])

    enriched: list[dict[str, object]] = []
    for approval in rows:
        approval_id = int(approval["id"])
        item = dict(approval)
        # Older recommendations offered a retired direct-to-live action.
        # Update only that guidance on read. Preserve the original audit row.
        if item.get("approval_type") == "strategy_live_graduation_recommendation":
            from forven.live_graduation import RECOMMENDATION_NEXT_STEP

            legacy = "Approving records intent ONLY — start it with Start probation (or the typed GO-LIVE flow)."
            if isinstance(reason := item.get("reason"), str) and legacy in reason:
                item["reason"] = reason.replace(legacy, RECOMMENDATION_NEXT_STEP)
            payload = item.get("payload")
            if isinstance(payload, dict) and payload.get("next_step") == (
                "operator starts probation (or the typed GO-LIVE flow) with the proposed cap"
            ):
                item["payload"] = {**payload, "next_step": RECOMMENDATION_NEXT_STEP}
        linked_task = linked_tasks.get(approval_id)
        troubleshoot_task = troubleshoot_tasks.get(approval_id)
        item["linked_task"] = linked_task
        item["troubleshoot_task"] = troubleshoot_task
        item["can_troubleshoot"] = linked_task is not None
        item["can_watch_execution"] = linked_task is not None
        # GO-LIVE-1: the UI asks for the typed GO LIVE + notional ceiling exactly
        # when the approve endpoint will demand them, so it uses the same test.
        item["requires_go_live"] = bool(
            str(approval.get("approval_type") or "").strip().lower() == _PROMOTION_APPROVAL_TYPE
            and _promotion_targets_live(approval)
        )
        enriched.append(item)
    return enriched


def _task_detail(summary: Mapping[str, object] | None) -> dict[str, object] | None:
    display_id = str((summary or {}).get("display_id") or "").strip()
    if not display_id:
        return None
    try:
        return tasks_domain.get_task_container_audit(display_id)
    except HTTPException:
        return None


def _approval_agent_exists(agent_id: str) -> bool:
    normalized_agent = str(agent_id or "").strip()
    if not normalized_agent or is_experiment_review(normalized_agent):
        return False
    with get_db() as conn:
        row = conn.execute("SELECT 1 FROM agents WHERE id = ? LIMIT 1", (normalized_agent,)).fetchone()
    return row is not None


def _approval_summary_text(approval: Mapping[str, object]) -> str:
    title = str(approval.get("reason") or "").strip()
    approval_type = str(approval.get("approval_type") or "approval").strip()
    if title:
        return title
    return f"{approval_type} request"


def _build_troubleshoot_task_title(approval: Mapping[str, object], linked_task: Mapping[str, object]) -> str:
    approval_id = int(approval["id"])
    linked_title = str(linked_task.get("title") or "").strip()
    if linked_title:
        return f"Troubleshoot approval #{approval_id}: {linked_title}"
    return f"Troubleshoot approval #{approval_id}: {_approval_summary_text(approval)}"


def _build_troubleshoot_task_description(
    approval: Mapping[str, object],
    linked_task: Mapping[str, object],
) -> str:
    payload = _approval_payload(approval)
    task_snapshot = {
        "display_id": linked_task.get("display_id"),
        "agent_id": linked_task.get("agent_id"),
        "type": linked_task.get("type"),
        "title": linked_task.get("title"),
        "description": linked_task.get("description"),
        "status": linked_task.get("status"),
        "strategy_id": linked_task.get("strategy_id"),
        "error": linked_task.get("error"),
    }
    approval_snapshot = {
        "approval_id": int(approval["id"]),
        "approval_type": approval.get("approval_type"),
        "target_type": approval.get("target_type"),
        "target_id": approval.get("target_id"),
        "requested_status": approval.get("requested_status"),
        "reason": approval.get("reason"),
        "actor": approval.get("actor"),
        "payload": payload,
    }
    return "\n".join(
        [
            "Investigate the issue behind this approval request and produce a diagnosis-only report.",
            "Do not apply code or configuration changes in this task. Gather evidence, identify the likely root cause, and propose the smallest fix that should be made after operator approval.",
            "",
            "Return ONLY JSON with this shape:",
            "{",
            '  "summary": "short plain-English summary",',
            '  "root_cause": "most likely root cause",',
            '  "evidence": ["key observation", "supporting signal"],',
            '  "affected_files": ["path/if/relevant.py"],',
            '  "recommended_fix": ["concrete change to make"],',
            '  "validation_plan": ["specific validation step"],',
            '  "risk_level": "low|medium|high",',
            '  "confidence": "low|medium|high"',
            "}",
            "",
            "Approval snapshot:",
            json.dumps(approval_snapshot, indent=2, sort_keys=True),
            "",
            "Linked execution task snapshot:",
            json.dumps(task_snapshot, indent=2, sort_keys=True),
        ]
    ).strip()


def _recommended_mode(
    approval: Mapping[str, object],
    linked_task: Mapping[str, object] | None,
    troubleshoot_task: Mapping[str, object] | None,
) -> str:
    status = str(approval.get("status") or "").strip().lower()
    if linked_task and status == "approved":
        return "execution"
    if troubleshoot_task:
        return "diagnosis"
    return "diagnosis"


def _reviewed_strategy_target(approval: Mapping[str, object], *, action: str) -> tuple[str, str]:
    """All recorded target fields must identify the same strategy and action."""
    payload = _approval_payload(approval)
    identifiers = {str(v).strip() for v in (approval.get("target_id"), payload.get("strategy_id")) if v}
    targets = {requested_stage(str(t)) for t in (
        approval.get("requested_status"), payload.get("recommended_target_stage"), payload.get("requested_status"),
    ) if t}
    if len(identifiers) != 1 or "" in identifiers or len(targets) != 1 or None in targets:
        raise HTTPException(
            status_code=400, detail=f"{action} request has missing or conflicting targets. Review a new request.",
        )
    return identifiers.pop(), str(targets.pop())


def _require_applied_stage(transition: dict, target: str, *, action: str) -> None:
    blocked = str(transition.get("blocked_reason") or "").strip()
    if blocked or transition.get("approval_id") is not None or requested_stage(transition.get("to")) != target:
        raise HTTPException(
            status_code=400,
            detail=f"{action} blocked after approval: {blocked or 'No confirmed stage change. Refresh Approvals.'}",
        )


def _apply_dethrone_recommendation(
    approval: Mapping[str, object],
    body: ApprovalDecisionBody,
) -> dict[str, object]:
    strategy_id, recommended_target = _reviewed_strategy_target(approval, action="Dethrone")
    # GO-LIVE-1: a dethrone only ever moves a strategy DOWN. This apply path runs
    # transition_stage with force=True off a stored payload, so a payload naming a
    # stage at-or-above the strategy's current one would bypass the promotion
    # gates and the go-live confirmation entirely. Refuse anything that isn't a
    # demotion (live→paper and paper→gauntlet are the legitimate shapes).
    _stage_rank = {"quick_screen": 0, "gauntlet": 1, "paper": 2, "live_graduated": 3}
    if recommended_target in _stage_rank:
        current_stage = ""
        try:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT COALESCE(stage, status, '') AS stage FROM strategies WHERE id = ?",
                    (strategy_id,),
                ).fetchone()
            current_stage = requested_stage(row["stage"]) if row else ""
        except Exception:
            current_stage = ""
        if _stage_rank[recommended_target] >= _stage_rank.get(current_stage, -1):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Dethrone recommendation must demote: '{recommended_target}' is not below "
                    f"the strategy's current stage '{current_stage or 'unknown'}'"
                ),
            )

    reason = body.reason or f"Operator approved dethrone recommendation (approval #{approval['id']})"
    try:
        from forven.brain import transition_stage

        transition = transition_stage(
            strategy_id,
            recommended_target,
            reason=reason,
            actor="ui",
            force=True,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to apply dethrone recommendation: {exc}") from exc

    _require_applied_stage(transition, recommended_target, action="Dethrone")
    clear_dethrone_cooldown(strategy_id)
    return {
        "strategy_id": strategy_id,
        "target_stage": recommended_target,
        "transition": transition,
    }


def _apply_promotion_approval(
    approval: Mapping[str, object],
    body: ApprovalDecisionBody,
) -> dict[str, object]:
    """Review only the requested promotion. Direct live requests remain blocked."""
    payload = _approval_payload(approval)
    strategy_id, recommended_target = _reviewed_strategy_target(approval, action="Promotion")
    if recommended_target not in {"paper", "live_graduated"}:
        raise HTTPException(status_code=400, detail="This promotion target is no longer supported. Request a new review.")
    if recommended_target == "live_graduated":
        # Validate legacy confirmation fields for compatibility. Never change
        # a live cap before a decision, including a refusal or stale request.
        from forven.exchange.risk import validate_go_live_confirmation

        go_live_error = validate_go_live_confirmation(body.confirm, body.live_notional_ceiling_usd)
        if go_live_error:
            raise HTTPException(status_code=400, detail=go_live_error)

    reason = body.reason or f"Operator approved promotion (approval #{approval['id']})"
    try:
        from forven.brain import transition_stage

        transition = transition_stage(
            strategy_id,
            recommended_target,
            reason=reason,
            actor="ui",
            force=False,
            skip_approval_gate=True,
            evidence={"promotion_approval": {"id": approval["id"], "payload": payload}},
        )
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"Failed to apply promotion: {exc}"
        ) from exc

    _require_applied_stage(transition, recommended_target, action="Promotion")
    return {
        "strategy_id": strategy_id,
        "target_stage": recommended_target,
        "transition": transition,
    }


def _apply_skill_update_proposal(
    approval: Mapping[str, object],
    body: ApprovalDecisionBody,
) -> dict[str, object]:
    """Apply an approved Brain-proposed edit to a quant skill.

    Re-uses :func:`forven.quant_skills.write_skill` which transparently bumps
    the version and writes a `quant_skills_history` row. Confidence and
    sample_size are NOT mutated — those flow only via outcome closure.
    """
    from forven import quant_skills as qs

    payload = _approval_payload(approval)
    skill_name = str(payload.get("skill_name") or approval.get("target_id") or "").strip()
    if not skill_name:
        raise HTTPException(status_code=400, detail="Skill update approval missing skill_name")

    skill = qs.read_skill(skill_name)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_name}' not found")

    proposed_description = payload.get("proposed_description")
    if isinstance(proposed_description, str) and proposed_description.strip():
        skill.description = proposed_description.strip()

    for bullet in payload.get("add_what_works") or []:
        text = str(bullet).strip()
        if text and text not in skill.what_works:
            skill.what_works.append(text)
    for bullet in payload.get("add_what_doesnt_work") or []:
        text = str(bullet).strip()
        if text and text not in skill.what_doesnt_work:
            skill.what_doesnt_work.append(text)

    metadata_updates = payload.get("metadata_updates") or {}
    if isinstance(metadata_updates, Mapping):
        for key, value in metadata_updates.items():
            sk = str(key)
            if sk in ("confidence", "sample_size"):
                continue
            skill.metadata[sk] = str(value) if value is not None else ""

    prior_version = skill.version
    skill.parent_version = prior_version
    skill.version = prior_version + 1
    rationale = str(payload.get("rationale") or "operator-approved skill update")[:200]
    skill.change_summary = f"Approved skill update (approval #{approval['id']}): {rationale}"

    try:
        qs.write_skill(
            skill,
            evidence_task_id=None,
            created_by=f"operator:{body.actor or 'operator'}",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"Failed to apply skill update: {exc}"
        ) from exc

    return {
        "skill_name": skill_name,
        "previous_version": prior_version,
        "new_version": skill.version,
    }


def _apply_regime_champion_promotion(
    approval: Mapping[str, object],
    body: ApprovalDecisionBody,
) -> dict[str, object]:
    payload = _approval_payload(approval)
    if not payload.get("container_payloads") or not payload.get("model_version_id"):
        raise HTTPException(status_code=400, detail="Champion promotion approval missing required payload data")

    try:
        from forven.lab_db import apply_champion_promotion

        result = apply_champion_promotion(int(approval["id"]), dict(payload))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to apply champion promotion: {exc}") from exc

    return result


def create_approval(
    approval_type: str,
    target_type: str = "strategy",
    target_id: str | None = None,
    requested_status: str | None = None,
    status: str = "pending_approval",
    actor: str | None = None,
    reason: str | None = None,
    payload: object | None = None,
    feedback: str | None = None,
    decision: str | None = None,
    error: str | None = None,
    owner: str = "ceo",
    conn: sqlite3.Connection | None = None,
) -> int:
    """Create an approval request and return its ID.

    Phase 5 / P5-T04: also writes ``expires_at`` based on per-category default
    deadlines from approval-mode settings, and triggers smart classification
    if the category is in ``smart`` mode (best-effort — failures don't block
    the insert).

    This is the WORKFLOW entry point. It used to live in ``forven.db`` and
    reached back up into this module (and approval_modes / smart_approval /
    models) through function-local imports; the storage layer decided approvals
    and called the HTTP-layer handler. It now sits where it belongs, writing
    through the ``forven.db.insert_approval`` storage primitive.
    ``forven.db.create_approval`` remains as a deprecated shim that delegates
    here so existing importers keep working.
    """
    if experiment_review_active(actor) or is_experiment_review(owner):
        raise ValueError("Experiment reviewers cannot request or own approvals.")
    norm_type = approval_type.strip().lower()

    # Phase 5: compute expires_at from deadline settings.
    expires_at = None
    try:
        hours = approval_modes.get_deadline_hours(norm_type)
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    except Exception:
        expires_at = None

    approval_id = insert_approval(
        norm_type,
        target_type=target_type,
        target_id=target_id,
        requested_status=requested_status,
        status=status,
        actor=actor,
        reason=reason,
        payload=payload,
        feedback=feedback,
        decision=decision,
        error=error,
        owner=owner,
        expires_at=expires_at,
        conn=conn,
    )

    # Phase 5: apply smart-approval mode best-effort. Errors don't bubble.
    #
    # Only run auto-apply when create_approval owns the transaction (conn is
    # None, so the insert above is already committed). When a caller passes its
    # own conn the row is still uncommitted and the caller may be holding the
    # WAL write lock across a larger transaction -- e.g. transition_stage's
    # promotion gate, which reaches here via brain._queue_dethrone_approval.
    # Auto-apply opens *separate* connections (apply_smart_decision /
    # post_approve_approval) whose writes would block on that held lock up to
    # the 60s busy_timeout. Defer to the caller: it commits, and any auto-apply
    # happens later outside the lock.
    if conn is None:
        try:
            mode = approval_modes.get_mode(norm_type)
            if mode == "smart":
                smart_approval.apply_smart_decision(approval_id, "smart")
            elif mode == "off" and approval_modes.is_off_allowed(norm_type):
                # Direct auto-approve with no classifier — only for safe categories.
                try:
                    post_approve_approval(
                        int(approval_id),
                        ApprovalDecisionBody(
                            actor="system:approval_mode_off",
                            feedback=f"Auto-approved (mode=off) for safe category {norm_type}",
                        ),
                    )
                    mark_approval_auto_approved(int(approval_id))
                except Exception:
                    pass
        except Exception:
            # Mode-application failure must never block the approval insert.
            pass

    return approval_id


def get_approvals_list(
    status: str | None = None,
    approval_type: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    owner: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, object]]:
    rows = list_approvals(
        status=status,
        approval_type=approval_type,
        target_type=target_type,
        target_id=target_id,
        owner=owner,
        limit=max(1, min(limit, 500)),
        offset=max(0, offset),
    )
    if str(status or "").strip().lower() == "pending_approval":
        # Present legacy task reviews in the current decision queue without
        # rewriting the stored receipt or changing the unfiltered history.
        for row in rows:
            if row.get("status") in ("pending", "in_progress"):
                row["status"] = "pending_approval"
    return _augment_approval_rows(rows)


def _strategy_approval_context(target_id: str) -> dict[str, object] | None:
    """Live decision context for a strategy-targeted approval.

    Fail-soft by contract: any error returns None — the context endpoint must
    never break because a strategy row or its metrics blob is unhealthy.
    """
    strategy_id = str(target_id or "").strip()
    if not strategy_id:
        return None
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT id, display_id, name, display_name, symbol, timeframe, stage, "
                "stage_changed_at, metrics FROM strategies WHERE id = ?",
                (strategy_id,),
            ).fetchone()
            if not row:
                return None

            sharpe = None
            try:
                metrics = json.loads(row["metrics"]) if row["metrics"] else {}
                if isinstance(metrics, dict):
                    for key in ("sharpe", "sharpe_ratio"):
                        if metrics.get(key) is not None:
                            sharpe = float(metrics[key])
                            break
            except Exception:
                sharpe = None

            history: dict[str, object] = {
                "pending": 0,
                "approved": 0,
                "denied": 0,
                "expired": 0,
                "last_denied_at": None,
            }
            for hist_row in conn.execute(
                "SELECT LOWER(status) AS s, COUNT(*) AS c, MAX(decided_at) AS last_decided "
                "FROM approvals WHERE approval_type = ? AND target_type = 'strategy' "
                "AND LOWER(COALESCE(target_id, '')) = LOWER(?) GROUP BY LOWER(status)",
                (_DETHRONE_APPROVAL_TYPE, strategy_id),
            ):
                status = str(hist_row["s"] or "")
                if status == "pending_approval":
                    status = "pending"
                if status in history:
                    history[status] = int(hist_row["c"])
                if status == "denied":
                    history["last_denied_at"] = hist_row["last_decided"]

        cooldown_state = get_dethrone_cooldown_state(strategy_id)
        active_until = dethrone_cooldown_active_until(strategy_id)
        return {
            "strategy": {
                "id": row["id"],
                "display_id": row["display_id"],
                "name": row["name"],
                "display_name": row["display_name"],
                "symbol": row["symbol"],
                "timeframe": row["timeframe"],
                "stage": row["stage"],
                "stage_changed_at": row["stage_changed_at"],
                "sharpe": sharpe,
            },
            "dethrone_history": history,
            "cooldown": {
                "active": active_until is not None,
                "until": active_until,
                "deny_count": cooldown_state.get("deny_count", 0),
            },
        }
    except Exception:
        return None


def get_approval_context(approval_id: int) -> dict[str, object]:
    approval = get_approval(approval_id)
    if not approval:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")

    enriched = _augment_approval_rows([approval])[0]
    linked_task = enriched.get("linked_task")
    troubleshoot_task = enriched.get("troubleshoot_task")
    strategy_context = None
    if str(approval.get("target_type") or "").strip().lower() == "strategy":
        strategy_context = _strategy_approval_context(str(approval.get("target_id") or ""))
    return {
        "approval": enriched,
        "linked_task": linked_task,
        "troubleshoot_task": troubleshoot_task,
        "linked_task_detail": _task_detail(linked_task if isinstance(linked_task, Mapping) else None),
        "troubleshoot_task_detail": _task_detail(troubleshoot_task if isinstance(troubleshoot_task, Mapping) else None),
        "strategy_context": strategy_context,
        "recommended_mode": _recommended_mode(
            enriched,
            linked_task if isinstance(linked_task, Mapping) else None,
            troubleshoot_task if isinstance(troubleshoot_task, Mapping) else None,
        ),
    }


def post_troubleshoot_approval(
    approval_id: int,
    body: ApprovalTroubleshootBody | None = None,
) -> dict[str, object]:
    approval = get_approval(approval_id)
    if not approval:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")

    linked_task = _linked_task_map([approval]).get(approval_id)
    if linked_task is None:
        raise HTTPException(status_code=400, detail=f"Approval {approval_id} is not linked to an executable task")

    agent_id = str((body.agent_id if body is not None else "full-stack-engineer") or "full-stack-engineer").strip()
    if not _approval_agent_exists(agent_id):
        raise HTTPException(status_code=400, detail=f"Troubleshoot agent not found: {agent_id}")

    existing_task = _approval_troubleshoot_task_map([approval_id]).get(approval_id)
    if existing_task is not None and str(existing_task.get("status") or "").strip().lower() != "failed":
        return {
            "ok": True,
            "approval_id": approval_id,
            "agent_id": agent_id,
            "created": False,
            "task": existing_task,
        }

    task_title = _build_troubleshoot_task_title(approval, linked_task)
    task_description = _build_troubleshoot_task_description(approval, linked_task)
    task_input = {
        "approval_id": approval_id,
        "approval_type": approval.get("approval_type"),
        "approval_reason": approval.get("reason"),
        "approval_payload": _approval_payload(approval),
        "linked_task_id": linked_task.get("id"),
        "linked_task_display_id": linked_task.get("display_id"),
        "linked_task_type": linked_task.get("type"),
        "linked_task_status": linked_task.get("status"),
        "strategy_id": linked_task.get("strategy_id"),
        "diagnosis_only": True,
        "requested_by": "operator",
    }
    with get_db() as conn:
        if agent_task_is_mission(conn, linked_task.get("id")):
            raise HTTPException(409, "Use Missions to inspect this task.")
        task_id, _task_display_id = create_task_container(
            conn=conn,
            agent_id=agent_id,
            task_type="approval_troubleshoot",
            title=task_title,
            description=task_description,
            input_data=task_input,
            strategy_id=str(linked_task.get("strategy_id") or "").strip() or None,
            priority=max(int(linked_task.get("priority") or 0), 1),
            source="user",
        )
        row = conn.execute(
            f"SELECT {_TASK_SUMMARY_COLUMNS} FROM agent_tasks WHERE id = ?",
            (int(task_id),),
        ).fetchone()

    task = _task_row_to_summary(dict(row) if row is not None else None)
    if task is None:
        raise HTTPException(status_code=500, detail=f"Could not load troubleshoot task for approval {approval_id}")

    log_activity(
        "info",
        "operator",
        f"Task queued for approval troubleshoot {task.get('display_id')}: approval #{approval_id}",
        {
            "approval_id": approval_id,
            "task_id": int(task["id"]),
            "task_display_id": task.get("display_id"),
            "linked_task_display_id": linked_task.get("display_id"),
            "agent_id": agent_id,
        },
    )
    return {
        "ok": True,
        "approval_id": approval_id,
        "agent_id": agent_id,
        "created": True,
        "task": task,
    }


def _refuse_retired_action(approval: Mapping[str, object]) -> None:
    """An old review cannot resume an execution task or grant live authority."""
    from forven.roster import LEGACY_REVIEW_STAGES

    kind = str(approval.get("approval_type") or "").strip().lower()
    payload = _approval_payload(approval)
    targets = (approval.get("requested_status"), payload.get("requested_status"), payload.get("recommended_target_stage"))
    if kind == "deploy_strategy" or (
        kind in {_PROMOTION_APPROVAL_TYPE, _DETHRONE_APPROVAL_TYPE}
        and any(str(target or "").strip().lower() in LEGACY_REVIEW_STAGES for target in targets)
    ):
        raise HTTPException(
            status_code=409,
            detail="This deployment request is retired. Deny it and review current validation on the strategy page.",
        )

    # Use exactly the value SQLite receives on apply. A numeric string such
    # as "1.0" resolves to task 1 even though int("1.0") would fail.
    task_id = payload.get("task_id")
    display_id = str(payload.get("task_display_id") or "").strip()
    if task_id is not None or display_id:
        if task_id is not None and (
            not isinstance(task_id, (str, int, float))
            or isinstance(task_id, bool)
            or isinstance(task_id, int) and not (0 < task_id < 2**63)
        ):
            raise HTTPException(409, "Invalid task reference. Refresh Approvals and review the original task.")
        with get_db() as conn:
            if task_id is not None:
                task = conn.execute("SELECT agent_id,type FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            else:
                task = conn.execute("SELECT agent_id,type FROM agent_tasks WHERE display_id=?", (display_id,)).fetchone()
            if task and agent_task_is_retired(conn, task["agent_id"], task["type"]):
                raise HTTPException(
                    status_code=409,
                    detail="This agent task is retired. Deny the request and check Live Trades for unresolved orders.",
                )


def _promotion_targets_live(approval: Mapping[str, object]) -> bool:
    payload = _approval_payload(approval)
    target = str(
        payload.get("recommended_target_stage")
        or payload.get("requested_status")
        or approval.get("requested_status")
        or ""
    ).strip().lower()
    return requested_stage(target) == "live_graduated"


def _decision_conflict(approval_id: int) -> HTTPException:
    # Expiry opens its own writer. Only run after the decision rolled back.
    expire_overdue_approvals(approval_id)
    return HTTPException(
        status_code=409,
        detail=f"Request #{approval_id} changed or expired. Refresh decisions and review the current request.",
    )


def _update_open_request(approval_id: int, **changes: Any) -> dict | None:
    """A stale browser or an overdue scheduler must never authorize a decision."""
    if experiment_review_active(changes.get("actor")) or is_experiment_review(changes.get("owner")):
        raise HTTPException(status_code=403, detail="Experiment reviewers cannot own or decide approvals.")
    try:
        return update_approval(
            approval_id,
            expected_current_status=_OPEN_REQUEST_STATES,
            require_unexpired=True,
            **changes,
        )
    except ApprovalTransitionConflict as exc:
        raise _decision_conflict(approval_id) from exc


def _current_approval_task(conn: sqlite3.Connection, approval: Mapping[str, object]) -> sqlite3.Row:
    """Resolve every supplied reference to the same blocked task and current owner."""
    task = approval_task_row(conn, approval)
    if not task or task["enabled"] != 1 or task["status"] != "blocked" or task["dismissed_at"] is not None:
        raise ApprovalTransitionConflict("The original task or agent changed.")
    if agent_task_is_mission(conn, task["id"]):
        raise HTTPException(409, "Use Missions to control a directed comparison.")
    if agent_task_is_retired(conn, task["agent_id"], task["type"]):
        raise HTTPException(409, "This agent task is retired. Check Live Trades for unresolved orders.")
    if tool_outcome_unknown(conn, task["id"]) or unresolved_agent_call(conn, task["id"]):
        raise HTTPException(409, "Reconcile interrupted tool or provider work before deciding this task.")
    return task


def _apply_task_decision(
    approval_id: int, approval: dict, body: ApprovalDecisionBody, *, manual: bool,
) -> dict[str, object]:
    """Commit the decision, task transition and any callback as one receipt."""
    if experiment_review_active(body.actor):
        raise HTTPException(status_code=403, detail="Experiment reviewers cannot decide approvals.")
    note = body.feedback or body.reason or "Completed manually by the user"
    try:
        with get_db_immediate() as conn:
            if get_approval(approval_id, conn=conn) != approval:
                raise ApprovalTransitionConflict("The request changed during review.")
            update_approval(
                approval_id, status="approved", actor=body.actor or ("user" if manual else "operator"),
                decision="completed_by_user" if manual else "approved", feedback=body.feedback,
                reason=body.reason or ("Completed manually by the user" if manual else None),
                expected_current_status=_OPEN_REQUEST_STATES, require_unexpired=True, conn=conn,
            )
            task = _current_approval_task(conn, approval)
            task_id, display_id = task["id"], task["display_id"]
            details = {"approval_id": approval_id, "task_id": task_id, "task_display_id": display_id}
            review = latest_task_approval(conn, task_id, display_id)
            if review and review["status"] in _OPEN_REQUEST_STATES:
                if manual:
                    raise HTTPException(409, "Resolve the other open reviews before completing this task manually.")
                log_activity(
                    "info", "operator", f"Approval {approval_id} recorded. Task {display_id or task_id} still awaits review.",
                    details, conn=conn,
                )
                return {"ok": True, **details, "status": "approved"}
            if not review or review["status"] != "approved" or (
                review["id"] != approval_id and review["decision"] == "completed_by_user"
            ):
                raise ApprovalTransitionConflict("A newer decision prevents this task from resuming.")
            changed = conn.execute(
                """UPDATE agent_tasks SET status=?, error=NULL, completed_at=?,
                          output_data=COALESCE(?, output_data)
                   WHERE id=? AND agent_id=? AND status='blocked' AND dismissed_at IS NULL""",
                ("done" if manual else "pending",
                 datetime.now(timezone.utc).isoformat() if manual else None,
                 json.dumps({"completed_by": "user", "note": note}) if manual else None,
                 task_id, task["agent_id"]),
            ).rowcount
            if changed != 1:
                raise ApprovalTransitionConflict("The task is no longer awaiting a decision.")
            if not manual and task["retry_at"] is None:
                record_queue_reentry(conn, task_id)
            message = f"Task queued after approval {approval_id}: {display_id or task_id}"
            if manual:
                message = f"User completed task {display_id or task_id} (approval {approval_id})"
                create_pending_task(
                    conn, "brain_invoke",
                    {
                        "source": "user_action", "channel": "general", "approval_id": approval_id,
                        "agent_task_id": task_id, "agent_id": task["agent_id"],
                        "message": (
                            f"The user (operator) just completed task '{task['title']}' "
                            f"({display_id or task_id}) manually. Note from user: {note}. "
                            "Review the COMPLETED AGENT TASKS section and take any necessary next steps."
                        ),
                    },
                    priority=1, source="user",
                )
            log_activity("info", "operator", message, {**details, "note": note} if manual else details, conn=conn)
    except ApprovalTransitionConflict as exc:
        raise _decision_conflict(approval_id) from exc
    return {"ok": True, **details, "status": "approved"}


def _is_task_review(approval: Mapping[str, object], approval_type: str) -> bool:
    return approval_type not in NON_TASK_DECISIONS and (
        approval_type == "task_approval" or approval.get("target_type") == "task"
        or bool({"task_id", "task_display_id"}.intersection(_approval_payload(approval)))
    )


def post_approve_approval(approval_id: int, body: ApprovalDecisionBody) -> dict[str, object]:
    """Approve an approval and apply it.

    APPROVE-STRAND-1: the row is claimed as 'approved' before the apply runs (so
    two concurrent clicks can't both apply), and is put back to its previous
    status if the apply fails. A mistyped GO LIVE used to leave the row
    'approved' with nothing applied, which the Brain treats as an active
    approval, so the strategy was left with nothing for the operator to click.
    """
    approval = get_approval(approval_id)
    if not approval:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")
    _refuse_retired_action(approval)
    approval_type = str(approval.get("approval_type") or "").strip().lower()
    previous_status = str(approval.get("status") or "pending_approval")
    if _is_task_review(approval, approval_type):
        return _apply_task_decision(approval_id, approval, body, manual=False)

    # Validate the GO LIVE ceremony before claiming the row at all.
    if approval_type == _PROMOTION_APPROVAL_TYPE and _promotion_targets_live(approval):
        from forven.exchange.risk import validate_go_live_confirmation

        go_live_error = validate_go_live_confirmation(body.confirm, body.live_notional_ceiling_usd)
        if go_live_error:
            raise HTTPException(status_code=400, detail=go_live_error)

    updated = _update_open_request(
        approval_id,
        status="approved",
        actor=body.actor or "operator",
        decision="approved",
        feedback=body.feedback,
        reason=body.reason,
    )

    try:
        return _apply_approved_decision(approval_id, approval, approval_type, body, updated)
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        try:
            reopen_approval_after_failed_apply(
                approval_id, previous_status, f"apply failed: {detail}"
            )
        except Exception:
            # The original failure is what the operator needs to see.
            pass
        raise


def _apply_approved_decision(
    approval_id: int,
    approval: Mapping[str, object],
    approval_type: str,
    body: ApprovalDecisionBody,
    updated: Mapping[str, object] | None,
) -> dict[str, object]:
    if approval_type == _DETHRONE_APPROVAL_TYPE:
        dethrone_result = _apply_dethrone_recommendation(approval, body)
        log_activity(
            "info",
            "operator",
            f"Dethrone recommendation approved for {dethrone_result['strategy_id']}",
            {
                "approval_id": approval_id,
                "strategy_id": dethrone_result["strategy_id"],
                "target_stage": dethrone_result["target_stage"],
            },
        )
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": updated["status"] if updated else "approved",
            "strategy_id": dethrone_result["strategy_id"],
            "target_stage": dethrone_result["target_stage"],
        }

    if approval_type == _PROMOTION_APPROVAL_TYPE:
        promotion_result = _apply_promotion_approval(approval, body)
        log_activity(
            "info",
            "operator",
            f"Promotion approved for {promotion_result['strategy_id']} → {promotion_result['target_stage']}",
            {
                "approval_id": approval_id,
                "strategy_id": promotion_result["strategy_id"],
                "target_stage": promotion_result["target_stage"],
            },
        )
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": updated["status"] if updated else "approved",
            "strategy_id": promotion_result["strategy_id"],
            "target_stage": promotion_result["target_stage"],
        }

    if approval_type == _SKILL_UPDATE_APPROVAL_TYPE:
        skill_result = _apply_skill_update_proposal(approval, body)
        log_activity(
            "info",
            "operator",
            f"Skill update approved for {skill_result['skill_name']} "
            f"(v{skill_result['previous_version']} \u2192 v{skill_result['new_version']})",
            {
                "approval_id": approval_id,
                "skill_name": skill_result["skill_name"],
                "previous_version": skill_result["previous_version"],
                "new_version": skill_result["new_version"],
            },
        )
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": updated["status"] if updated else "approved",
            **skill_result,
        }

    if approval_type == _REGIME_CHAMPION_APPROVAL_TYPE:
        promotion_result = _apply_regime_champion_promotion(approval, body)
        log_activity(
            "info",
            "operator",
            f"Regime champion promotion approved (approval #{approval_id}): "
            f"{promotion_result['containers_persisted']} container(s) updated",
            {
                "approval_id": approval_id,
                "model_version_id": promotion_result.get("model_version_id"),
                "champion_changes": promotion_result.get("champion_changes"),
            },
        )
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": updated["status"] if updated else "approved",
            **promotion_result,
        }

    return {
        "ok": True,
        "approval_id": approval_id,
        "status": updated["status"] if updated else "approved",
        "task_id": None,
        "task_display_id": None,
    }


def _deny_task_review(
    approval_id: int, approval: dict, body: ApprovalDecisionBody,
) -> dict[str, object]:
    """Close an open review and its original blocked task in one transaction."""
    if experiment_review_active(body.actor):
        raise HTTPException(status_code=403, detail="Experiment reviewers cannot decide approvals.")
    try:
        with get_db_immediate() as conn:
            if get_approval(approval_id, conn=conn) != approval:
                raise ApprovalTransitionConflict("The request changed during review.")
            update_approval(
                approval_id, status="denied", actor=body.actor or "operator", decision="denied",
                feedback=body.feedback, reason=body.reason, expected_current_status=_OPEN_REQUEST_STATES,
                require_unexpired=True, conn=conn,
            )
            # Obsolete requests may still be dismissed. Never change a
            # reassigned task, a mission or a task awaiting reconciliation.
            try:
                task = _current_approval_task(conn, approval)
            except ApprovalTransitionConflict:
                task = None
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                task = None
            if task is not None:
                reason = body.feedback or body.reason or "Denied by operator"
                conn.execute(
                    "UPDATE agent_tasks SET status='failed', error=? WHERE id=? AND status='blocked'",
                    (f"Denied: {reason}"[:500], task["id"]),
                )
                log_activity(
                    "info", "operator", f"Denied task {task['display_id'] or task['id']} (approval {approval_id})",
                    conn=conn,
                )
    except ApprovalTransitionConflict as exc:
        raise _decision_conflict(approval_id) from exc
    return {"ok": True, "approval_id": approval_id, "status": "denied"}


def post_deny_approval(approval_id: int, body: ApprovalDecisionBody) -> dict[str, object]:
    approval = get_approval(approval_id)
    if not approval:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")
    approval_type = str(approval.get("approval_type") or "").strip().lower()

    if _is_task_review(approval, approval_type):
        return _deny_task_review(approval_id, approval, body)

    updated = _update_open_request(
        approval_id,
        status="denied",
        actor=body.actor or "operator",
        decision="denied",
        feedback=body.feedback,
        reason=body.reason,
    )

    if approval_type == _DETHRONE_APPROVAL_TYPE:
        payload = _approval_payload(approval)
        strategy_id = str(payload.get("strategy_id") or approval.get("target_id") or "").strip()
        cooldown_state = record_dethrone_deny(strategy_id)
        log_activity(
            "info",
            "operator",
            f"Dethrone recommendation denied for {strategy_id or 'unknown strategy'}",
            {
                "approval_id": approval_id,
                "strategy_id": strategy_id,
                "cooldown_until": cooldown_state.get("until"),
                "deny_count": cooldown_state.get("deny_count"),
                "feedback": body.feedback,
                "reason": body.reason,
            },
        )
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": updated["status"] if updated else "denied",
            "strategy_id": strategy_id or None,
            "cooldown_until": cooldown_state.get("until"),
            "deny_count": cooldown_state.get("deny_count"),
        }

    if approval_type == _REGIME_CHAMPION_APPROVAL_TYPE:
        payload = _approval_payload(approval)
        model_version_id = str(payload.get("model_version_id") or approval.get("target_id") or "")
        log_activity(
            "info",
            "operator",
            f"Regime champion promotion denied (approval #{approval_id}), containers unchanged",
            {
                "approval_id": approval_id,
                "model_version_id": model_version_id,
                "champion_changes": payload.get("champion_changes"),
                "reason": body.reason,
                "feedback": body.feedback,
            },
        )
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": updated["status"] if updated else "denied",
            "model_version_id": model_version_id,
        }

    return {
        "ok": True,
        "approval_id": approval_id,
        "status": updated["status"] if updated else "denied",
    }


def post_revise_approval(approval_id: int, body: ApprovalDecisionBody) -> dict[str, object]:
    approval = get_approval(approval_id)
    if not approval:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")

    updated = _update_open_request(
        approval_id,
        status="revised",
        actor=body.actor or "operator",
        feedback=body.feedback,
        reason=body.reason,
    )

    log_activity("info", "operator", f"Revised approval {approval_id} with feedback")

    return {
        "ok": True,
        "approval_id": approval_id,
        "status": updated["status"] if updated else "revised",
    }


def post_handoff_approval(approval_id: int, body: ApprovalHandoffBody) -> dict[str, object]:
    approval = get_approval(approval_id)
    if not approval:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")

    updated = _update_open_request(
        approval_id,
        owner=body.to_owner,
        reason=body.reason,
    )

    if not updated:
        raise HTTPException(status_code=400, detail="Failed to handoff approval")

    log_activity("info", "operator", f"Handed off approval {approval_id} to {body.to_owner}")

    return {
        "ok": True,
        "approval_id": approval_id,
        "owner": updated["owner"],
    }


def post_user_complete_approval(approval_id: int, body: ApprovalDecisionBody) -> dict[str, object]:
    """Mark the linked task as done by the user and notify the Brain."""
    approval = get_approval(approval_id)
    if not approval:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")
    _refuse_retired_action(approval)

    if str(approval.get("approval_type") or "").strip().lower() in NON_TASK_DECISIONS:
        raise HTTPException(
            status_code=409,
            detail="This request requires a decision. Open Agents and approve or deny it there.",
        )
    return _apply_task_decision(approval_id, approval, body, manual=True)


def expire_overdue_approvals(approval_id: int | None = None) -> int:
    """Mark approvals past ``expires_at`` as ``status='expired'``.

    Phase 5 / P5-T07: called from the scheduler sweep so a stale pending
    approval doesn't sit in the queue forever. Returns the number of rows
    transitioned. Best-effort — failures are swallowed.
    """
    try:
        with get_db() as conn:
            # Legacy task requests use the same open states as the decision
            # writer. Expiry records no approval and never queues a task.
            cur = conn.execute(
                "UPDATE approvals SET status = 'expired', "
                "decided_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'), "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now') "
                f"WHERE {PENDING_APPROVAL_SQL} "
                "AND expires_at IS NOT NULL "
                "AND expires_at <> '' "
                "AND julianday(expires_at) <= julianday('now') "
                "AND (? IS NULL OR id = ?)",
                (approval_id, approval_id),
            )
            return cur.rowcount or 0
    except Exception:
        return 0


__all__ = [
    "expire_overdue_approvals",
    "get_approval_context",
    "get_approvals_list",
    "post_approve_approval",
    "post_deny_approval",
    "post_handoff_approval",
    "post_revise_approval",
    "post_troubleshoot_approval",
    "post_user_complete_approval",
]
