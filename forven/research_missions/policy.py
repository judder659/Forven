"""Phase 1 is a profile-local, opt-in paper capability. Re-evaluate at dispatch."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from forven import config
from forven.research_missions import availability
from forven.research_missions.models import Limits, MissionError


def now() -> str:
    """Use the absolute UTC clock, including while a simulation or agent is paused."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def disabled_reason() -> str | None:
    return availability.disabled_reason(config.get_execution_mode)


def enabled() -> bool:
    return disabled_reason() is None


def phase2_enabled() -> bool:
    """A separate opt-in never expands the profiles eligible for research."""
    return availability.phase2_enabled(config.get_execution_mode)


def history_disabled_reason() -> str | None:
    return availability.history_disabled_reason(config.get_execution_mode)


def isolated_profile() -> bool:
    from forven import db

    return availability.isolated_profile(config, db)


def runtime_requested() -> bool:
    from forven import db

    return availability.runtime_requested(config, db)


def portfolio_enabled() -> bool:
    return availability.portfolio_enabled(config)


def proposals_enabled() -> bool:
    from forven import db

    return availability.proposals_enabled(config, db)


def shadow_enabled() -> bool:
    from forven import db

    return availability.shadow_enabled(config, db)


def require_enabled() -> None:
    reason = disabled_reason()
    if reason:
        raise MissionError(reason, 503)


def validate_limits(limits: Limits, timestamp: str) -> None:
    # Time-sensitive checks belong after receipt lookup. Even after expiry the
    # exact same command must still return the original successful response.
    interval = datetime.fromisoformat(limits.deadline) - datetime.fromisoformat(timestamp)
    if not timedelta(0) < interval <= timedelta(days=30):
        raise MissionError("Choose a future deadline within 30 days.", 422)
