"""File-based strategy inventory helpers, independent of runtime discovery."""

from __future__ import annotations

import os
import re

# Only the sandbox worker registers imported strategies. Their module-based
# namespace prevents a self-declared type from shadowing a trusted strategy.
IMPORTED_TYPE_PREFIX = "imported__"

_ARCHIVED_NAME_PATTERNS = (
    re.compile(r"^s\d{5}_", re.IGNORECASE),
    re.compile(r".*_s\d{5}$", re.IGNORECASE),
    re.compile(r".*_v\d+$", re.IGNORECASE),
)


def include_archived_custom_strategies() -> bool:
    raw = str(os.getenv("FORVEN_INCLUDE_ARCHIVED_CUSTOM_STRATEGIES", "") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def custom_strategy_status(module_name: str) -> str:
    normalized = str(module_name or "").strip()
    # Leading-underscore modules are private helpers/probes, not discoverable
    # strategies.  Treating them as entries allowed a leftover diagnostic probe
    # with ``raise SystemExit`` in its constructor to enter the live registry.
    if not normalized or normalized.startswith("_"):
        return "ignored"
    for pattern in _ARCHIVED_NAME_PATTERNS:
        if pattern.match(normalized):
            return "archived"
    return "active"


__all__ = [
    "IMPORTED_TYPE_PREFIX",
    "custom_strategy_status",
    "include_archived_custom_strategies",
]
