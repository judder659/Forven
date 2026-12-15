"""Read the server's current gate verdict without imposing client-side policy."""

from __future__ import annotations

from typing import Any, Callable

from forven.agent.paths import route_id


def fetch_gate_report(get: Callable[..., Any], strategy_id: str) -> dict[str, Any]:
    """One request on current servers. Never mask an outage with an older readiness check."""
    sid = str(strategy_id or "").strip()
    if not sid:
        raise ValueError("A strategy ID is required")
    key = route_id(sid)
    try:
        report = get(f"/api/lifecycle/strategies/{key}/gate-report")
    except Exception as exc:
        # The stdlib agent and MCP use different HTTP clients. Only an absent
        # route, never a 403, timeout or server error, can indicate an older API.
        status = getattr(exc, "status", None) or getattr(getattr(exc, "response", None), "status_code", None)
        if status not in {404, 405}:
            raise
        report = None
    if isinstance(report, dict) and "ok" in report:
        if (
            report.get("strategy_id") != sid
            or type(report.get("ok")) is not bool
            or type(report.get("agent_may_promote")) is not bool
        ):
            raise ValueError("The gate report did not match the requested strategy. Refresh Forven and retry.")
        return report
    if report and not (isinstance(report, dict) and "steps" in report):
        raise ValueError("Unrecognized gate response. Check that Forven is up to date.")
    return _legacy_report(get, sid, key)


def _legacy_report(get: Callable[..., Any], sid: str, key: str) -> dict[str, Any]:
    """Read older releases during staged upgrades. Never authorize a write from this shape."""
    container = get(f"/api/strategies/{key}/container")
    if not isinstance(container, dict):
        raise ValueError("Missing strategy container. Refresh Forven and retry.")
    stage = ""
    for row in (container.get("configuration"), container.get("strategy"), container):
        if isinstance(row, dict):
            stage = str(row.get("stage") or row.get("status") or row.get("state") or "").strip().lower()
            if stage:
                break
    is_paper = stage.startswith("paper")
    path = "paper-live-readiness" if is_paper else "readiness"
    readiness = get(f"/api/lifecycle/strategies/{key}/{path}")
    if not isinstance(readiness, dict):
        raise ValueError("Missing readiness report. Refresh Forven and retry.")
    failed = []
    actions = []
    for step in readiness.get("steps") or []:
        if not isinstance(step, dict):
            continue
        if step.get("status") == "passed" and "strict artifact verdict" in str(step.get("detail")):
            actions.append(step["detail"])
        if step.get("status") != "failed":
            continue
        code = step.get("reason_code")
        failed.append({
            "id": step.get("name") or "gate", "message": step.get("detail") or "", "severity": "block",
            "actionable": step.get("actionable"), "reason_code": code,
        })
        if code == "holdout_reject":
            actions.append("The held-back test FAILED. Use a new hypothesis and never tune on that period.")
        elif code == "holdout_review":
            actions.append("Ask the operator to review the original held-back result. Do not repeat this test.")
        elif step.get("detail"):
            actions.append(step["detail"])
    ready = False if failed else readiness.get("ready")
    if ready and is_paper:
        actions.append("Legacy live checklist. Leave typed GO LIVE approval to the operator.")
    actions.append("Upgrade the backend to see the current gate and probation requirements.")
    return {
        "legacy": True, "strategy_id": sid, "strategy": container.get("strategy"), "container": container,
        "stage": stage, "target_stage": "live_graduated" if is_paper else "paper",
        "readiness": readiness, "promotion_ready": ready, "agent_may_promote": False,
        "failed_gates": failed, "latest_gate_failure": failed[0] if failed else None, "next_actions": actions,
    }
