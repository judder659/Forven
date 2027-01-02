"""Resolve the requested UTC interval before reading or scheduling market data."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from forven.research_missions import mission_evidence

_DATE = r"\d{4}-\d\d(?:-\d\d)?"
_SEPARATOR = r"\s*(?:through|until|to|\.\.|->|=>|→|⟶|–|—|-)\s*"
WINDOW = re.compile(
    rf"(?<![\d-])({_DATE}){_SEPARATOR}({_DATE})(?![\d-]|T\d| +\d\d?:)", re.I
)
_COUNT = re.compile(r"(?<![\d.])(\d[\d,]*)[ -]+(?:closed +)?(?:bars|candles)\b", re.I)
_HISTORICAL = re.compile(
    r"\b(?:full|entire|original|historical|standard|quick[- ]screen|backtest|holdout|validation)"
    r"(?:[ -]+\w+){0,3}[ -]+(?:window|period|interval|range|history|run)\b",
    re.I,
)


def text_for(row: sqlite3.Row) -> str:
    return "\n".join(
        row[k] or ""
        for k in ("missing_dataset", "why_it_matters", "title")
        if k in row.keys()
    )


def _periods(text: str) -> list[tuple[Any, Any]]:
    import pandas as pd

    result = []
    for match in WINDOW.finditer(text):
        first, last = match.groups()
        if len(first) != len(last) or "until" in match[0].lower():
            raise ValueError("Ambiguous market window. Specify inclusive UTC dates.")
        start = pd.Timestamp(first, tz="UTC")
        end = pd.Timestamp(last, tz="UTC") + (
            pd.offsets.MonthBegin() if len(last) == 7 else pd.Timedelta(days=1)
        )
        if start >= end:
            raise ValueError("Invalid requested market window.")
        result.append((start, end))
    return sorted(set(result))


def scoped_row(
    conn: sqlite3.Connection, row: sqlite3.Row, source: str, cutoff: Any
) -> sqlite3.Row | dict:
    """For a backtest question, cover the linked runs as they stood when the gap was filed."""
    import pandas as pd

    text = text_for(row)
    if (
        WINDOW.search(text)
        or _COUNT.search(text)
        or not re.search(
            r"\b(?:backtests?|funding_complete|forven_run_backtest)\b", text, re.I
        )
    ):
        return row
    pair, tf = source.split(":")[-1].split("@")
    if "," in pair or "id" not in row.keys():
        return row
    records = conn.execute(
        """
        SELECT result_id,strategy_id FROM backtest_results
        WHERE strategy_id IN (SELECT strategy_id FROM data_gap_links WHERE data_gap_id=?)
          AND result_type='backtest' AND deleted_at IS NULL AND symbol=? AND timeframe=?
          AND julianday(created_at)<=julianday(?) LIMIT 65
    """,
        (row["id"], pair, tf, row["created_at"]),
    ).fetchall()
    if not records:
        return row
    if len(records) > 64 or len({r["strategy_id"] for r in records}) != 1:
        raise ValueError("Specify the intended backtest window.")
    named = [r for r in records if r["result_id"] in text]
    if not named and re.search(r"\bresult:[\w-]+", text):
        raise ValueError("The named result does not match a linked run.")
    periods = set()
    for r in named or records:
        result = mission_evidence.result_evidence(conn, r["result_id"], cutoff)
        start, last = (
            pd.to_datetime(result[k], utc=True) for k in ("start_date", "end_date")
        )
        if pd.isna(start) or pd.isna(last) or start >= last:
            raise ValueError("Invalid linked backtest window.")
        periods.add((start, last + pd.Timedelta(tf.replace("d", "D"))))
    if len(periods) > 1 and not re.search(
        r"\b(?:full|every|both|all|backtests)\b", text, re.I
    ):
        raise ValueError("Multiple linked windows. Specify the intended dates.")
    return {**dict(row), "_linked_periods": sorted(periods)}


def bounds(
    row: sqlite3.Row, step: Any, cutoff: Any, *, diagnostic: bool
) -> tuple[Any, Any, str]:
    """Dates/months include both endpoints. A required-through instant is exclusive."""
    import pandas as pd

    text = text_for(row)
    required = mission_evidence.required_through(text)
    allowed = pd.Timestamp.now(tz="UTC")
    if cutoff is not None:
        allowed = min(allowed, pd.to_datetime(cutoff, utc=True))
    linked = row["_linked_periods"] if "_linked_periods" in row.keys() else None
    periods = _periods(text) or linked
    if periods:
        start, end = periods[0]
        for lo, hi in periods[1:]:
            # Only combine contiguous segments or contained sub-samples.
            if lo > end:
                raise ValueError(
                    "Multiple requested date ranges need a scoped evidence report."
                )
            end = max(end, hi)
        if required and pd.Timestamp(required) != end:
            raise ValueError("Conflicting end dates for the requested evidence.")
        label = "linked result window" if linked else "requested inclusive dates"
    else:
        if re.search(
            r"\d{4}-\d\d-\d\d.{0,32}(?:->|=>|→|\.\.|through| to )\s*\d{4}-", text, re.I
        ):
            raise ValueError("Ambiguous market window. Specify inclusive UTC dates.")
        end = (
            pd.Timestamp(required)
            if required
            else min(allowed, pd.to_datetime(row["created_at"], utc=True)).floor(step)
        )
        counts = {int(s.replace(",", "")) for s in _COUNT.findall(text)}
        if len(counts) > 1:
            raise ValueError("Conflicting requested bar counts.")
        if counts:
            n = counts.pop()
            if not 2 <= n <= mission_evidence.MAX_BARS:
                raise ValueError("Invalid requested bar count.")
            start = end - n * step
            label = "requested bar count"
        elif _HISTORICAL.search(text):
            raise ValueError(
                "Historical coverage needs exact start and end dates or a linked saved window."
            )
        elif diagnostic:
            start = end - pd.Timedelta(days=90)
            label = "bounded 90-day diagnostic only"
        else:
            start = None
            label = "available history through cutoff"
    if end > allowed:
        raise ValueError("Requested market window is held out or still open.")
    if end != end.floor(step) or (start is not None and start != start.floor(step)):
        raise ValueError("Requested window is not aligned to closed target bars.")
    if (
        start is not None
        and not 2 <= (end - start) // step <= mission_evidence.MAX_BARS
    ):
        raise ValueError("Invalid target bar count.")
    return start, end, label
