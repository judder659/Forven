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


MIN_COMPARISON_FOLDS = 2


def valid_optimization_windows(metrics: dict) -> bool:
    """Validate the dated split even when the original parameters are retained.

    Standalone searches use a grid and a validation window. Gauntlet searches
    must also prove that *both* the grid and its comparison with the baseline
    finish during selection, before the independent confirmation window.
    """
    from forven.transition_evidence import evidence_timestamp

    if not isinstance(metrics, dict) or metrics.get("holdout_applied") is not True:
        return False
    selection, validation = metrics.get("selection_window"), metrics.get("validation_window")
    if not isinstance(selection, dict) or not isinstance(validation, dict):
        return False
    start, end = evidence_timestamp(selection.get("start")), evidence_timestamp(selection.get("end"))
    first, last = evidence_timestamp(validation.get("start")), evidence_timestamp(validation.get("end"))
    if not (start and end and first and last and start < end < first < last):
        return False
    bars = validation.get("bars")
    if type(bars) is not int or bars < 2:
        return False
    grid, comparison = metrics.get("grid_window"), metrics.get("optimizer_validation_window")
    minimum, cutoff = metrics.get("minimum_validation_bars"), metrics.get("validation_not_before")
    if all(v is None for v in (grid, comparison, minimum, cutoff)):
        return True
    if not isinstance(grid, dict) or not isinstance(comparison, dict):
        return False
    if minimum is not None and (type(minimum) is not int or minimum < 420 or bars < minimum):
        return False
    if cutoff is not None:
        boundary = evidence_timestamp(cutoff)
        if boundary is None or first < boundary:
            return False
    train_end = evidence_timestamp(grid.get("end"))
    compare_start = evidence_timestamp(comparison.get("start"))
    if not (train_end and compare_start and start < train_end < compare_start < end):
        return False
    train, test, folds = grid.get("bars"), comparison.get("bars"), comparison.get("n_splits")
    return (
        evidence_timestamp(grid.get("start")) == start and evidence_timestamp(comparison.get("end")) == end
        and all(type(v) is int for v in (train, test, folds, selection.get("bars")))
        and MIN_COMPARISON_FOLDS <= folds <= 5
        and train >= 230 and test >= 20 * folds and train + test == selection["bars"]
        and selection["bars"] >= 420 and bars >= 420
    )
