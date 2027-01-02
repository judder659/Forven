"""Shared profile test for a new experiment. No application imports or profile reads at import time."""

from collections.abc import Callable
import os
from pathlib import Path
from typing import Protocol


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


class ProfilePaths(Protocol):
    FORVEN_HOME: Path
    FORVEN_DB: Path


class PaperConfig(ProfilePaths, Protocol):
    def get_execution_mode(self) -> str: ...


def isolated_profile(config: PaperConfig, db: ProfilePaths) -> bool:
    """Check the database actually opened by this process against the explicit profile."""
    try:
        home = Path(os.getenv("FORVEN_HOME", "")).expanduser()
        target = home / "forven.db"
        if (not home.is_absolute() or home != config.FORVEN_HOME or home != db.FORVEN_HOME
                or target != config.FORVEN_DB or target != db.FORVEN_DB or not target.is_file()
                or target.is_symlink() or target.stat().st_nlink != 1):
            return False
        resolved = home.resolve()
        return all(not resolved.is_relative_to((Path.home() / name).resolve())
                   for name in (".forven", ".judex", ".juddex"))
    except (OSError, RuntimeError, ValueError):
        return False


def runtime_requested(config: PaperConfig, db: ProfilePaths) -> bool:
    """Only a separate supervised paper installation may opt into ordinary runtime ownership."""
    return (os.getenv("FORVEN_RESEARCH_RUNTIME") == "1"
            and os.getenv("FORVEN_API_CONTROL_PLANE_ONLY", "0") == "0"
            and os.getenv("FORVEN_RESEARCH_RUNNER", "0") == "0"
            and os.getenv("FORVEN_RESEARCH_SHADOW_CLOCK", "0") == "0"
            and os.getenv("FORVEN_SUPERVISED_PAPER") == "1"
            and os.getenv("FORVEN_EXECUTION_MODE") == "paper"
            and os.getenv("FORVEN_ALLOW_MAINNET") == os.getenv("FORVEN_ALLOW_PROPR_LIVE") == "0"
            and os.getenv("FORVEN_RESEARCH_PHASE4_SHADOW") == os.getenv("FORVEN_RESEARCH_PHASE4") == "1"
            and isolated_profile(config, db))


def portfolio_enabled(config: PaperConfig) -> bool:
    return os.getenv("FORVEN_RESEARCH_PORTFOLIO") == "1" and history_disabled_reason(config.get_execution_mode) is None


def proposals_enabled(config: PaperConfig, db: ProfilePaths) -> bool:
    if not portfolio_enabled(config) or os.getenv("FORVEN_RESEARCH_PROPOSALS") != "1":
        return False
    if os.getenv("FORVEN_RESEARCH_RUNTIME") == "1":
        return runtime_requested(config, db)
    return os.getenv("FORVEN_API_CONTROL_PLANE_ONLY") == "1"


def shadow_enabled(config: PaperConfig, db: ProfilePaths) -> bool:
    # Use the same boundary for capture, reconciliation, delivery and inspection.
    return os.getenv("FORVEN_RESEARCH_PHASE4_SHADOW") == "1" and proposals_enabled(config, db)


def mainnet_requested(home: Path) -> bool:
    """An explicit process value takes precedence over a private installation opt-in."""
    flag = os.getenv("FORVEN_RESEARCH_MAINNET")
    if flag is not None:
        return flag == "1"
    try:
        marker = home / "mainnet-research.enabled"
        if marker.is_symlink() or not marker.is_file():
            return False
        stat = marker.stat()
        if (stat.st_nlink != 1 or stat.st_size != 2
                or (os.name == "posix" and (stat.st_mode & 0o077 or stat.st_uid != os.getuid()))):
            return False
        return marker.read_bytes() == b"1\n"
    except OSError:
        return False
