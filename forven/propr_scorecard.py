"""Propr mirror scorecard (PROPR-SCORE-1).

Answers the question the /propr page could not: *who* is making or losing the
challenge account money, and is the mirror copying them faithfully?

Ground truth is the venue, not mirror state. Mirror state is display/retry
bookkeeping pruned after a week; the venue's fills carry realized PnL and fees.
Every mirrored entry's ``intentId`` is ``deterministic_ulid("propr-mirror:{trade_id}:entry")``,
so each venue entry order attributes exactly to its source Forven trade without
any stored mapping.

Read-only: nothing here places, cancels or sizes an order.

Venue history: the venue's list endpoints return at most the newest 100 rows
and the adapter exposes no offset, so every refresh merges the newest window
into a local ledger per venue, account and attempt. History therefore
accumulates from the first refresh on; fills older than the venue's newest-100
window at that point are not recoverable through this path.

Attribution on a netted venue: Propr keeps one position per asset, so two
same-side mirrored trades can share a ``positionId``. A shared position's
realized PnL and fees are split across its attributed entries by filled
quantity. That is exact when the legs close together and approximate when they
do not; the per-trade rows flag ``shared_position`` so the page can say so.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from forven.control_plane import propr_overview
from forven.db import get_db_best_effort, kv_get, kv_read_scope, kv_set, kv_write_scope
from forven.propr_accounts import matches_account
from forven.propr_mirror import (
    MIN_VERDICT_TRADES,
    _r_multiple,
    _settled_signal,
    _signal_data,
    _signal_stop,
    challenge_key,
    forward_records,
    track_record_verdicts,
)
from forven.propr_mirror import _record_num as _num
from forven.redact import redact
from forven.transition_evidence import PAPER_FORWARD_SQL

log = logging.getLogger("forven.propr_scorecard")

LEDGER_KEY = "forven:propr-mirror:venue-ledger"
_VENUE_PAGE = 100
_CACHE_TTL_S = 60.0
_BUILD_TIMEOUT_S = 30.0
_DB_TIMEOUT_S = 0.25
_RETRY_S = 10.0
_REFRESH_ERROR = "Propr scorecard unavailable. Check the account and retry in a few seconds."
_TIMED_OUT = "Propr scorecard refresh took too long. Check the connection and retry shortly."
_CHANGED = "The Propr account or roster changed. Refresh the scorecard."
_ACTIVE_STAGES = frozenset({"paper", "live_graduated"})

_cache: dict = {"at": 0.0, "value": None}
_summary_cache: dict = {"at": 0.0, "value": None}
_refresh_lock = threading.Lock()
_worker = threading.local()
_Scope = tuple[propr_overview.Identity | None, str, tuple[tuple[str, str], ...]]


class ProprScorecardUnavailable(RuntimeError):
    """The page should retry without replacing its last good scorecard."""


@dataclass
class _Build:
    full: bool
    scope: _Scope
    deadline: float
    future: Future[dict] = field(default_factory=Future)


_active: dict[bool, _Build] = {}
# An abandoned network request cannot be interrupted safely. Reserve room
# for one replacement per view, even if the other view is still draining.
_slots = {full: threading.BoundedSemaphore(2) for full in (True, False)}


@contextmanager
def _local_reads() -> Iterator[sqlite3.Connection]:
    with get_db_best_effort(timeout_seconds=_DB_TIMEOUT_S) as conn, kv_read_scope(connection=conn):
        job = getattr(_worker, "job", None)
        if job is not None:
            conn.set_progress_handler(
                lambda: int(_active.get(job.full) is not job or time.monotonic() >= job.deadline), 20_000,
            )
        yield conn


def _scope() -> _Scope:
    from forven import propr_mirror
    from forven.exchange import propr

    settings = kv_get("forven:settings", {})
    if not isinstance(settings, dict):
        raise ProprScorecardUnavailable("Cannot read the Propr roster. Verify local settings.")
    return (propr_overview.overview_identity(propr), propr_mirror.roster_mode(settings),
            tuple(sorted(propr_mirror.mirror_roster(settings).items())))


def _read_scope() -> _Scope:
    try:
        with _local_reads():
            return _scope()
    except Exception as exc:
        raise ProprScorecardUnavailable("Cannot read local Propr settings. Retry shortly.") from exc


def _same_scope(original: _Scope, current: _Scope) -> bool:
    initial, resolved = original[0], current[0]
    # A first read can resolve the previously unknown account. A different
    # credential, endpoint, known account or roster always starts a new build.
    return original == current or bool(
        original[1:] == current[1:] and initial and resolved
        and initial[0] == resolved[0] and initial[1:] == ("", "")
    )


def _check_current(*, check_scope: bool = False, in_transaction: bool = False) -> None:
    job = getattr(_worker, "job", None)
    if job is None:
        return
    if time.monotonic() >= job.deadline:
        raise ProprScorecardUnavailable(_TIMED_OUT)
    if _active.get(job.full) is not job:
        raise ProprScorecardUnavailable(_CHANGED)
    if check_scope:
        # The ledger writer already owns a snapshot. Reuse it to avoid a
        # second connection racing the credential/roster check at commit.
        current = _scope() if in_transaction else _read_scope()
        with _refresh_lock:
            _check_current()
            if not _same_scope(job.scope, current):
                raise ProprScorecardUnavailable(_CHANGED)
            # Only the first successful lookup can bind an initially unknown
            # account. Subsequent pages must still belong to that same account.
            job.scope = current


def _parse_when(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# Venue ledger
# --------------------------------------------------------------------------

def _row_id(row: dict, *keys: str) -> str | None:
    for key in keys:
        value = row.get(key)
        if value:
            return str(value)
    return None


def _venue_error(exc: Exception) -> str:
    # Adapter exceptions include arbitrary response payloads, URLs and headers.
    from forven.exchange.propr import ProprApiError

    if isinstance(exc, ProprApiError):
        if exc.status_code in (401, 403):
            return "Check the Propr API key and account permissions, then retry."
        if exc.status_code == 429:
            return "Propr is limiting requests. Wait a moment and retry."
        return "Venue read failed. Check the Propr connection and retry."
    return redact(str(exc))[0][:300] or "Venue read failed. Check the Propr connection and retry."


def _check_page_owner(rows: list[dict]) -> None:
    job = getattr(_worker, "job", None)
    if job is None:
        return
    _check_current(check_scope=True)
    identity = job.scope[0]
    account = identity[1] if identity else None
    for row in rows:
        if not account or not matches_account(row, account):
            raise ProprScorecardUnavailable("The venue returned another account. Verify the Propr connection.")


def _read_ledger(key: str, account: str | None) -> dict:
    """Import a legacy window once, without assigning unknown or foreign fills to this account."""
    from forven.exchange.propr import DEFAULT_API_BASE, get_base_url

    missing = object()
    stored = kv_get(key, missing)
    legacy = stored is missing and account is not None
    if stored is missing:
        stored = kv_get(LEDGER_KEY, {}) if legacy and get_base_url() == DEFAULT_API_BASE else {}
    if not isinstance(stored, dict):
        raise ProprScorecardUnavailable("The stored Propr ledger is unreadable. Check the local backup.")
    ledger = {} if legacy else dict(stored)
    for name in ("trades", "orders"):
        rows = stored.get(name, {})
        if not isinstance(rows, dict) or any(not isinstance(row, dict) for row in rows.values()):
            raise ProprScorecardUnavailable("The stored Propr ledger is unreadable. Check the local backup.")
        if legacy:
            ledger[name] = {k: row for k, row in rows.items() if matches_account(row, account, require_owner=True)}
        elif account and any(not matches_account(row, account) for row in rows.values()):
            raise ProprScorecardUnavailable("Stored Propr history belongs to another account.")
    return ledger


def refresh_venue_ledger(propr: object) -> dict:
    """Merge independent pages. An incomplete refresh keeps the last complete timestamp."""
    pages: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for name, field_id in (("trades", "tradeId"), ("orders", "orderId")):
        _check_current(check_scope=True)
        try:
            page = getattr(propr, f"list_{name}")(limit=_VENUE_PAGE)
            if not isinstance(page, list):
                raise ValueError("Venue history unavailable. Check the Propr connection and retry.")
            items = {}
            for row in page:
                key = _row_id(row, field_id, "trade_id" if name == "trades" else "order_id", "id") if isinstance(row, dict) else None
                if not key or (key in items and items[key] != row):
                    raise ValueError("Incomplete venue history. Retry the scorecard refresh.")
                items[key] = row
            _check_page_owner(page)
            pages[name] = items
        except ProprScorecardUnavailable:
            raise
        except Exception as exc:  # Each page can degrade to prior history independently.
            errors[name] = _venue_error(exc)
    # Other API workers may have fetched a newer page while the network was
    # slow. Merge against the current ledger under one short writer lock.
    with (kv_write_scope(timeout_seconds=_DB_TIMEOUT_S) if pages else _local_reads()):
        _check_current(check_scope=True, in_transaction=True)
        job = getattr(_worker, "job", None)
        identity = job.scope[0] if job else None
        if job and (not identity or not identity[1]):
            raise ProprScorecardUnavailable(_CHANGED)
        # Production builds always have a verified worker scope. Keep standalone
        # offline analysis compatible with pre-existing unscoped fixtures.
        ledger_key = challenge_key(LEDGER_KEY, *identity[1:]) if identity else LEDGER_KEY
        ledger = _read_ledger(ledger_key, identity[1] if identity else None)
        for name in ("trades", "orders"):
            ledger[name] = {**(ledger.get(name) or {}), **pages.get(name, {})}
        if not errors:
            ledger["refreshed_at"] = datetime.now(timezone.utc).isoformat()
        if pages:
            kv_set(ledger_key, ledger)
            _check_current()  # Expiry while encoding the write must roll back.
    return {**ledger, "errors": errors}


# --------------------------------------------------------------------------
# Attribution
# --------------------------------------------------------------------------

def _source_trades(since: datetime) -> list[dict]:
    with _local_reads() as conn:
        rows = conn.execute(
            "SELECT id, strategy_id, strategy, asset, direction, entry_price, exit_price, "
            f"status, execution_type, opened_at, closed_at, pnl_usd, signal_data, ({PAPER_FORWARD_SQL}) AS authentic "
            "FROM trades WHERE execution_type IN ('paper', 'live') AND opened_at >= ? "
            "ORDER BY opened_at",
            (since.isoformat(),),
        ).fetchall()
    # Preserve venue attribution for legacy fills even if the underlying
    # source is excluded from forward evidence and performance comparisons.
    sources = [dict(r) for r in rows]
    for i, source in enumerate(sources):
        if i % 512 == 0:
            _check_current()
        source["forward_eligible"] = bool(source.pop("authentic") and _settled_signal(_signal_data(source)))
    return sources


def _strategy_rows(ids: set[str]) -> dict[str, dict]:
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with _local_reads() as conn:
        rows = conn.execute(
            f"SELECT id, COALESCE(display_name, name) AS name, stage, status_reason, timeframe "
            f"FROM strategies WHERE id IN ({placeholders})",
            list(ids),
        ).fetchall()
    return {str(dict(r)["id"]): dict(r) for r in rows}


def _closing_fill(fill: dict) -> bool:
    return str(fill.get("type") or "").strip().lower() in {"close", "reduce", "flip"}


def _fill_net(fill: dict) -> float | None:
    """A missing close result or fee is not a measured zero."""
    fee = _num(fill.get("fee"))
    realized = _num(fill.get("realizedPnl", fill.get("realized_pnl")))
    if fee is None or (realized is None and _closing_fill(fill)):
        return None
    return (realized or 0.0) - fee


def _attribute(ledger: dict, sources: list[dict],
               open_position_ids: set[str] | None = None) -> tuple[list[dict], dict]:
    """Per mirrored source trade: venue fills, realized PnL, fees, R.

    ``open_position_ids`` is the venue's CURRENT book. When readable it is the
    truth for "still open": fill arithmetic alone misreads flipped or netted
    positions (a flip's closing quantity is not the entries' quantity), which
    showed long-flat July positions as open. Unreadable (None) falls back to
    comparing closed against entered quantity.

    Returns (mirrored_rows, unattributed_totals)."""
    from forven.exchange.propr import deterministic_ulid

    orders = ledger.get("orders") or {}
    def entry_intent(order: dict) -> str | None:
        if order.get("reduceOnly", order.get("reduce_only", False)) is not False:
            return None
        return _row_id(order, "intentId", "intent_id")

    wanted = {intent for o in orders.values() if (intent := entry_intent(o))}
    by_intent: dict[str, dict] = {}
    for index, source in enumerate(sources):
        if index % 512 == 0:
            _check_current()
        if not wanted:
            break
        intent = deterministic_ulid(f"propr-mirror:{source['id']}:entry")
        if intent in wanted:
            by_intent[intent] = source
            wanted.remove(intent)
    fills = list((ledger.get("trades") or {}).values())

    fills_by_position: dict[str, list[dict]] = defaultdict(list)
    for fill in fills:
        fills_by_position[_row_id(fill, "positionId", "position_id") or ""].append(fill)

    # Entry orders per position (non-reduce-only, with fills).
    entries_by_position: dict[str, list[tuple[dict, float, dict | None]]] = defaultdict(list)
    for order in orders.values():
        if order.get("reduceOnly", order.get("reduce_only", False)) is not False:
            continue
        qty = _num(order.get("cumulativeQuantity", order.get("cumulative_quantity"))) or 0.0
        pid = _row_id(order, "positionId", "position_id")
        if qty <= 0 or not pid:
            continue
        entries_by_position[pid].append((order, qty, by_intent.get(entry_intent(order) or "")))

    mirrored: list[dict] = []
    unattributed = {"realized_usd": 0.0, "fees_usd": 0.0, "positions": 0}
    positions = set(fills_by_position) | set(entries_by_position)
    for pid in positions:
        _check_current()
        pfills = fills_by_position.get(pid, [])
        realized = sum(_num(f.get("realizedPnl", f.get("realized_pnl"))) or 0.0 for f in pfills)
        fees = sum(_num(f.get("fee")) or 0.0 for f in pfills)
        closes = [f for f in pfills if _closing_fill(f)]
        close_qty = sum(_num(f.get("quantity")) or 0.0 for f in closes)
        exit_avg = (
            sum(float(f["price"]) * float(f["quantity"]) for f in closes) / close_qty
            if close_qty > 0 and all((_num(f.get("price")) or 0) > 0 and (_num(f.get("quantity")) or 0) > 0
                                     for f in closes) else None
        )
        closed_at = max((_row_id(f, "executedAt", "executed_at", "createdAt", "created_at") or ""
                         for f in closes), default="") or None
        entries = entries_by_position.get(pid, [])
        total_qty = sum(q for _o, q, _s in entries)
        if open_position_ids is not None:
            still_open = pid in open_position_ids
        else:
            still_open = close_qty + 1e-12 < total_qty
        # A successful positions read can be newer than the fills window.
        # Being flat proves exposure ended, not what the closing order earned.
        result_pending = not still_open and (
            close_qty <= 0 or any(_fill_net(fill) is None for fill in pfills)
        )
        attributed_qty = 0.0
        for order, qty, source in entries:
            if source is None:
                continue
            attributed_qty += qty
            share = qty / total_qty if total_qty > 0 else 1.0
            fill_entry = _num(order.get("averageFillPrice", order.get("average_fill_price")))
            stop = _signal_stop(source.get("signal_data"))
            src_entry = _num(source.get("entry_price"))
            direction = str(source.get("direction") or "")
            sign = 1.0 if direction.lower().startswith("l") else -1.0
            pnl = (realized - fees) * share
            risk_usd = abs(fill_entry - stop) * qty if (fill_entry and stop) else None
            source_closed = source.get("forward_eligible") and str(source.get("status") or "").upper() == "CLOSED"
            mirrored.append({
                "trade_id": str(source["id"]),
                "order_id": _row_id(order, "orderId", "order_id", "id"),
                "strategy_id": str(source.get("strategy_id") or source.get("strategy") or ""),
                "asset": source.get("asset"),
                "direction": direction.lower(),
                "execution_type": source.get("execution_type"),
                "opened_at": _row_id(order, "filledAt", "filled_at", "createdAt", "created_at"),
                "closed_at": None if still_open else closed_at,
                "venue_open": still_open,
                "result_pending": result_pending,
                "quantity": qty,
                "entry_fill": fill_entry,
                "exit_fill": exit_avg,
                "source_entry": src_entry,
                # Positive = the mirror got a WORSE price than the source.
                "entry_slippage_bps": (
                    round(-sign * (src_entry - fill_entry) / src_entry * 1e4, 2)
                    if (src_entry and fill_entry) else None
                ),
                "pnl_usd": None if result_pending else round(pnl, 4),
                "fees_usd": round(fees * share, 4),
                "risk_usd": round(risk_usd, 4) if risk_usd else None,
                "r": round(pnl / risk_usd, 3) if risk_usd and not still_open and not result_pending else None,
                "source_r": (
                    round(_r_multiple(direction, src_entry, _num(source.get("exit_price")), stop), 3)
                    if source_closed and _r_multiple(direction, src_entry, _num(source.get("exit_price")), stop) is not None
                    else None
                ),
                "shared_position": len(entries) > 1,
            })
        if total_qty > 0 and attributed_qty + 1e-12 < total_qty:
            share = 1.0 - attributed_qty / total_qty
            unattributed["realized_usd"] += realized * share
            unattributed["fees_usd"] += fees * share
            unattributed["positions"] += 1
        elif total_qty <= 0 and pfills:
            unattributed["realized_usd"] += realized
            unattributed["fees_usd"] += fees
            unattributed["positions"] += 1
    mirrored.sort(key=lambda r: (str(r.get("opened_at") or ""), str(r.get("order_id") or "")))
    unattributed = {k: round(v, 4) if isinstance(v, float) else v for k, v in unattributed.items()}
    return mirrored, unattributed


# --------------------------------------------------------------------------
# Scorecard
# --------------------------------------------------------------------------

def _health(stage: str | None, forward_n: int, forward_mean_r: float | None) -> dict:
    if stage is None:
        return {"level": "bad", "label": "Strategy missing",
                "detail": "No longer in the strategy table; it can never trade again."}
    if stage == "gauntlet":
        return {"level": "info", "label": "Not trading yet",
                "detail": "Still in the gauntlet; it mirrors once it reaches paper or live."}
    if stage not in _ACTIVE_STAGES:
        return {"level": "bad", "label": f"Inactive ({stage})",
                "detail": "Not in paper or live, so it emits no trades — but it still takes "
                          "an equal share of the account and shrinks every active member's size."}
    if forward_n >= MIN_VERDICT_TRADES and forward_mean_r is not None and forward_mean_r < 0:
        return {"level": "warn", "label": "Losing forward",
                "detail": f"{forward_n} forward trades averaging {forward_mean_r:+.2f}R."}
    if forward_n < MIN_VERDICT_TRADES:
        return {"level": "info", "label": "Too few trades",
                "detail": f"{forward_n} forward trade(s); under {MIN_VERDICT_TRADES} is noise, not a verdict."}
    return {"level": "ok", "label": "Earning",
            "detail": f"{forward_n} forward trades averaging {forward_mean_r:+.2f}R."}


def build_scorecard(propr, *, roster: dict[str, str], state: dict,
                    starting_balance: float | None, equity: float | None,
                    mode: str = "manual", include_track_record: bool = True) -> dict:
    ledger = refresh_venue_ledger(propr)
    open_position_ids: set[str] | None
    try:
        positions = propr.raw_positions()
        if not isinstance(positions, list) or any(
            not isinstance(row, dict) or not _row_id(row, "positionId", "position_id", "id") for row in positions
        ):
            raise ValueError("Open positions unavailable. Check the account before relying on estimated status.")
        _check_page_owner(positions)
        open_position_ids = {_row_id(p, "positionId", "position_id", "id") for p in positions}
    except ProprScorecardUnavailable:
        raise
    except Exception as exc:
        ledger["errors"]["positions"] = _venue_error(exc)
        open_position_ids = None
    _check_current(check_scope=True)
    order_times = [
        _parse_when(o.get("createdAt") or o.get("created_at")) for o in (ledger.get("orders") or {}).values()
    ]
    order_times = [t for t in order_times if t]
    join_times = [t for t in (_parse_when(v) for v in roster.values()) if t]
    horizon = min(order_times + join_times, default=datetime.now(timezone.utc) - timedelta(days=90))
    sources = _source_trades(horizon - timedelta(days=1))
    mirrored, unattributed = _attribute(ledger, sources, open_position_ids)
    mirrored_ids = {m["trade_id"] for m in mirrored}

    by_strategy: dict[str, list[dict]] = defaultdict(list)
    for m in mirrored:
        by_strategy[m["strategy_id"]].append(m)

    strategy_ids = set(roster) | set(by_strategy)
    meta = _strategy_rows(strategy_ids)
    forward_by_strategy: dict[str, list[dict]] = defaultdict(list)
    for source in sources:
        sid = str(source.get("strategy_id") or source.get("strategy") or "")
        if (sid in strategy_ids and source.get("forward_eligible")
                and str(source.get("status") or "").upper() == "CLOSED"):
            forward_by_strategy[sid].append(source)

    rows = []
    for sid in sorted(strategy_ids):
        _check_current()
        joined = _parse_when(roster.get(sid))
        mine = by_strategy.get(sid, [])
        closed = [m for m in mine if not m["venue_open"] and not m["result_pending"]]
        rs = [m["r"] for m in closed if m.get("r") is not None]
        slips = [m["entry_slippage_bps"] for m in mine if m.get("entry_slippage_bps") is not None]

        # The strategy's own forward record since it joined (mirrored or not):
        # the mirror can only ever be as good as this.
        fwd = [
            s for s in forward_by_strategy.get(sid, ())
            if joined is None or (_parse_when(s.get("opened_at")) or horizon) >= joined
        ]
        fwd_r = [
            r for r in (
                _r_multiple(str(s.get("direction") or ""), _num(s.get("entry_price")),
                            _num(s.get("exit_price")), _signal_stop(s.get("signal_data")))
                for s in fwd
            ) if r is not None
        ]
        missed = [s for s in fwd if str(s["id"]) not in mirrored_ids]
        skip_reasons: dict[str, int] = defaultdict(int)
        for s in missed:
            entry = state.get(str(s["id"])) if isinstance(state, dict) else None
            reason = (entry or {}).get("reason") if isinstance(entry, dict) else None
            skip_reasons[str(reason or "no record (older than the mirror's 7-day log)")] += 1

        fwd_mean = sum(fwd_r) / len(fwd_r) if fwd_r else None
        info = meta.get(sid)
        stage = info.get("stage") if info else None
        rows.append({
            "strategy_id": sid,
            "name": info.get("name") if info else None,
            "stage": stage,
            "timeframe": info.get("timeframe") if info else None,
            "on_roster": sid in roster,
            "joined_at": roster.get(sid),
            "health": _health(stage, len(fwd_r), fwd_mean),
            "mirror": {
                "trades": len(mine),
                "closed": len(closed),
                "pending": sum(m["result_pending"] for m in mine),
                "wins": sum(1 for m in closed if (m.get("pnl_usd") or 0) > 0),
                "pnl_usd": round(sum(m.get("pnl_usd") or 0.0 for m in closed), 2),
                "fees_usd": round(sum(m.get("fees_usd") or 0.0 for m in mine), 2),
                "sum_r": round(sum(rs), 3) if rs else None,
                "mean_r": round(sum(rs) / len(rs), 3) if rs else None,
                "avg_entry_slippage_bps": round(sum(slips) / len(slips), 1) if slips else None,
            },
            "forward": {
                "trades": len(fwd),
                "with_r": len(fwd_r),
                "wins": sum(1 for r in fwd_r if r > 0),
                "sum_r": round(sum(fwd_r), 3) if fwd_r else None,
                "mean_r": round(fwd_mean, 3) if fwd_mean is not None else None,
                "missed": len(missed),
                "missed_reasons": dict(skip_reasons),
            },
        })

    # A still-open position can already have paid fees or realized a partial
    # exit. Sum actual fills once, before any per-strategy allocation/rounding.
    net_fills = [_fill_net(fill) for fill in ledger["trades"].values()]
    incomplete = None in net_fills or any(m["result_pending"] for m in mirrored)
    trading_net = None if incomplete else sum(net_fills)
    if incomplete:
        ledger["errors"]["fills"] = "Missing closing fills, amounts or fees. Check the venue and retry."
    account_change = (
        round(float(equity) - float(starting_balance), 2)
        if equity is not None and starting_balance else None
    )
    matched = [m for m in mirrored if m["r"] is not None and m["source_r"] is not None]
    inactive = [r["strategy_id"] for r in rows if r["on_roster"] and r["health"]["level"] == "bad"]
    _check_current()
    records = forward_records() if include_track_record else {}
    _check_current()
    verdicts = (track_record_verdicts(records, display_only=True, check_current=_check_current)
                if include_track_record else {})
    track = sorted(
        (
            {"strategy_id": sid, **rec, "verdict": verdicts.get(sid, "probation"),
             "on_roster": sid in roster}
            for sid, rec in records.items()
        ),
        key=lambda r: ({"qualified": 0, "probation": 1, "benched": 2}[r["verdict"]],
                       -(r["mean_r"] if r["mean_r"] is not None else -9), r["strategy_id"]),
    )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "ledger_refreshed_at": ledger.get("refreshed_at"),
        "ledger_errors": ledger.get("errors") or {},
        "strategies": rows,
        "trades": mirrored[-200:],
        "account": {
            "starting_balance": starting_balance,
            "equity": equity,
            "change_usd": account_change,
            "trading_net_usd": round(trading_net, 2) if trading_net is not None else None,
            # Funding, venue adjustments and anything else that moved the balance
            # without being a fill — derived, so labelled as such on the page.
            "other_usd": (
                round(account_change - trading_net, 2)
                if account_change is not None and trading_net is not None else None
            ),
            "unattributed": unattributed,
        },
        "fidelity": {
            "trades": len(matched),
            "mirror_sum_r": round(sum(m["r"] for m in matched), 3) if matched else None,
            "source_sum_r": round(sum(m["source_r"] for m in matched), 3) if matched else None,
        },
        "inactive_roster": inactive,
        "track_record": {
            "mode": mode,
            "min_trades": MIN_VERDICT_TRADES,
            **({} if include_track_record else {"included": False}),
            "strategies": track,
        },
    }


def invalidate_scorecard() -> None:
    """Retire in-flight generations too, including a post-key-change refresh."""
    with _refresh_lock:
        for job in _active.values():
            job.future.set_exception(ProprScorecardUnavailable(_CHANGED))
        _active.clear()
        for entry in (_cache, _summary_cache):
            entry.clear()
            entry.update(at=0.0, value=None)


def _build_now(*, include_track_record: bool = True) -> dict:
    from forven import propr_mirror
    from forven.exchange import propr

    # Share cold account discovery with the overview. Never wait for venue
    # I/O inside a DB scope or trust the previous key's adapter cache.
    identity = propr_overview.ensure_overview_identity(propr)
    if not identity or not identity[1]:
        raise ProprScorecardUnavailable(_REFRESH_ERROR)
    _check_current(check_scope=True)
    job = getattr(_worker, "job", None)
    if job is not None and job.scope[0] != identity:
        raise ProprScorecardUnavailable(_CHANGED)
    with _local_reads():
        halt = propr_mirror.challenge_halt(*identity[1:])
        binding = propr_mirror.mirror_binding()
        scope = challenge_key("mirror", *identity[1:])
        ledger = (propr_mirror.get_state(scope=scope) if binding and binding["scope"] != scope
                  else propr_mirror.get_state())
        state = {
            tid: value for tid, value in ledger.items()
            if (isinstance(value, dict) and matches_account(value, identity[1])
                and (not value.get("attempt_id") or value["attempt_id"] == identity[2]))
        }
        roster = propr_mirror.mirror_roster()
        mode = propr_mirror.roster_mode()
    card = build_scorecard(
        propr,
        roster=roster,
        state=state,
        starting_balance=_num(halt.get("starting_balance")),
        equity=_num(halt.get("equity")),
        mode=mode,
        include_track_record=include_track_record,
    )
    return {**card, "account_id": identity[1], "attempt_id": identity[2] or None}


def _retire(job: _Build, detail: str, entry: dict | None = None) -> None:
    """Called under _refresh_lock. Keep any late worker out of subsequent generations."""
    if _active.get(job.full) is not job:
        return
    _active.pop(job.full)
    if entry is not None:
        entry.update(failed_at=time.monotonic(), scope=job.scope, error=detail)
    job.future.set_exception(ProprScorecardUnavailable(detail))


def _refresh(job: _Build) -> None:
    _worker.job = job
    entry = _cache if job.full else _summary_cache
    try:
        _check_current(check_scope=True)
        value = _build_now() if job.full else _build_now(include_track_record=False)
        _check_current()
        scope = _read_scope()
        with _refresh_lock:
            _check_current()
            if not _same_scope(job.scope, scope):
                raise ProprScorecardUnavailable(_CHANGED)
            entry.update(at=time.monotonic(), value=value, scope=scope, failed_at=None)
            _active.pop(job.full)
            job.future.set_result(value)
    except Exception as exc:
        with _refresh_lock:
            _retire(job, _TIMED_OUT if time.monotonic() >= job.deadline else _REFRESH_ERROR, entry)
        if not isinstance(exc, ProprScorecardUnavailable):
            log.warning("Propr scorecard refresh failed (%s)", type(exc).__name__)
    finally:
        del _worker.job
        _slots[job.full].release()


def _unavailable(cached: dict | None, detail: str) -> dict:
    if cached is None:
        raise ProprScorecardUnavailable(detail)
    return {**cached, "ledger_errors": {**(cached.get("ledger_errors") or {}), "refresh": detail}}


def get_scorecard(
    force: bool = False, *, include_track_record: bool = True, background: bool = False,
) -> dict:
    """Coalesce cold and stale reads without tying an API worker to venue I/O."""
    scope = _read_scope()
    entry = _cache if include_track_record else _summary_cache
    with _refresh_lock:
        if entry.get("scope", scope) != scope:
            entry.clear()
            entry.update(at=0.0, value=None)
        cached = entry["value"]
        now = time.monotonic()
        job = _active.get(include_track_record)
        if job is not None and not _same_scope(job.scope, scope):
            _retire(job, _CHANGED)
            job = None
        if job is not None and now >= job.deadline:
            _retire(job, _TIMED_OUT, entry)
            job = None
        if not force and job is None:
            if entry.get("failed_at") is not None:
                if now - entry["failed_at"] < _RETRY_S:
                    return _unavailable(cached, entry["error"])
            elif cached is not None and now - entry["at"] < _CACHE_TTL_S:
                return cached
        if job is None:
            slots = _slots[include_track_record]
            if not slots.acquire(blocking=False):
                return _unavailable(cached, _TIMED_OUT)
            job = _Build(include_track_record, scope, now + _BUILD_TIMEOUT_S)
            _active[include_track_record] = job
            entry["failed_at"] = None
            try:
                threading.Thread(
                    target=_refresh, args=(job,), name="propr-scorecard-refresh", daemon=True,
                ).start()
            except (RuntimeError, OSError):
                slots.release()
                _retire(job, _REFRESH_ERROR, entry)
                return _unavailable(cached, _REFRESH_ERROR)
    if background:
        return {"pending": True} if cached is None else {**cached, "refreshing": True}
    if cached is not None and not force:
        return cached
    try:
        return job.future.result(timeout=max(0.0, job.deadline - time.monotonic()))
    except TimeoutError as exc:
        with _refresh_lock:
            _retire(job, _TIMED_OUT, entry)
        raise ProprScorecardUnavailable(_TIMED_OUT) from exc
