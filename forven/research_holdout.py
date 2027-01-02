"""Research holdout: recent market data that research never sees — the pure rules.

A strategy tuned on the same history it is then tested on proves nothing. The
2026-09 forward audit found 70 of 84 gauntlet-passers lost money in paper, and
walk-forward "out-of-sample" results did not predict which: the agents that
designed those strategies had already seen every bar the gauntlet tested them on.

The holdout keeps the most recent stretch of market data away from research:

* **The seal.** Research reads candles only before a cutoff. It is enforced where
  research reads (``backtest.load_backtest_candles`` and the agents'
  ``get_local_ohlcv``, via ``research_contract.research_read_cutoff``), so every
  backtest, walk-forward, optimizer run and robustness rerun ends at the cutoff.
  Paper and live trading read through other paths and are never sealed. A window
  that reaches past the cutoff shifts back to end at it, keeping its length.
  Truncation is by timestamp; stored values keep their latest corrections (an
  ``as_of`` pin would also roll back later data fixes).
* **The one-shot test.** Before the gate that runs it (paper->live by default
  since the 2026-10 gate plan; gauntlet->paper under the strict paper door) each
  candidate gets ONE
  walk-forward whose out-of-sample fold is exactly the held-back period, run with
  the seal lifted, never re-run for the same params. Every shot counts against a
  per-family budget for the current cutoff, so fifty sibling variants cannot take
  fifty draws. (``robustness.engine`` runs and records it.)
* **The roll.** By default the cutoff is the start of the current calendar quarter
  minus ``lag_quarters`` quarters (default 1, so 3–6 months are held back; it
  was 2 before the 2026-10 gate plan), and the
  oldest quarter is released to research at each quarter start.

Strategies created before the holdout was established were designed with the
held-back data visible: they are exempt and judged on forward results only.
Known residual leak: agents still see the current regime label and recent
paper/live trade outcomes.

This module is deliberately a leaf (no first-party imports): research reads, the
paper gate and the settings writer all depend on it, so it must not depend back.
"""

from __future__ import annotations

import contextlib
import contextvars
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping

import numpy as np
import pandas as pd

HOLDOUT_RESULT_TYPE = "holdout"
HOLDOUT_MODES = ("off", "observe", "enforce")
HOLDOUT_ROLLS = ("quarterly", "manual")
MAX_ATTEMPTS = 3  # errored runs before the test stops being retried automatically

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "roll": "quarterly",
    "lag_quarters": 1,  # 2 before the 2026-10 gate plan (migrated once at startup)
    "cutoff": "",  # ISO date, used when roll == "manual"
    "established_at": "",  # stamped when first enabled; earlier strategies are exempt
    "paper_mode": "enforce",
    "min_trades": 5,
    "max_family_shots": 5,  # held-back tests per strategy family per cutoff; 0 = unlimited
}

# The one-shot walk-forward: pre-cutoff context for warm-up and IS metrics, capped
# so the frame stays under walk_forward's 50k-bar limit.
MAX_EVAL_BARS = 45_000
MIN_CONTEXT_BARS = 300
CONTEXT_DAYS = 365

_UNSEALED: contextvars.ContextVar[bool] = contextvars.ContextVar("forven_holdout_unsealed", default=False)


class HoldoutConfigurationError(ValueError):
    """The protected boundary could not be established. No research reads are safe."""


UNREADABLE_POLICY = "Research holdout settings are unreadable. Check Research settings before continuing."
INVALID_CUTOFF = "Research holdout requires a valid manual cutoff date in YYYY-MM-DD format."


def utc(value: Any) -> pd.Timestamp | None:
    if value is None or value == "":
        return None
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def normalize_settings(block: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``research_settings.research_holdout`` block with defaults and bounds."""
    unreadable = block is not None and not isinstance(block, Mapping)
    block = block if isinstance(block, Mapping) else {}
    out = dict(DEFAULTS)
    enabled = block.get("enabled", DEFAULTS["enabled"])
    out["enabled"] = enabled not in (False, 0)
    roll = str(block.get("roll", DEFAULTS["roll"])).strip().lower()
    out["roll"] = roll if roll in HOLDOUT_ROLLS else DEFAULTS["roll"]
    mode = str(block.get("paper_mode", DEFAULTS["paper_mode"])).strip().lower()
    out["paper_mode"] = mode if mode in HOLDOUT_MODES else DEFAULTS["paper_mode"]
    if (unreadable or block.get("configuration_error") or enabled not in (True, False)
            or roll not in HOLDOUT_ROLLS or mode not in HOLDOUT_MODES):
        out["configuration_error"] = UNREADABLE_POLICY
    for key, low, high in (("lag_quarters", 1, 8), ("min_trades", 1, 1000), ("max_family_shots", 0, 1000)):
        try:
            value = block.get(key, DEFAULTS[key])
            out[key] = max(low, min(high, int(value)))
            if isinstance(value, bool) or float(value) != out[key]:
                out["configuration_error"] = UNREADABLE_POLICY
        except (TypeError, ValueError, OverflowError):
            out[key] = DEFAULTS[key]
            out["configuration_error"] = UNREADABLE_POLICY
    out["cutoff"] = str(block.get("cutoff") or "").strip()
    established = block.get("established_at", "")
    if not isinstance(established, str) or (established and not established.strip()):
        out["configuration_error"] = UNREADABLE_POLICY
    out["established_at"] = str(established or "").strip()
    return out


def _absolute_date(text: str) -> pd.Timestamp | None:
    """Allow stored ISO timestamps, rejecting partial dates and relative strings like 'today'."""
    try:
        stamp = datetime.fromisoformat(text)
        if stamp.date().isoformat() != text[:10] or (len(text) > 10 and text[10] not in {"T", " "}):
            return None
        parsed = utc(stamp)
        if parsed is not None and pd.Timestamp.min.date() < parsed.date() <= pd.Timestamp.max.date():
            return parsed
    except (ValueError, OverflowError):
        pass
    return None


def current_cutoff(settings: Mapping[str, Any], now: Any = None) -> pd.Timestamp | None:
    """Calculate a boundary. Protected readers must use protected_cutoff to distinguish invalid from off."""
    if not settings.get("enabled"):
        return None
    if settings.get("roll") == "manual":
        cutoff = _absolute_date(str(settings.get("cutoff") or "").strip())
        return cutoff.normalize() if cutoff is not None else None
    moment = utc(now) or pd.Timestamp.now(tz="UTC")
    quarter_start = pd.Timestamp(year=moment.year, month=3 * ((moment.month - 1) // 3) + 1, day=1, tz="UTC")
    return quarter_start - pd.DateOffset(months=3 * int(settings.get("lag_quarters", DEFAULTS["lag_quarters"])))


def protected_cutoff(settings: Mapping[str, Any], now: Any = None) -> pd.Timestamp | None:
    """Return None only for explicit disablement. Never replace a broken seal with an open window."""
    settings = normalize_settings(settings)
    if not settings["enabled"]:
        return None
    if settings.get("configuration_error"):
        raise HoldoutConfigurationError(UNREADABLE_POLICY)
    # A new installation has no stamp until startup. A damaged saved stamp
    # cannot prove that *every* candidate predates the holdout.
    if settings["established_at"] and _absolute_date(settings["established_at"]) is None:
        raise HoldoutConfigurationError(
            "Research holdout requires a valid establishment date. Restore the original settings from backup."
        )
    cutoff = current_cutoff(settings, now=now)
    if cutoff is None:
        raise HoldoutConfigurationError(INVALID_CUTOFF)
    return cutoff


@contextlib.contextmanager
def unsealed() -> Iterator[None]:
    """Let research reads inside this block see the held-back period."""
    token = _UNSEALED.set(True)
    try:
        yield
    finally:
        _UNSEALED.reset(token)


def read_cutoff(settings: Mapping[str, Any]) -> pd.Timestamp | None:
    """The cutoff research reads must stop at, or None (off, or inside ``unsealed``)."""
    cutoff = protected_cutoff(settings)
    if _UNSEALED.get():
        return None
    return cutoff


def seal_window(
    start_date: str | None, end_date: str | None, cutoff: pd.Timestamp
) -> tuple[str | None, str | None]:
    """Shift a requested window that reaches past ``cutoff`` back to end at it.

    Research windows are usually "the last N days": keeping the length keeps the
    evidence volume, only older. A window entirely before the cutoff is unchanged.
    """
    start = utc(start_date)
    end = utc(end_date)
    if start is None and end is None:
        return start_date, end_date
    if end is None:
        end = pd.Timestamp.now(tz="UTC")
    if end <= cutoff:
        return start_date, end_date
    shift = end - cutoff
    new_start = (start - shift).isoformat() if start is not None else None
    return new_start, cutoff.isoformat()


def seal_frame(frame: pd.DataFrame, cutoff: pd.Timestamp) -> pd.DataFrame:
    """Drop every bar stamped at or after ``cutoff``.

    Bars are dated by a DatetimeIndex or a ``timestamp`` column. A plain integer
    index must never be read as dates: it would compare as 1970 and seal nothing.
    """
    if frame is None or frame.empty:
        return frame
    if isinstance(frame.index, pd.DatetimeIndex):
        stamps = pd.DatetimeIndex(frame.index)
        stamps = stamps.tz_localize("UTC") if stamps.tz is None else stamps.tz_convert("UTC")
    elif "timestamp" in frame.columns:
        stamps = pd.DatetimeIndex(pd.to_datetime(frame["timestamp"], utc=True, errors="coerce"))
    else:
        raise ValueError("cannot seal a frame without a DatetimeIndex or a timestamp column")
    return frame.loc[np.asarray(stamps < cutoff, dtype=bool)]


def is_contaminated(row: Mapping[str, Any], settings: Mapping[str, Any]) -> bool:
    """True when the strategy was created before the holdout existed."""
    established = utc(settings.get("established_at"))
    created = utc(row.get("created_at"))
    return established is None or created is None or created < established


def verdict(split: Mapping[str, Any], hurdle: Mapping[str, Any], min_trades: int) -> tuple[str, list[str]]:
    """PASS needs enough trades, a net profit, and no failed baseline hurdle."""
    oos = split.get("out_of_sample") if isinstance(split.get("out_of_sample"), Mapping) else {}
    raw_count = oos.get("total_trades", oos.get("trades"))
    raw_return = oos.get("total_return_pct", oos.get("total_return"))
    try:
        count = float(raw_count)
        net = float(raw_return)
        valid = (
            not isinstance(raw_count, bool) and not isinstance(raw_return, bool)
            and count.is_integer() and count >= 0 and np.isfinite(net)
        )
    except (TypeError, ValueError, OverflowError):
        valid = False
    if not valid:
        # The period has been unsealed. Do not grant a second draw, invent a
        # zero, or let a NaN bypass the nonpositive-return test.
        return "REVIEW", ["The held-back trade count or net return is missing or invalid."]
    trades = int(count)
    reasons = []
    if trades < min_trades:
        reasons.append(f"{trades} trades on the held-back period (needs {min_trades})")
    if net <= 0:
        reasons.append(f"lost money on the held-back period ({net * 100:+.1f}%)")
    if hurdle.get("status") == "fail":
        reasons.extend(hurdle.get("reasons") or ["no alpha over buy-and-hold and the trend baseline"])
    if not reasons and hurdle.get("status") in {"error", "invalid_evidence"}:
        return "REVIEW", ["The held-back baseline measurement is invalid. Review the original test."]
    return ("FAIL" if reasons else "PASS"), reasons


def gate_message(state: Mapping[str, Any], *, stage: str = "paper") -> tuple[str, str] | None:
    """(message, reason_code) the enforcing gate for ``stage`` returns for ``state``, else None."""
    kind = state.get("state")
    if kind == "configuration_hold":
        return str(state.get("reason") or UNREADABLE_POLICY), "holdout_configuration"
    if kind in {"off", "exempt", "pass", None}:
        return None
    if kind == "fail":
        detail = "; ".join(state.get("reasons") or []) or "no edge on the held-back period"
        return f"Held-back test failed: {detail}", "holdout_reject"
    if kind == "review":
        return (
            f"Held-back test needs operator review. {state.get('reason') or 'The original result cannot be verified.'} "
            "Check the original record or restore its backup. Do not repeat the test for these parameters.",
            "holdout_review",
        )
    if kind == "read_only":
        return "Held-back test pending. This supervised paper session keeps the test period sealed.", "holdout_pending"
    if kind == "budget_exhausted":
        return (
            f"Held-back test budget for the '{state.get('family')}' family is spent "
            f"({state.get('limit')} tests per cutoff).",
            "holdout_budget_exhausted",
        )
    if kind == "errored":
        return (
            f"Held-back test pending: the evaluation errored {state.get('attempts')} times — "
            "check the strategy's held-back test results",
            "holdout_pending",
        )
    if kind == "running":
        return "Held-back test pending — the one-shot test is running; its verdict decides", "holdout_pending"
    hop = "live" if stage == "live" else "paper"
    return (
        f"Held-back test pending — the one-shot test runs once every other {hop} check passes",
        "holdout_pending",
    )


def stamp_established(research_settings: dict[str, Any]) -> dict[str, Any]:
    """Record when the holdout was first switched on (mutates and returns)."""
    block = research_settings.get("research_holdout")
    if isinstance(block, dict) and block.get("enabled") and block.get("established_at", "") == "":
        block["established_at"] = datetime.now(timezone.utc).isoformat()
    return research_settings
