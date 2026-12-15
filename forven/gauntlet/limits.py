"""Pure validation floors shared by history sizing, settings and scoring."""

from __future__ import annotations


def positive_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (ValueError, TypeError, OverflowError):
        return default
    return number if number > 0 else default


def minimum_fold_trades(robustness: object) -> int:
    """A fold needs a trade. Historical zero values already used the five-trade default."""
    value = robustness.get("wfa_min_fold_trades") if isinstance(robustness, dict) else None
    return positive_int(value, 5)
