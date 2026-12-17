"""Small, JSON-safe views of measured values and their configured requirements."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import math
import operator
from typing import Any

_OPERATORS = {"gte": operator.ge, "gt": operator.gt, "lte": operator.le, "lt": operator.lt}


# Only explicit read-only explain calls collect observations. Avoid a second
# pass through the gate, duplicated thresholds or a different metrics snapshot.
_capture: ContextVar[tuple[list[dict], set[str]] | None] = ContextVar("pipeline_comparisons", default=None)


@contextmanager
def capture() -> Iterator[list[dict]]:
    rows: list[dict] = []
    token = _capture.set((rows, set()))
    try:
        yield rows
    finally:
        _capture.reset(token)


def is_capturing() -> bool:
    return _capture.get() is not None


def recorded_at_paper(door: dict[str, Any]) -> None:
    scope = _capture.get()
    if scope is not None:
        scope[1].update(key for key, value in door.items() if value == "observe")


def record(
    metric: str, label: str, current: object, direction: str, threshold: float, unit: str = "",
    *, criterion: str = "", approximate: bool = False,
) -> None:
    """Record the exact comparison reached. Nothing here makes a promotion decision."""
    scope = _capture.get()
    if scope is None:
        return
    rows, advisory = scope
    try:
        measured = float(current) if current is not None else None
    except (ValueError, TypeError, OverflowError):
        measured = None
    # Test in the original units before scaling the fields for display.
    row = comparison(metric, label, measured, direction, threshold, "%" if unit == "ratio" else unit)
    if measured == math.inf and metric in {"profit_factor", "is_profit_factor", "oos_profit_factor"}:
        # A non-losing sample has no finite denominator. Preserve the verdict
        # without putting an invalid Infinity value on the JSON wire.
        row["unbounded"] = True
        row["passed"] = _OPERATORS[direction](measured, threshold)
    if unit == "ratio":
        row["current"] = row["current"] * 100 if row["current"] is not None else None
        row["threshold"] = threshold * 100
    if approximate:
        row["approximate"] = True
    if criterion in advisory:
        row["advisory"] = True
    rows.append(row)


def comparison(
    metric: str, label: str, current: int | float | None, direction: str, threshold: int | float, unit: str = "",
) -> dict[str, Any]:
    """An absent observation is neither a zero nor a failed measurement."""
    measured = type(current) in (float, int) and math.isfinite(current)
    return {
        "metric": metric, "label": label,
        "current": current if measured else None, "threshold": threshold,
        "direction": direction, "unit": unit,
        "passed": _OPERATORS[direction](current, threshold) if measured else None,
    }


def probation_entry(report: dict[str, Any]) -> list[dict[str, Any]]:
    coin = report.get("home_coin")
    label = f"Matching {coin} trades" if coin else "Matching trades"
    rows = [comparison("matched_trades", label, report["matched"], "gte", report["need_trades"], "trades")]
    if report["need_days"]:
        rows.append(comparison("paper_days", "Time in paper", report["paper_days"], "gte", report["need_days"], "days"))
    rows.append(comparison("paper_return_pct", "Net paper return", report.get("paper_return_pct"), "gt", 0, "%"))
    volume = report.get("coin_volume")
    if isinstance(volume, dict) and volume.get("required") is not None:
        label = f"{coin} 24h volume" if coin else "24h volume"
        rows.append(comparison("coin_volume", label, volume.get("current"), "gte", volume["required"], "USD"))
    dsr = report.get("deflated_sharpe")
    if isinstance(dsr, dict) and dsr.get("required") is not None:
        rows.append(comparison("deflated_sharpe", "Backtest and forward Deflated Sharpe",
                               dsr.get("current"), "gte", dsr["required"]))
    edge = report.get("edge_paper")
    if edge and edge.get("min_cost_coverage") is not None:
        target = edge["min_cost_coverage"]
        rows.append(comparison("backtest_coverage", "Backtest cost coverage", edge.get("backtest_coverage"),
                               "gte", target, "×"))
        if edge["need"]:
            rows.extend([
                comparison("edge_trades", "Paper cost sample", edge["trades"], "gte", edge["need"], "trades"),
                comparison("paper_coverage", "Paper cost coverage", edge.get("paper_coverage"), "gte", target, "×"),
            ])
    return rows


def graduation(report: dict[str, Any]) -> list[dict[str, Any]]:
    if report.get("graduate_trades") is None:
        return []
    return [
        comparison("live_trades", "Verified live trades", report.get("live_trades"), "gte", report["graduate_trades"], "trades"),
        comparison("live_return_pct", "Net live return on margin", report.get("live_return_pct"), "gt", 0, "%"),
        comparison("live_net_usd", "Live profit after costs", report.get("live_net_usd"), "gt", 0, "USD"),
    ]
