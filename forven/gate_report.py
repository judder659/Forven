"""One read-only view of strategy evidence for CLI, MCP and in-app agents."""

from typing import Any

from forven.pipeline_explain import explain_strategy
from forven.strategies.execution_check import execution_feedback


def _blocker(item: dict[str, Any]) -> dict[str, Any]:
    action = item.get("action") or {}
    return {
        "id": item.get("check") or item.get("step") or item["source"],
        "reason_code": item["code"], "message": item["reason"], "kind": item["kind"],
        "actionable": action.get("key"), "action": action.get("label"),
        **({"retryable": item["retryable"]} if isinstance(item.get("retryable"), bool) else {}),
        "validation_steps": item.get("validation_steps") or [],
        "validation_reruns": item.get("validation_reruns") or {},
        "source": item["source"], "severity": "block" if item["kind"] == "merit" else "hold",
    }


def strategy_gate_report(strategy_id: str) -> dict[str, Any]:
    """Use the dashboard's current dry run. A pass never authorizes live orders."""
    payload = explain_strategy(strategy_id)
    if not payload.get("ok"):
        reason = payload.get("detail") or "Check the strategy ID and retry."
        return {**payload, "promotion_ready": None, "agent_may_promote": False, "next_actions": [reason]}
    card = payload["strategy"]
    status = card["status"]
    stage = card["pipeline_stage"]
    target = (card.get("next_transition") or {}).get("to_stage")
    ready = card["promotable"]
    if card["pending_approval"] or status == "awaiting_operator":
        ready = False
    blockers = [_blocker(b) for b in card["blockers"] if b["kind"] != "advisory"]
    # A work item can be blocked for days without a single negative verdict.
    # Only a measured rejection is feedback against the research hypothesis.
    failed = [b for b in blockers if b["kind"] == "merit"]
    primary = blockers[0] if blockers else {}
    workflow = (card.get("workflow") or {}).get("status")
    manual = (
        status == "awaiting_operator"
        or (workflow in {"blocked_runtime", "blocked_data"} and primary.get("retryable") is False)
        or (workflow == "failed_gate" and not failed)
    )
    code = primary.get("reason_code") or card.get("gate_reason_code")
    if card["pending_approval"]:
        code = "operator_approval_required"
    execution = execution_feedback(card["id"], card["stage"])
    execution_action = (execution or {}).get("next_action")
    action = card.get("next_action")
    queue = (execution or {}).get("paper_revalidation") or {}
    if not card["pending_approval"] and execution_action:
        if queue.get("status") in {"queued", "running", "retry", "held"}:
            # A manual replay while the engine recheck owns the work would
            # duplicate it. Preserve the probation checklist under blockers.
            action = execution_action
            manual = manual or queue["status"] == "held"
        elif card["stage"] in {"live_graduated", "deployed", "live"} and execution_action["key"] == "review_execution":
            action = execution_action
            manual = True
    action = action or execution_action
    actions = [action["label"]] if action else []
    if execution_action and execution_action != action:
        actions.append(execution_action["label"])
    if workflow == "failed_gate" and not failed:
        actions.append("This workflow ended without a measured rejection. Ask the operator to review it before retrying.")
    if card.get("testing_notice"):
        actions.append(card["testing_notice"])
    evidence = card["evidence"]
    data = evidence.get("data_readiness")
    if data and data["verdict"] != "ready" and data.get("summary"):
        actions.insert(0, data["summary"])
    if target == "probation":
        actions.append("Live probation risks real capital. Leave admission to the operator or authorized watchdog.")
    elif target == "live_graduated":
        actions.append("Only the operator or authorized watchdog can graduate probation to full live size.")
    steps = card["readiness_steps"]
    for step in steps:
        if step.get("status") == "passed" and "strict artifact verdict" in str(step.get("detail")):
            actions.append(step["detail"])
    latest = None
    if evidence.get("last_backtest_id"):
        latest = {"result_id": evidence["last_backtest_id"], "created_at": evidence.get("last_backtest_at")}
    return {
        "ok": True, "generated_at": payload["generated_at"],
        "strategy_id": card["id"], "stage": card["stage"], "pipeline_stage": stage, "status": status,
        "lifecycle_status": card.get("lifecycle_status"), "workflow": card.get("workflow"),
        "strategy": {key: card[key] for key in ("id", "display_id", "name", "type", "symbol", "timeframe", "stage")},
        "target_stage": target, "gate_reason": card["gate_reason"], "promotion_ready": ready,
        "gate_reason_code": code, "manual_action_required": manual, "execution": execution,
        **{key: card[key] for key in ("profitability_deferred", "testing_notice") if key in card},
        "agent_may_promote": ready is True and status == "ready" and target in {"gauntlet", "paper"} and not blockers,
        "readiness": {"ready": ready, "steps": steps, "strategy_id": card["id"]},
        "blockers": blockers, "failed_gates": failed, "latest_gate_failure": failed[0] if failed else None,
        "untestable_code": card["untestable_code"], "comparisons": card["comparisons"],
        "pending_approval": card["pending_approval"], "last_rejection": card["last_rejection"],
        "latest_result": latest, "gauntlet": card["gauntlet"], "evidence": evidence,
        "data_readiness": data, "next_action": action, "next_actions": actions,
    }
