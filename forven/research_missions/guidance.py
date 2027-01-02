"""Narrow agent interface. No reviewer or publication route has passed S6.

The history reader cannot install itself. Binding a qualified implementation
requires a separate reviewed release, never a profile value or a tool override.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol


TOOL = "search_research_findings"
EXPOSURE = "prior_finding_versions"
CHANGED = "Prior research references changed. Start a fresh assignment."
MAX_ITEMS = 4
MAX_BYTES = 1024


class Publisher(Protocol):
    def citations(self, contract: dict, as_of: datetime | None) -> list[dict]: ...
    def section(self, agent_id: str, contract: dict) -> str: ...
    def exposure_current(self, versions: object) -> bool: ...
    def declare(self, fields: dict) -> dict | None: ...


# A qualified independent route and an explicit publication decision are both
# missing. Nothing in the application or migration sets this binding.
_publisher: Publisher | None = None


def enabled(context: str | None) -> bool:
    return context == "research" and _publisher is not None


def export_findings(contract: dict, *, as_of: datetime | None = None) -> list[dict]:
    """No caller-selected text, query, hidden counts or aggregate fallback."""
    return _publisher.citations(contract, as_of) if _publisher is not None else []


def context_section(agent_id: str, contract: dict) -> str:
    return _publisher.section(agent_id, contract) if _publisher is not None else ""


def declare_if_informed(fields: dict) -> dict | None:
    """None keeps an ordinary declaration on its existing path."""
    return _publisher.declare(fields) if _publisher is not None else None


def validate_dispatch(checkpoint: dict, *, external_loop: bool = False) -> None:
    """Revalidate a guided prompt before reserving each model call."""
    if EXPOSURE not in checkpoint:
        return
    # A provider running its own rounds cannot enforce withdrawal between calls.
    if external_loop or _publisher is None or not _publisher.exposure_current(checkpoint[EXPOSURE]):
        from forven.agent_context import IncompleteTask

        raise IncompleteTask(CHANGED)
