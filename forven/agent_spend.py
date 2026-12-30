"""Shared UTC accounting for the agent guard, fleet and research reports."""

from __future__ import annotations

import logging
import math
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from forven.sim.clock import get_now

log = logging.getLogger("forven.agent_spend")

# SQLite silently sums non-numeric text as zero. Inspect storage types before
# grouping, so neither a negative nor an unreadable receipt can vanish into a
# larger positive sum. A NULL cost is valid when an estimate is available.
_INVALID_CHARGE = """
    typeof(input_tokens)<>'integer' OR input_tokens<0
    OR typeof(output_tokens)<>'integer' OR output_tokens<0
    OR typeof(cost_usd) NOT IN ('integer','real','null') OR COALESCE(cost_usd,0)<0
    OR typeof(estimated_cost_usd) NOT IN ('integer','real') OR estimated_cost_usd<0
"""

# AI-04: last-resort USD per 1M tokens, used ONLY when `cost_pricing` can neither
# price the route nor name a ceiling for its provider (i.e. a provider with no
# rows at all — today: nvidia, opencode-zen, opencode-go, or anything added
# later). Set a little above the priciest DEFAULT model the app routes to, so it
# still over-estimates the realistic case without inverting an unknown cheap
# model into the most expensive thing we ship. This is a ceiling input, not a
# billing figure; the fix for a noisy estimate is to add the real row to
# cost_pricing._PRICING, which makes this attribution disappear.
_UNPRICED_IN_PER_MILLION_USD = 5.0
_UNPRICED_OUT_PER_MILLION_USD = 20.0


def _pair_is_priced(provider: str, model_id: str) -> bool:
    """Whether cost_pricing has a real rate for this (provider, model).

    AI-04: ``estimate_cost_usd`` returns 0.0 for BOTH "unknown model" and
    "genuinely free route", and the ceiling must charge the first while leaving
    the second alone — so ask ``has_pricing``, the public predicate that keeps
    the two apart. Fails CLOSED: if that contract ever moves, the pair reads as
    unpriced and gets the conservative rate, which keeps the cap binding instead
    of silently disarming it.
    """
    try:
        from forven.cost_pricing import has_pricing

        return bool(has_pricing(provider, model_id))
    except Exception as exc:
        log.debug("billing_guard: pricing probe failed for %s/%s (%s)", provider, model_id, exc)
        return False


def _unpriced_rate(provider: str, model_id: str) -> tuple[float, float]:
    """USD per 1M (in, out) to charge a route we could not price.

    Prefers the provider's own published ceiling — an unrecognised Gemini model
    id is charged the priciest Gemini rate, not the priciest rate in the whole
    table. Only a provider with no rows at all falls through to ``_UNPRICED_*``.
    Fails to the flat rate on any error, so a broken probe still charges.
    """
    try:
        from forven.cost_pricing import fallback_rate

        ceiling = fallback_rate(provider, model_id)
    except Exception as exc:
        log.debug("billing_guard: ceiling probe failed for %s/%s (%s)", provider, model_id, exc)
        ceiling = None
    if not ceiling:
        return (_UNPRICED_IN_PER_MILLION_USD, _UNPRICED_OUT_PER_MILLION_USD)
    try:
        return (float(ceiling[0]), float(ceiling[1]))
    except (TypeError, ValueError, IndexError):
        return (_UNPRICED_IN_PER_MILLION_USD, _UNPRICED_OUT_PER_MILLION_USD)


def utc_now() -> datetime:
    return get_now().astimezone(timezone.utc)


def _free_price(provider: str, model: str) -> bool:
    """Older paid adapters stored zero for responses missing both token counts."""
    from forven.cost_pricing import resolve_rate

    rate = resolve_rate(provider, model)
    return rate == (0.0, 0.0) or (rate is None and _pair_is_priced(provider, model))


def _utc_stamp(stamp: str) -> str:
    """Canonical UTC with microseconds preserved, including old SQLite timestamps."""
    if stamp.endswith("+00:00") and len(stamp) in {25, 32} and stamp[10] == "T":
        return stamp
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def window_params(conn: sqlite3.Connection, since: datetime, until: datetime) -> dict[str, str]:
    """Keep the indexed date prefilter and include offset timestamps on either side."""
    conn.create_function("agent_utc_stamp", 1, _utc_stamp, deterministic=True)
    return {
        "start": (since.date() - timedelta(days=1)).isoformat(),
        "stop": (until.date() + timedelta(days=2)).isoformat(),
        "since": since.isoformat(),
        "until": until.isoformat(),
    }


def _amount(value: object) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("Invalid agent spend amount")
    return number


@dataclass
class Spend:
    recorded: float = 0.0
    estimated: float = 0.0
    day_only: float = 0.0
    reserved: int = 0  # micro-USD
    unknown: int = 0
    pending: int = 0
    free: int = 0
    incoming: int = 0
    outgoing: int = 0
    tasks: int = 0
    updated_at: str | None = None

    @property
    def total(self) -> float:
        return self.recorded + self.estimated + self.day_only

    def include(self, other: Spend) -> None:
        self.recorded += other.recorded
        self.estimated += other.estimated
        self.day_only += other.day_only
        self.reserved += other.reserved
        self.unknown += other.unknown
        self.pending += other.pending
        self.free += other.free
        self.incoming += other.incoming
        self.outgoing += other.outgoing
        self.tasks += other.tasks

    def add_pending(self, row: sqlite3.Row) -> None:
        self.pending += 1
        amount = row["max_cost_microusd"]
        if not isinstance(amount, int) or amount < 0 or row["state"] in {"overrun", "unverified"}:
            self.unknown += 1
        else:
            self.reserved += amount

    def details(self) -> dict[str, float | int | None | str]:
        # A daily-only receipt can straddle the start of a rolling window.
        # The total is then an upper bound, not an exact rolling measurement.
        status = (
            "unavailable" if self.unknown else "pending" if self.pending else
            "day_only" if self.day_only else "estimated" if self.estimated else
            "priced" if self.recorded else "free" if self.free else "no_usage"
        )
        return {
            "cost_usd": None if self.unknown else round(self.total, 8),
            "cost_status": status,
            "recorded_cost_usd": round(self.recorded, 8),
            "estimated_cost_usd": round(self.estimated, 8),
            "day_only_usd": round(self.day_only, 8),
            "reserved_cost_usd": self.reserved / 1_000_000,
            "unavailable_calls": self.unknown,
            "pending_calls": self.pending,
            "free_calls": self.free,
        }


def _legacy_charge(row: sqlite3.Row | dict, spend: Spend) -> None:
    """Legacy rows sometimes use zero for an unpriced model."""
    amount = _amount(row["recorded"])
    spend.recorded += amount
    if amount:
        return
    provider, model = str(row["provider"] or ""), str(row["model_id"] or "")
    incoming, outgoing = int(row["incoming"]), int(row["outgoing"])
    if not _pair_is_priced(provider, model):
        buy, sell = _unpriced_rate(provider, model)
        spend.estimated += (incoming * buy + outgoing * sell) / 1_000_000
    else:
        from forven.cost_pricing import estimate_cost_usd

        priced = estimate_cost_usd(provider, model, {"input_tokens": incoming, "output_tokens": outgoing})
        if priced:
            spend.recorded += priced
        elif _free_price(provider, model):
            spend.free += int(row["n"])
        elif incoming or outgoing:
            # The historical estimator rounds tiny paid receipts to $0.
            spend.recorded += 0.000001
        else:
            spend.unknown += int(row["n"])


# A preserved legacy task can have token counts and a zero cost placeholder.
# Keep estimating it exactly as before the retry. A zero for any ordinary paid
# model call remains unavailable and must never be silently priced as legacy.
_LEGACY_TOKENS = """CASE WHEN id = 'legacy-task:' || task_id
    AND cost_usd=0 AND estimated_cost_usd=0 THEN 1 ELSE 0 END"""


def _group_spend(row: sqlite3.Row) -> Spend:
    """Price the same validated receipt group identically for task and UTC reports."""
    spend = Spend(incoming=int(row["incoming"] or 0), outgoing=int(row["outgoing"] or 0))
    if row["legacy"]:
        _legacy_charge(row, spend)
    else:
        spend.recorded = _amount(row["recorded"] or 0)
        spend.estimated = _amount(row["estimated"] or 0)
        spend.unknown = int(row["missing"] or 0)
        spend.free = int(row["free"] or 0)
    return spend


def daily_spend(
    conn: sqlite3.Connection,
    since: datetime,
    until: datetime,
) -> dict[tuple[str, str], Spend]:
    """Account once in [since, until). Use UTC days only for projection residuals.

    Usage recorded before the per-call migration can survive only in the daily
    projection. Subtract the complete UTC day's timestamped projection first,
    even when the requested window starts in the middle of that day. Never
    count an agent task with any individual call receipts a second time.
    """
    since = since.astimezone(timezone.utc)
    until = until.astimezone(timezone.utc)
    if since >= until:
        return {}
    start = since.date().isoformat()
    stop = ((until - timedelta(microseconds=1)).date() + timedelta(days=1)).isoformat()
    days: dict[tuple[str, str], Spend] = defaultdict(Spend)
    projected: dict[tuple[str, str], Spend] = defaultdict(Spend)
    # Bound the indexed call scan before grouping by UTC day. The two boundary
    # days need both the visible rows and those *outside* the rolling window.
    params = window_params(conn, since, until)
    conn.create_function("agent_free_price", 2, _free_price, deterministic=True)
    for row in conn.execute(f"""
        WITH charges AS (
            SELECT agent_utc_stamp(created_at) AS stamp,agent_id,provider,model_id,input_tokens,output_tokens,
                   CASE WHEN cost_usd=0 AND NOT agent_free_price(provider,model_id) THEN NULL ELSE cost_usd END AS cost_usd,
                   estimated_cost_usd,{_LEGACY_TOKENS} AS legacy
            FROM agent_model_calls WHERE created_at >= :start AND created_at < :stop
            UNION ALL
            SELECT agent_utc_stamp(COALESCE(completed_at,started_at,created_at)),agent_id,provider,model_id,
                   COALESCE(input_tokens,0),COALESCE(output_tokens,0),cost_usd,0,1
            FROM agent_tasks t
            WHERE COALESCE(completed_at,started_at,created_at) >= :start
                AND COALESCE(completed_at,started_at,created_at) < :stop
                AND (cost_usd<>0 OR input_tokens<>0 OR output_tokens<>0)
                AND NOT EXISTS (SELECT 1 FROM agent_model_calls c WHERE c.task_id=t.id)
        )
        SELECT substr(stamp,1,10) AS day,agent_id,provider,model_id,legacy,
               stamp >= :since AND stamp < :until AS visible,
               COUNT(*) AS n, SUM(input_tokens) AS incoming, SUM(output_tokens) AS outgoing,
               SUM(COALESCE(cost_usd,0)) AS recorded,
               SUM(CASE WHEN cost_usd IS NULL THEN estimated_cost_usd ELSE 0 END) AS estimated,
               SUM(CASE WHEN cost_usd=0 THEN 1 ELSE 0 END) AS free,
               SUM(CASE WHEN cost_usd IS NULL AND COALESCE(estimated_cost_usd,0)=0 THEN 1 ELSE 0 END) AS missing,
               ({_INVALID_CHARGE}) AS invalid
        FROM charges GROUP BY day,agent_id,provider,model_id,legacy,visible,invalid,COALESCE(cost_usd,0)>0
    """, params):
        key = (row["day"], row["agent_id"])
        if row["invalid"]:
            if row["visible"]:
                days[key].unknown += int(row["n"])
            continue
        spend = _group_spend(row)
        projected[key].include(spend)
        if row["visible"]:
            days[key].include(spend)

    for row in conn.execute(
        "SELECT day,agent_id,cost_usd,input_tokens,output_tokens,tasks,updated_at FROM agent_spend_daily "
        "WHERE day >= ? AND day < ?", (start, stop),
    ):
        key = (row["day"], row["agent_id"])
        if any(not isinstance(row[field], int) or row[field] < 0 for field in ("input_tokens", "output_tokens", "tasks")):
            days[key].unknown += 1
            continue
        full = projected[key]
        amount = max(0.0, round(_amount(row["cost_usd"]) - full.recorded, 8))
        incoming = max(0, int(row["input_tokens"]) - full.incoming)
        outgoing = max(0, int(row["output_tokens"]) - full.outgoing)
        if key in days or amount or incoming or outgoing or row["tasks"]:
            spend = days[key]
            spend.tasks = int(row["tasks"])
            spend.updated_at = row["updated_at"]
            spend.incoming += incoming
            spend.outgoing += outgoing
            if not amount and (incoming or outgoing):
                # An old rollup with no underlying model cannot establish a free route.
                spend.unknown += 1
            if row["day"] == start and since.time() != datetime.min.time():
                spend.day_only += amount
            else:
                spend.recorded += amount
    for row in conn.execute("""
        SELECT substr(requested_at,1,10) AS day,agent_id,state,max_cost_microusd
        FROM agent_call_reservations
        WHERE state <> 'settled' AND state <> 'released' AND requested_at >= ? AND requested_at < ?
    """, (params["since"], params["until"])):
        days[(row["day"], row["agent_id"])].add_pending(row)
    return dict(days)


def summarize(days: dict[tuple[str, str], Spend]) -> dict[str, Spend]:
    result: dict[str, Spend] = defaultdict(Spend)
    for (_, agent_id), spend in days.items():
        result[agent_id].include(spend)
    return dict(result)


def task_receipts(conn: sqlite3.Connection, task_ids: list[int]) -> dict[int, dict]:
    """Read an audit page or worker receipt with two indexed reads per batch."""
    result: dict[int, dict] = {}
    conn.create_function("agent_free_price", 2, _free_price, deterministic=True)
    for start in range(0, len(task_ids), 400):
        chunk = task_ids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        spend: dict[int, Spend] = defaultdict(Spend)
        pending: dict[int, list[str]] = defaultdict(list)
        latest: dict[int, sqlite3.Row] = {}
        counts: dict[int, int] = defaultdict(int)
        # SQLite's single MAX chooses the provider and model on the latest row.
        for row in conn.execute(
            "SELECT task_id, legacy, provider, model_id, MAX(created_at) AS stamp, COUNT(*) AS n, "
            "SUM(input_tokens) incoming, SUM(output_tokens) outgoing, SUM(COALESCE(cost_usd,0)) recorded, "
            "SUM(CASE WHEN cost_usd IS NULL THEN estimated_cost_usd ELSE 0 END) estimated, "
            "SUM(cost_usd=0) free, SUM(cost_usd IS NULL AND estimated_cost_usd=0) missing, "
            f"SUM({_INVALID_CHARGE} OR julianday(created_at) IS NULL OR created_at NOT GLOB '????-??-??*') invalid "
            f"FROM (SELECT task_id,{_LEGACY_TOKENS} AS legacy,provider,model_id,created_at,"
            "input_tokens,output_tokens,estimated_cost_usd, "
            "CASE WHEN cost_usd=0 AND NOT agent_free_price(provider,model_id) THEN NULL ELSE cost_usd END AS cost_usd "
            f"FROM agent_model_calls WHERE task_id IN ({marks})) GROUP BY task_id,legacy", chunk,
        ):
            task_id = row["task_id"]
            counts[task_id] += row["n"]
            if task_id not in latest or str(row["stamp"]) > str(latest[task_id]["stamp"]):
                latest[task_id] = row
            if row["invalid"]:
                spend[task_id].unknown += int(row["invalid"])
                continue
            spend[task_id].include(_group_spend(row))
        for row in conn.execute(
            "SELECT task_id,id,provider,model_id,state,max_cost_microusd,0 AS n "
            f"FROM agent_call_reservations WHERE task_id IN ({marks}) "
            "AND state NOT IN ('settled','released') ORDER BY requested_at DESC", chunk,
        ):
            task_id = row["task_id"]
            latest.setdefault(task_id, row)
            pending[task_id].append(row["id"])
            spend[task_id].add_pending(row)
        for task_id, usage in spend.items():
            last = latest[task_id]
            result[task_id] = {
                "n": counts[task_id], "provider": last["provider"], "model_id": last["model_id"],
                "input_tokens": usage.incoming, "output_tokens": usage.outgoing,
                "total_tokens": usage.incoming + usage.outgoing,
                "pending_call_ids": pending[task_id], **usage.details(),
            }
    return result


def attach_task_usage(conn: sqlite3.Connection, rows: list[dict], *, audit: bool = False) -> None:
    """Project late usage onto task reports without letting stale workers edit task rows."""
    receipts = task_receipts(conn, [row["id"] for row in rows])
    for task in rows:
        receipt = receipts.get(task["id"])
        if receipt:
            details = {key: value for key, value in receipt.items() if key not in (
                "n", "pending_call_ids", "provider", "model_id", "input_tokens", "output_tokens", "total_tokens",
            )}
            for key in ("provider", "model_id", "input_tokens", "output_tokens", "total_tokens"):
                task[key] = receipt[key]
            if audit:
                task["pending_call_ids"] = receipt["pending_call_ids"]
        elif task.get("cost_usd") or task.get("input_tokens") or task.get("output_tokens"):
            usage = Spend()
            _legacy_charge({
                "recorded": task.get("cost_usd") or 0, "provider": task.get("provider"),
                "model_id": task.get("model_id"), "incoming": task.get("input_tokens") or 0,
                "outgoing": task.get("output_tokens") or 0, "n": 1,
            }, usage)
            details = usage.details()
        else:
            continue
        task["cost_usd"] = details["cost_usd"]
        task["spend_details"] = details
        if audit:
            task.update(details)
