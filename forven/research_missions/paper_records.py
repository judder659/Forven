"""Read only point-in-time paper receipts. Never open a second connection or fetch a price."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from heapq import merge
from itertools import groupby
import json
import math
import re
import sqlite3
from typing import Iterator, Literal

from forven.candle_intervals import INTERVAL_TO_MS
from forven.execution_results import COST_AMOUNT_FIELDS, kernel_terms_match, paper_costs_complete
from forven.multi_coin import recorded_weight
from forven.regime_labels import normalize_regime_label
from forven.research_missions.repository import digest
from forven.strategies.execution_costs import round_trip_drag, trade_drag
from forven.strategies.execution_kernel import cost_breakdown_usd
from forven.symbols import normalize_symbol
from forven.transition_evidence import evidence_timestamp
from forven.work_budget import check_work_budget

WEEK = timedelta(days=7)
HOUR = timedelta(hours=1)
COST_KEYS = ("fee_bps", "slippage_bps", "include_funding")
MAX_MEMBERS = 64
MAX_FILLS = 256
MAX_TICKS = 20_000
_PENDING = ("pending_open_reconcile", "pending_close_reconcile")


def stamp(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _object(raw: object) -> dict:
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
        if isinstance(value, dict):
            # Refuse non-JSON numbers, even in nested execution terms.
            json.dumps(value, allow_nan=False)
            return value
    except (ValueError, RecursionError):
        pass
    return {}


def _number(value: object) -> bool:
    return type(value) in (int, float) and abs(value) <= 1e30


def _rows(conn: sqlite3.Connection, query: str, *args: object) -> Iterator[dict]:
    cursor = conn.execute(query, args)
    fields = [c[0] for c in cursor.description]
    for index, values in enumerate(cursor):
        if index % 100 == 0:
            check_work_budget()
        yield dict(zip(fields, values, strict=True))


def _utc_rows(
    conn: sqlite3.Connection, query: str, time_key: Literal["created_at", "ts", "opened_at"], *args: object,
) -> Iterator[tuple[datetime | None, dict]]:
    """Stream SQL's coarse order and resolve ties at full datetime precision."""
    minimum = datetime.min.replace(tzinfo=timezone.utc)
    sql = f"SELECT *, julianday({time_key}) AS coarse FROM ({query}) ORDER BY coarse"
    groups = groupby(_rows(conn, sql, *args), lambda row: row.pop("coarse"))

    def order(pair: tuple[datetime | None, dict]) -> tuple[datetime, object]:
        return pair[0] or minimum, pair[1]["id"]

    def sorted_groups() -> Iterator[tuple[datetime | None, dict]]:
        for _, group in groups:
            yield from sorted(((evidence_timestamp(row[time_key]), row) for row in group), key=order)

    # Some ISO offset forms parse in Python but not SQLite. They sort into
    # SQL's leading NULL group and need merging with the rest by instant.
    first = next(groups, None)
    if first is None:
        return
    initial = sorted(((evidence_timestamp(row[time_key]), row) for row in first[1]), key=order)
    yield from merge(initial, sorted_groups(), key=order)


def _excluded(data: dict) -> bool:
    return bool(
        data.get("paper_test_simulation") or data.get("forced_test_signal")
        or data.get("simulation") or data.get("bot_id")
        or str(data.get("source") or "").lower().startswith("bot:")
        or any(str(data.get(k, "paper")).lower() not in {"paper", "paper_challenger"}
               for k in ("execution_type", "environment"))
    )


@dataclass
class Series:
    sid: str
    market: str
    contract: dict
    result_id: str
    revision: str
    problems: set[str] = field(default_factory=set)
    receipts: list[str] = field(default_factory=list)
    intervals: list[tuple[float, float, int]] = field(default_factory=list)
    returns: dict[int, float] = field(default_factory=dict)
    regimes: Counter[str] = field(default_factory=Counter)
    opportunities: Counter[str] = field(default_factory=Counter)
    entry_labels: dict[str, tuple[datetime, str]] = field(default_factory=dict)
    held_intervals: dict[str, tuple[datetime, datetime]] = field(default_factory=dict)
    unclassified: int = 0
    weights: dict[int, tuple[str, float]] = field(default_factory=dict)
    ticks: int = 0
    last_mark: str | None = None
    last_close: str | None = None
    incident: bool = False
    challenger: bool = False
    admitted_at: datetime | None = None
    # Optional regime projection. An incomplete projection does not change
    # the validity of unrelated paper metrics or historical receipts.
    btc_scans: dict[datetime, tuple[str, bool]] | None = field(default_factory=dict)

    @property
    def costs(self) -> tuple:
        return tuple(self.contract.get(k) for k in COST_KEYS)

    @property
    def ready(self) -> bool:
        return not self.problems and len(self.returns) == 14 and not self.incident


@dataclass
class Book:
    start: datetime
    end: datetime
    series: dict[str, Series]
    problems: list[str]
    departed_incidents: set[str] = field(default_factory=set)

    @property
    def revisions(self) -> dict[str, str]:
        return {sid: s.revision for sid, s in self.series.items() if not s.challenger}

    @property
    def evidence(self) -> str:
        return digest([stamp(self.end), self.problems, sorted(self.departed_incidents), [
            [s.sid, s.revision, s.challenger, sorted(s.problems), s.receipts]
            for s in self.series.values()
        ]])


def membership_changed(conn: sqlite3.Connection, end: str, now: str) -> bool:
    """Guard conversion against paper transitions after the last *completed* window."""
    first, last = evidence_timestamp(end), evidence_timestamp(now)
    if not first or not last or last < first:
        return True
    # A valid local date can fall a day either side of its UTC date.
    # Keep alternate ISO forms, including compact and week dates, for exact checks.
    lower = first.astimezone(timezone.utc).date() - timedelta(days=1)
    upper = last.astimezone(timezone.utc).date() + timedelta(days=2)
    for row in _rows(conn, """
        SELECT created_at FROM strategy_events
        WHERE ((created_at>=? AND created_at<?) OR created_at NOT GLOB '????-??-??*')
          AND ((from_state IS NOT to_state AND (from_state='paper' OR to_state='paper'))
               OR (from_state='paper' AND to_state='paper' AND
                   CASE WHEN json_valid(details_json)
                        THEN json_type(details_json,'$.execution_validation') IS NOT NULL END))
    """, lower.isoformat(), upper.isoformat()):
        at = evidence_timestamp(row["created_at"])
        if not at or first <= at <= last:
            return True
    return False


# Keep the ordinary date range indexable. Alternate ISO forms and unparseable
# stamps must still reach the exact Python checks. Search outside the date range
# using only (strategy_id, ts, rowid), before touching symbols or wide JSON rows.
_SCANNER_WINDOW = """
    FROM scanner_signal_results WHERE id IN (
        SELECT id FROM scanner_signal_results
          WHERE strategy_id=? AND ts>=? AND ts<?
        UNION ALL
        SELECT id FROM scanner_signal_results
          WHERE strategy_id=? AND ts<? AND ts NOT GLOB '????-??-??*'
        UNION ALL
        SELECT id FROM scanner_signal_results
          WHERE strategy_id=? AND ts>=? AND ts NOT GLOB '????-??-??*'
    )
"""


def _scanner_bounds(sid: str, start: datetime, end: datetime) -> tuple[str, ...]:
    first = start.astimezone(timezone.utc).date() - timedelta(days=1)
    last = end.astimezone(timezone.utc).date() + timedelta(days=1)
    return sid, first.isoformat(), last.isoformat(), sid, first.isoformat(), sid, last.isoformat()


def _departed_incident(conn: sqlite3.Connection, sid: str, start: datetime, end: datetime) -> bool:
    """Retain risk warnings only for the period the departed strategy belonged to paper."""
    for row in _rows(conn, f"""
        SELECT ts,metrics_json {_SCANNER_WINDOW}
        AND block_reason IN ('risk_halt','kill_switch','trading_halted')
    """, *_scanner_bounds(sid, start, end)):
        at = evidence_timestamp(row["ts"])
        if at and start <= at < end and not _excluded(_object(row["metrics_json"])):
            return True
    # An undated pending field on a former member cannot establish that the
    # incident occurred before its departure. Never read the later outcome.
    for row in _rows(conn, """
        SELECT signal_data,created_at,source FROM trades
        WHERE strategy_id=? AND execution_type IN ('paper','paper_challenger')
          AND book IS NULL AND signal_data LIKE '%reconcile%'
    """, sid):
        created = evidence_timestamp(row["created_at"])
        data = _object(row["signal_data"])
        if (not created or created >= end or _excluded(data)
                or str(row["source"] or "").strip().lower().startswith("bot:")):
            continue
        for key in _PENDING:
            at = evidence_timestamp(data.get(key + "_at"))
            if data.get(key) and at and start <= at < end:
                return True
    return False


def _membership(conn: sqlite3.Connection, start: datetime, end: datetime) -> Book:
    # A mutable strategies.stage or a later validation must never rewrite an old cohort.
    active: dict[str, tuple[datetime, dict]] = {}
    admitted_at: dict[str, datetime] = {}
    admissions: dict[str, tuple[int, str]] = {}
    departed: set[str] = set()
    problems: set[str] = set()
    for at, row in _utc_rows(conn, """
        SELECT id,strategy_id,created_at,from_state,to_state,actor,
            CASE WHEN json_valid(details_json)
                 THEN json_extract(details_json,'$.event') END AS event,
            CASE WHEN json_valid(details_json)
                 THEN json_extract(details_json,'$.admission_id') END AS admission,
            CASE WHEN json_valid(details_json)
                 THEN json_extract(details_json,'$.original_result_id') END AS original,
            CASE WHEN json_valid(details_json)
                 THEN json_extract(details_json,'$.execution_validation') END AS proof
        FROM strategy_events WHERE (to_state='paper' OR from_state='paper')
          AND (created_at < ? OR created_at NOT GLOB '????-??-??*')
    """, "created_at", (end.date() + timedelta(days=1)).isoformat()):
        if not at:
            problems.add("An undated paper transition prevents membership verification.")
            continue
        if at >= end:
            continue
        sid = row["strategy_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", sid or ""):
            problems.add("Invalid paper strategy identifier.")
            continue
        if row["to_state"] != "paper":
            active.pop(sid, None)
            joined = admitted_at.pop(sid, None)
            admissions.pop(sid, None)
            if at > start:
                problems.add("Paper membership changed during the window.")
                if joined and sid not in departed and _departed_incident(conn, sid, max(start, joined), at):
                    departed.add(sid)
        elif row["from_state"] != "paper":
            proof = _object(row["proof"])
            active[sid] = (at, proof)
            admitted_at[sid] = at
            admissions.pop(sid, None)
            if proof.get("verified") is True and isinstance(proof.get("result_id"), str):
                admissions[sid] = (row["id"], proof.get("result_id"))
        elif row["proof"] is not None:
            # Match paper_revalidation's original admission binding. A note or
            # an unlinked paper-to-paper event cannot create a new admission.
            proof = _object(row["proof"])
            if (row["actor"] == row["event"] == "paper_engine_revalidation"
                    and proof.get("scope") == "paper_only"
                    and admissions.get(sid) == (row["admission"], row["original"])):
                active[sid] = (at, proof)
            elif sid in active:
                active[sid] = (at, {})
    book = Book(start, end, {}, sorted(problems), departed)
    if len(active) > MAX_MEMBERS:
        book.problems.append("Paper cohort exceeds the bounded comparison size.")
        return book
    for sid, (at, proof) in sorted(active.items()):
        contract = proof.get("contract")
        contract = contract if isinstance(contract, dict) else {}
        rid = proof.get("result_id")
        market = contract.get("asset")
        normalized = normalize_symbol(market)
        s = Series(sid, market if normalized.ok and market == normalized.symbol.split("/")[0] else "", contract, rid,
                   digest([stamp(admitted_at[sid]), stamp(at), rid, contract, proof.get("verified")]))
        s.admitted_at = admitted_at[sid]
        book.series[sid] = s
        if at > start:
            s.problems.add("Membership or revision changed during the window.")
        if (proof.get("verified") is not True or proof.get("scope") == "selection_only"
                or not isinstance(rid, str) or not rid.strip()
                or not s.market or not INTERVAL_TO_MS.get(str(contract.get("timeframe")))
                or type(contract.get("engine_version")) is not int or contract["engine_version"] < 1
                or not _number(contract.get("leverage")) or contract["leverage"] <= 0
                or contract.get("trade_mode") not in ("both", "long_only", "short_only")
                or not all(k in contract for k in COST_KEYS)):
            s.problems.add("Verified paper revision or execution terms unavailable.")
    return book


def _btc_scan(
    s: Series, closed: datetime, at: datetime, data: dict, row: dict, regime: str | None,
    print_id: int, replacements: dict[int, tuple[datetime, str, str, str]], duplicate: bool,
) -> None:
    """Keep only classified paper evaluations, never risk holds or unknown outcomes."""
    scans = s.btc_scans
    if scans is None:
        return
    label = normalize_regime_label(data.get("btc_scan_regime"))
    confidence = data.get("btc_scan_confidence")
    kind, matched, executed = row["signal_type"], row["matched"], row["executed"]
    reason = row["block_reason"]
    quiet = kind == "evaluate" and matched == executed == 0 and reason == "no_signal"
    filled = kind in ("entry", "exit") and matched == executed == 1 and not reason
    idle_exit = kind == "exit" and matched == 1 and executed == 0 and reason == "no_actionable_position_or_order"
    outcome = data.get("outcome")
    if (not label or not _number(confidence) or not 0 < confidence <= 1 or not row["price"]
            or data["environment"] != "paper" or not (quiet or filled or idle_exit or duplicate)
            or data.get("failed_trade_ids") or data.get("btc_scan_incomplete")
            or (kind == "entry" and (not regime or (label == "RANGE_BOUND") != (regime == "RANGE_BOUND")))):
        s.btc_scans = None
        return
    # A quiet preliminary signal can be superseded by a kernel fill. Require
    # the actual fallback print on this strategy and candle before counting it.
    if quiet and outcome == "executed":
        fallback = data.get("btc_fallback_id")
        entries, exits = data.get("entry_trade_ids"), data.get("exit_trade_ids")
        if (type(fallback) is not int or fallback <= print_id or fallback in replacements
                or not isinstance(entries, list) or not isinstance(exits, list) or len(entries) + len(exits) != 1
                or not isinstance((entries or exits)[0], str)):
            s.btc_scans = None
            return
        replacements[fallback] = (closed, label, "entry" if entries else "exit", (entries or exits)[0])
        return
    expected = replacements.pop(print_id, None)
    if (outcome != ("executed" if filled else "no_action")
            or (expected and (not filled or expected[:3] != (closed, label, kind)
                              or data.get("trade_ids") != [expected[3]]))):
        s.btc_scans = None
        return
    # A quiet bar while already invested is not evidence of an unused entry opportunity.
    instant = at.timestamp()
    i = bisect_right(s.intervals, (instant, math.inf))
    flat = i == 0 or s.intervals[i - 1][1] <= instant
    held = data.get("btc_held_trade_id")
    if held is not None:
        interval = s.held_intervals.get(held) if isinstance(held, str) else None
        if not interval or not interval[0] <= at < interval[1]:
            s.btc_scans = None
            return
    elif quiet and data.get("btc_scan_close") != closed.timestamp():
        s.btc_scans = None
        return
    if quiet and not flat and scans.get(closed) == (label, True):
        return  # The original filled entry already accounts for this bar.
    record = (label, (quiet and flat) or kind == "entry")
    if scans.setdefault(closed, record) != record:
        s.btc_scans = None


def _marks(conn: sqlite3.Connection, s: Series, book: Book) -> None:
    """Use only scanner prints recorded while this revision was admitted to paper."""
    bar = INTERVAL_TO_MS.get(str(s.contract.get("timeframe")), 0) // 1000
    incidents_only = bool(s.problems)
    bars: dict[int, float] = {}
    marks: dict[int, float] = {}
    linked: dict[str, datetime] = {}
    replacements: dict[int, tuple[datetime, str, str, str]] = {}
    opportunities: dict[datetime, str | None] = {}
    for at, row in _utc_rows(conn, f"""
        SELECT id,ts,signal_type,matched,executed,price,block_reason,
            CASE WHEN json_valid(metrics_json) THEN metrics_json END AS metrics
        {_SCANNER_WINDOW} AND +symbol=?
    """, "ts", *_scanner_bounds(s.sid, book.start, book.end), s.market):
        if at and (not book.start <= at < book.end or (s.admitted_at and at < s.admitted_at)):
            continue
        print_id = row.pop("id")
        data = _object(row.pop("metrics"))
        if _excluded(data):
            continue
        if not at:
            s.problems.add("Scanner timestamp unavailable.")
            continue
        s.ticks += 1
        if s.ticks > MAX_TICKS:
            s.problems.add("Scanner history exceeds the bounded comparison size.")
            break
        regime = normalize_regime_label(data.get("regime"))
        price = data.get("candle_close", row["price"])
        valid = _number(price) and price > 0 and row["price"] in (price, round(price, 4))
        row["price"] = price if valid else None
        if row["block_reason"] in ("risk_halt", "kill_switch", "trading_halted"):
            s.incident = True
        if incidents_only:
            continue
        # Forven candles are indexed by open. A delayed evaluation cannot
        # substitute the preceding candle for the current bar or hour.
        opened = evidence_timestamp(data.get("bar_time"))
        if (not opened or data.get("environment") not in ("paper", "paper_challenger")
                or data.get("simulation") is not False
                or data.get("paper_test_simulation") is not False or data.get("forced_test_signal") is not False
                or data.get("timeframe") != s.contract["timeframe"]
                or data.get("price_source") not in ("candle_close", "candle_close_fallback")):
            s.btc_scans = None
            continue
        age = (at - opened).total_seconds() - bar
        if not 0 <= age < bar:
            s.btc_scans = None
            continue
        closed = opened + timedelta(seconds=bar)
        if not book.start <= closed < book.end:
            s.btc_scans = None
            continue
        receipt = None
        duplicate = False
        if row["signal_type"] == "entry" and row["matched"]:
            # The scanner's preliminary signal often has no regime. Its
            # execution-outcome patch identifies the exact kernel receipt.
            # Never assign a regime by proximity or from a subsequent bar.
            ids = data.get("trade_ids")
            if row["executed"] and ids is not None:
                tid = ids[0] if isinstance(ids, list) and len(ids) == 1 and isinstance(ids[0], str) else None
                entry = s.entry_labels.get(tid) if tid else None
                if entry and abs((entry[0] - at).total_seconds()) <= 900 and tid not in linked:
                    receipt = tid
                    linked[receipt] = closed
                    regime = entry[1] if regime in (None, entry[1]) else None
                else:
                    regime = None
            elif (s.market == "BTC" and not row["executed"] and ids == []
                    and row["block_reason"] == "no_actionable_position_or_order"
                    and data.get("outcome") == "no_action" and not data.get("btc_scan_incomplete")):
                held = data.get("btc_held_trade_id")
                if isinstance(held, str) and linked.get(held) == closed:
                    # A second evaluation of an already filled entry must
                    # identify that exact fill on this bar, not just an open position.
                    prior = s.entry_labels[held][1]
                    duplicate = regime in (None, prior)
                    regime = prior if duplicate else None
            # Rescanning one candle is a single opportunity. Conflicting
            # classifications cannot establish the regime for this bar.
            opportunities[closed] = regime if opportunities.get(closed, regime) == regime else None
        if s.market == "BTC" and s.btc_scans is not None:
            if closed.microsecond or int(closed.timestamp()) % bar:
                s.btc_scans = None
            else:
                _btc_scan(s, closed, at, data, row, regime, print_id, replacements, duplicate)
        s.receipts.append(digest([row, stamp(closed), data["price_source"], data["environment"], regime, receipt]))
        if not valid or not (row["executed"] or row["block_reason"] in
                             ("no_signal", "no_actionable_position_or_order")):
            continue
        elapsed = int((closed - book.start).total_seconds())
        if bars.setdefault(elapsed // bar, price) != price:
            s.problems.add("Conflicting close prices for the same scanner bar.")
            continue
        if (at - book.start) // HOUR == elapsed // 3600:
            marks[elapsed // 3600] = price
            s.last_mark = stamp(closed)
    if incidents_only:
        return
    if replacements:
        s.btc_scans = None
    for regime in opportunities.values():
        if regime:
            s.opportunities[regime] += 1
        else:
            s.unclassified += 1
    if len(bars) != math.ceil(WEEK.total_seconds() / bar):
        s.problems.add("Missing scanner bars or stale marks.")
    # A position held across several hours on a 4h strategy can lack these
    # hourly marks. A regime classification never substitutes for a fresh price.
    for hour, (direction, units) in s.weights.items():
        if hour not in marks:
            s.problems.add("Missing fresh hourly mark for exposed position.")
            continue
        s.weights[hour] = (direction, units * marks[hour])


def _economics_match(row: dict, data: dict, contract: dict) -> bool:
    """Reconstruct a fixed-unit kernel paper fill from its execution receipt."""
    sizing = data.get("sizing")
    entry, exit_price = row["fill_entry_price"], row["fill_exit_price"]
    equity, units, leverage = data["kernel_equity_at_entry"], row["size"], row["leverage"]
    funding = data.get("funding_cost_pct")  # Gain-positive equity fraction in the kernel.
    if (not isinstance(sizing, dict) or sizing.get("method") != "kernel"
            or not all(_number(v) and v > 0 for v in (entry, exit_price, equity, units, leverage))
            or row["entry_price"] != entry or row["exit_price"] != round(exit_price, 8)
            or not _number(funding) or (not contract["include_funding"] and funding != 0)
            or equity * leverage <= 0):
        return False
    fraction = units * entry / (equity * leverage)
    if not _number(fraction) or fraction <= 0:
        return False
    # The scanner fills paper orders directly at the requested units. The
    # sizing snapshot rounds equity and fraction, but keeps exact units.
    for key, value in (("units", units), ("leverage", leverage), ("portfolio_equity", round(equity, 4))):
        if not _number(sizing.get(key)) or sizing[key] != value:
            return False
    if (not _number(sizing.get("size_fraction"))
            or not math.isclose(sizing["size_fraction"], fraction, rel_tol=0, abs_tol=5.001e-9)):
        return False
    for key, value in (("price", entry), ("filled_size", units), ("sizing_submitted_units", units),
                       ("close_funding_usd", data["funding_usd"])):
        if key in data and (not _number(data[key]) or data[key] != value):
            return False
    for key, value in (("kernel_size_fraction", fraction), ("sizing_filled_units", units),
                       ("sizing_notional_usd", units * entry), ("sizing_margin_usd", units * entry / leverage)):
        if not _number(data.get(key)) or not math.isclose(data[key], value, rel_tol=1e-12):
            return False
    fee, slip = contract["fee_bps"], contract["slippage_bps"]
    drag = trade_drag(round_trip_drag(fee, slip, leverage), entry, exit_price)
    sign = 1 if row["direction"].lower() == "long" else -1
    net = ((exit_price - entry) / entry * sign * leverage - drag) * fraction + funding
    if (not math.isclose(net, row["net_pnl_pct"], rel_tol=0, abs_tol=5.001e-9)
            or not math.isclose(net * equity, row["pnl_usd"], rel_tol=1e-12, abs_tol=5.001e-5)):
        return False
    costs = cost_breakdown_usd(
        equity_at_entry=equity, leverage=leverage, size_fraction=fraction,
        fee_bps=fee, slippage_bps=slip, funding_gain_pct=funding,
        net_pnl_usd=row["pnl_usd"], exit_notional_ratio=exit_price / entry,
    )
    return all(_number(data.get(k)) and data[k] == value for k, value in costs.items())


def _valid_close(row: dict, data: dict, s: Series) -> bool:
    terms = data.get("execution_assumptions")
    entry = evidence_timestamp(data.get("kernel_entry_time"))
    opened = evidence_timestamp(row["opened_at"])
    if not entry or not opened:
        return False
    # A late fill starts at the observed mark. The original kernel entry
    # is a historical match key in that one case, never a later instant.
    if data.get("source") == "scanner.kernel.fill_now":
        if data.get("late_entry") is not True or entry > opened:
            return False
    elif data.get("source") != "scanner.kernel" or data.get("late_entry") or entry != opened:
        return False
    return (
        row["status"] == "CLOSED" and row["asset"] == s.market
        and row["timeframe"] == s.contract["timeframe"] == data.get("validation_timeframe")
        and data.get("validation_result_id") == s.result_id
        and data.get("kernel_managed") is True and data.get("pnl_is_equity_fraction") is True
        and isinstance(terms, dict) and all(k in terms for k in COST_KEYS)
        and data.get("funding_complete") is True
        and all(_number(data.get(k)) for k in ("total_fees_usd", "slippage_usd", "funding_usd",
                                               "gross_pnl_usd", "kernel_equity_at_entry"))
        and _number(row["net_pnl_pct"]) and -1 < row["net_pnl_pct"] <= 1
        and _number(row["size"]) and recorded_weight(data, row["asset"]) == 1
        and _number(row["pnl_usd"])
        and kernel_terms_match(row, data, s.contract) and paper_costs_complete(data, trade=row)
        and _economics_match(row, data, s.contract)
    )


def _fills(conn: sqlite3.Connection, s: Series, book: Book) -> None:
    lanes: set[str] = set()
    seen: set[str] = set()
    incidents_only = bool(s.problems)
    for opened, row in _utc_rows(conn, """
        SELECT id,asset,direction,entry_price,fill_entry_price,exit_price,fill_exit_price,size,leverage,pnl_usd,
               net_pnl_pct,status,execution_type,timeframe,source,opened_at,closed_at,
               created_at,signal_data
        FROM trades WHERE strategy_id=? AND execution_type IN ('paper','paper_challenger')
          AND book IS NULL AND (opened_at IS NULL OR opened_at<? OR opened_at NOT GLOB '????-??-??*')
          AND (closed_at IS NULL OR closed_at>=? OR closed_at NOT GLOB '????-??-??*')
    """, "opened_at", s.sid, (book.end.date() + timedelta(days=1)).isoformat(),
        (book.start.date() - timedelta(days=1)).isoformat()):
        data = _object(row.pop("signal_data"))
        if _excluded(data) or str(row["source"] or "").strip().lower().startswith("bot:"):
            continue
        closed = evidence_timestamp(row["closed_at"])
        created = evidence_timestamp(row["created_at"])
        if (opened and opened >= book.end) or (created and created >= book.end):
            continue
        if closed and closed < book.start:
            continue
        # A pending receipt is a risk signal even if no close is measurable.
        # An undated pending state is conservatively unresolved. A flag first
        # recorded after the cutoff must not rewrite previously observed terms.
        for flag in _PENDING:
            if data.get(flag):
                reported = evidence_timestamp(data.get(flag + "_at"))
                if reported and (reported >= book.end or (s.admitted_at and reported < s.admitted_at)):
                    data.pop(flag)
                else:
                    s.incident = True
                    s.receipts.append(digest([row["id"], flag, stamp(reported) if reported else None]))
        if incidents_only:
            continue
        lanes.add(row["execution_type"])
        if not opened or not created or opened < book.start or not closed or closed >= book.end:
            # A later close cannot revise what was known at the cutoff.
            s.receipts.append(digest([row["id"], row["opened_at"], "unsettled"]))
            s.problems.add("Open, boundary-crossing or undated paper receipt.")
            continue
        # Only the measured terms participate. A change to unrelated signal
        # prose must not be discoverable from a new observation fingerprint.
        keys = (*COST_AMOUNT_FIELDS, "gross_pnl_usd", "kernel_equity_at_entry", "kernel_entry_time",
                "kernel_size_fraction", "sizing_filled_units", "sizing_notional_usd", "sizing_margin_usd",
                "funding_cost_pct", "fee_bps", "price", "filled_size", "sizing_submitted_units",
                "kernel_regime", "validation_result_id", "validation_timeframe", "funding_complete", "late_entry",
                "kernel_managed", "pnl_is_equity_fraction", "container_weight", "container_coins",
                "pending_open_reconcile", "pending_close_reconcile")
        sizing = data.get("sizing")
        terms = data.get("execution_assumptions")
        s.receipts.append(digest([
            str(row), {k: data.get(k) for k in keys},
            [sizing.get(k) for k in ("method", "units", "leverage", "size_fraction", "portfolio_equity")]
            if isinstance(sizing, dict) else None,
            [terms.get(k) for k in COST_KEYS] if isinstance(terms, dict) else None,
        ]))
        if not opened < closed or not _valid_close(row, data, s):
            s.problems.add("Unresolved costs, mismatched revision, sizing or invalid paper close.")
            continue
        if len(s.intervals) >= MAX_FILLS:
            s.problems.add("Trade history exceeds the bounded comparison size.")
            break
        identity = str(data.get("kernel_entry_time") or row["id"])
        if identity in seen or (s.intervals and s.intervals[-1][1] > opened.timestamp()):
            s.problems.add("Duplicate or overlapping fills in one strategy.")
            continue
        seen.add(identity)
        direction = str(row["direction"]).lower()
        s.intervals.append((opened.timestamp(), closed.timestamp(), 1 if direction == "long" else -1))
        s.last_close = stamp(closed)
        slot = (closed - book.start) // (12 * HOUR)
        s.returns[slot] = (1 + s.returns.get(slot, 0.0)) * (1 + row["net_pnl_pct"]) - 1
        regime = normalize_regime_label(data.get("kernel_regime"))
        if regime:
            s.regimes[regime] += 1
            s.entry_labels[row["id"]] = (created, regime)
            if s.market == "BTC":
                s.held_intervals[row["id"]] = (opened, closed)
        else:
            s.problems.add("Missing entry regime.")
        # Snapshot immediately before each hourly boundary. Never carry a stale price.
        for hour in range((opened - book.start) // HOUR, (closed - book.start) // HOUR):
            s.weights[hour] = (direction, row["size"])
    if incidents_only:
        return
    s.challenger = lanes == {"paper_challenger"}
    if len(lanes) > 1:
        s.problems.add("Mixed incumbent and challenger execution lanes.")
    if not s.intervals:
        s.problems.add("No verified paper closes.")


def read_book(conn: sqlite3.Connection, end: datetime) -> Book:
    book = _membership(conn, end - WEEK, end)
    for s in book.series.values():
        _fills(conn, s, book)
        _marks(conn, s, book)
    return book
