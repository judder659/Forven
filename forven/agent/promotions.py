"""Permitted agent request shapes. The lifecycle engine owns every transition."""

from collections.abc import Mapping
from typing import Any

AGENT_TARGETS = ("quick_screen", "gauntlet", "paper", "archived", "rejected")


def agent_target(value: str | None) -> str:
    """Unknown targets must never fall back to quick_screen or map to live."""
    target = str(value or "").strip().lower()
    if target not in AGENT_TARGETS:
        raise ValueError(
            f"Agent targets are {', '.join(AGENT_TARGETS)}. "
            "Use the operator controls for live probation or graduation."
        )
    return target


def proposed_target(params: Mapping[str, Any]) -> str:
    """Resolve the schema field and older confirm cards without ambiguity."""
    values = {
        str(params[key]).strip().lower() for key in ("new_status", "target_stage", "to_status", "stage")
        if key in params and params[key] is not None
    }
    if len(values) > 1:
        raise ValueError("Conflicting target stages. Request one new stage and review it before confirming.")
    if any(params.get(key) for key in ("force", "override", "skip_approval_gate")):
        raise ValueError("Agent promotions must pass the active gates. Read the gate report.")
    return agent_target(next(iter(values), None))


def promotion_request(
    to_status: str, from_status: str | None, reason: str, force: bool,
) -> dict[str, Any]:
    if force:
        raise ValueError("Agent promotions must pass the active gates. Read the gate report.")
    body = {"to_status": agent_target(to_status), "reason": reason, "force": False, "agent_request": True}
    if from_status:
        body["from_status"] = from_status
    return body
