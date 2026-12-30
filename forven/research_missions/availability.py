"""Shared profile test for a new experiment. No application imports or profile reads at import time."""

from collections.abc import Callable
import os


def disabled_reason(execution_mode: Callable[[], str]) -> str | None:
    if os.environ.get("FORVEN_RESEARCH_MISSIONS") != "1":
        return "Directed missions are off. Enable FORVEN_RESEARCH_MISSIONS=1 on a separate paper profile."
    try:
        if execution_mode() != "paper" or any(
            os.environ.get(name, "").strip().lower() not in {"", "0", "off", "false", "no"}
            for name in ("FORVEN_ALLOW_MAINNET", "FORVEN_ALLOW_PROPR_LIVE")
        ):
            return "Directed missions require paper execution with real-money venues disarmed."
    except (ValueError, OSError, AttributeError, TypeError):
        return "The paper execution policy is unavailable. Check the local configuration."
    return None


def phase2_enabled(execution_mode: Callable[[], str]) -> bool:
    return os.environ.get("FORVEN_RESEARCH_PHASE2") == "1" and disabled_reason(execution_mode) is None


def history_disabled_reason(execution_mode: Callable[[], str]) -> str | None:
    if os.environ.get("FORVEN_RESEARCH_PHASE3") != "1":
        return "Comparison history is off. Enable FORVEN_RESEARCH_PHASE3=1 only on a separate paper profile."
    if os.environ.get("FORVEN_RESEARCH_PHASE2") != "1":
        return "Comparison history also requires the Phase 2 pilot (FORVEN_RESEARCH_PHASE2=1)."
    return disabled_reason(execution_mode)
