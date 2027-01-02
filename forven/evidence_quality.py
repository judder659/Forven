"""Read-only checks on simulated executions. No order or lifecycle authority."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any


def stop_issue(row: dict[str, Any], sd: dict[str, Any]) -> str | None:
    reason = sd.get("close_reason")
    if reason not in ("stop_loss", "take_profit"):
        return None
    # Keep the more specific historical diagnostics when both checks fire.
    if reason == "stop_loss":
        if problem := _stop_price_issue(row, sd):
            return problem
    if sd.get("late_entry") and row.get("opened_at") and row.get("closed_at"):
        try:
            opened = datetime.fromisoformat(str(row["opened_at"]))
            closed = datetime.fromisoformat(str(row["closed_at"]))
            if closed <= opened:
                return "nonpositive_" + reason + "_duration"
        except (TypeError, ValueError):
            return "invalid_exit_time"
    return None


def _stop_price_issue(row: dict[str, Any], sd: dict[str, Any]) -> str | None:
    entry = row.get("fill_entry_price") or row.get("entry_price")
    exit_price = row.get("fill_exit_price") or row.get("exit_price")
    if not all(
        type(x) in (int, float) and math.isfinite(x) and x > 0
        for x in (entry, exit_price)
    ):
        return "missing_stop_price"
    if not 0.5 <= exit_price / entry <= 2:
        return "extreme_stop_price"
    if (
        sd.get("container_coins")
        and sd.get("late_entry")
        and not sd.get("kernel_trail_pct")
    ):
        side = str(row.get("direction", "")).lower()
        stop = sd.get("stop_loss_price")
        if type(stop) in (int, float) and stop > 0:
            if (side == "short" and exit_price < entry < stop) or (
                side == "long" and exit_price > entry > stop
            ):
                return "inverted_stop"
    return None


# Keep raw activity visible. Only exclude these rows from measurements.
# All substitutions are fixed internal column names, never request input.
def suspect_exit_sql(
    mode: str,
    side: str,
    entry: str,
    exit_price: str,
    opened: str,
    closed: str,
    info: str,
) -> str:
    return f"""COALESCE((
      lower({mode}) IN ('paper','paper_challenger') AND (
        (json_extract({info},'$.close_reason') IN ('stop_loss','take_profit')
         AND json_extract({info},'$.late_entry')=1
         AND {opened} IS NOT NULL AND {closed} IS NOT NULL
         AND (julianday({closed}) IS NULL OR julianday({opened}) IS NULL
              OR julianday({closed}) < julianday({opened})
              OR (julianday({closed}) = julianday({opened}) AND {closed} <= {opened})))
        OR (json_extract({info},'$.close_reason')='stop_loss' AND (
          {entry} IS NULL OR {exit_price} IS NULL OR {entry}<=0 OR {exit_price}<=0
          OR {exit_price} > 2*{entry} OR 2*{exit_price} < {entry}
          OR (json_array_length({info},'$.container_coins')>0 AND json_extract({info},'$.late_entry')=1
              AND NOT coalesce(json_extract({info},'$.kernel_trail_pct'),0)
              AND json_type({info},'$.stop_loss_price') IN ('integer','real')
              AND json_extract({info},'$.stop_loss_price')>0 AND (
                (lower({side})='short' AND {exit_price}<{entry}
                  AND {entry}<json_extract({info},'$.stop_loss_price'))
                OR (lower({side})='long' AND {exit_price}>{entry}
                  AND {entry}>json_extract({info},'$.stop_loss_price'))))
        ))
      )
    ),0)"""


SUSPECT_STOP_SQL = suspect_exit_sql(
    "evidence_mode",
    "evidence_side",
    "evidence_entry",
    "evidence_exit",
    "evidence_opened",
    "evidence_closed",
    "info",
)


def paper_exit_ok_sql(*, joined: bool = False) -> str:
    t = "t." if joined else ""
    suspect = suspect_exit_sql(
        f"{t}execution_type",
        f"{t}direction",
        f"COALESCE({t}fill_entry_price,{t}entry_price)",
        f"COALESCE({t}fill_exit_price,{t}exit_price)",
        f"{t}opened_at",
        f"{t}closed_at",
        f"{t}signal_data",
    )
    return f"CASE WHEN json_valid({t}signal_data) THEN NOT {suspect} ELSE 1 END"


PAPER_EXIT_OK_SQL = paper_exit_ok_sql()
