"""Shared task identity and stop conditions for workers, billing and providers."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

from forven.roster import is_experiment_review


class ClaimLost(RuntimeError):
    """The task was stopped, reassigned, resumed, or completed by another owner."""


class AgentPaused(ClaimLost):
    """An operator stopped new dispatches while this task was claimed."""


class AgentDisabled(AgentPaused):
    """An operator paused the agent after a worker selected it."""


class CallbackExpired(ClaimLost):
    """The completed task for a Brain callback is no longer available for review."""


@dataclass(frozen=True)
class Claim:
    task_id: int
    agent_id: str
    started_at: str
    queued: bool = True
    callback: tuple[int, str] | None = None


current_claim: ContextVar[Claim | None] = ContextVar("agent_task_claim", default=None)
current_tool: ContextVar[str | None] = ContextVar("agent_active_tool", default=None)


# Keep these in the provider-independent context module. Even a direct text
# request or a nested call without a tool name must honor the scoped identity.
current_agent_id: ContextVar[str | None] = ContextVar("forven_current_agent_id", default=None)
current_tools_context: ContextVar[str | None] = ContextVar("forven_current_tools_context", default=None)


def experiment_review_active(agent_id: str | None = None, task_type: str | None = None) -> bool:
    """A missing or conflicting argument cannot widen a restricted review."""
    claim = current_claim.get()
    return (
        is_experiment_review(agent_id, task_type)
        or is_experiment_review(current_agent_id.get(), current_tools_context.get())
        or (claim is not None and is_experiment_review(claim.agent_id))
    )


class BillingHold(RuntimeError):
    """A request needs more budget, an enforceable bound or reconciliation."""


class BudgetNotReserved(BillingHold):
    """Capacity was refused before this attempt was reserved or sent."""


class IncompleteTask(RuntimeError):
    def __init__(self, reason: str, partial: str = "") -> None:
        super().__init__(reason)
        self.partial = partial


class ToolDeferred(IncompleteTask):
    """A tool stopped before its first effect and can be retried after review."""
