"""The scheduler and the operator desk report the same outcome for a mirror pass."""
from __future__ import annotations

from datetime import datetime, timezone

LAST_RUN_KEY = "forven:propr-mirror:last-run"
_COUNTS = (
    "opened", "closed", "skipped", "deferred", "errors", "bracket_filled", "venue_missing",
    "bracket_cancel_pending", "bracket_cancel_recovered", "rearmed",
)
_SKIPS = {
    "propr disabled": "The Propr integration is off.",
    "mirror disabled": "The mirror is off.",
    "mirror tick already running": "A mirror run is already in progress.",
    "empty roster": "No strategies to follow and no open mirror trades to manage.",
    "sim active": "Simulation is active. Propr orders are paused.",
}


def run_report(result: dict, *, exits_only: bool = False) -> dict:
    """A skipped trade is a count. A skipped pass has a reason and did no work."""
    counts = {key: value for key in _COUNTS
              if type(value := result.get(key)) is int and value >= 0}
    skipped = result.get("skipped")
    errors = counts.get("errors", 0)
    if errors or result.get("error"):
        outcome = "error"
        message = result.get("error") or "Review the mirror ledger and check outstanding orders at Propr."
    elif result.get("halted"):
        outcome = "halted"
        message = "New entries are on hold."
    elif isinstance(skipped, str):
        outcome = "skipped"
        message = _SKIPS.get(skipped, "The mirror did not run.")
    elif counts.get("bracket_cancel_pending"):
        outcome = "error"
        message = "Protective orders still need review at Propr."
    else:
        outcome = "ok"
        message = "Exit checks completed." if exits_only else "Mirror run completed."
    return {
        "outcome": outcome,
        "message": message,
        "at": datetime.now(timezone.utc).isoformat(),
        "exits_only": exits_only,
        "counts": counts,
        "reasons": list(result.get("halted") or []),
    }


def scheduler_result(result: dict) -> tuple[str, str | None]:
    report = run_report(result)
    if report["outcome"] == "skipped":
        return "ok", None
    counts = report["counts"]
    if report["outcome"] == "ok" and not any(counts.values()):
        return "ok", None
    note = ", ".join(f"{counts.get(key, 0)} {key}" for key in ("opened", "closed", "skipped", "errors"))
    if report["outcome"] in {"error", "halted"}:
        note = f"{report['message']} {note}"
    return ("error" if report["outcome"] == "error" else "ok"), note
