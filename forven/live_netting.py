"""Live netting engine: many live strategies share each coin on one account.

Hyperliquid keeps ONE net position per coin per account. Without this engine
Forven therefore lets a single live strategy hold a coin at a time and refuses
every other entry. With it:

* each live trade stays its own row (size, direction, entry, stop, target);
* the exchange holds only the **sum** of the rows on a coin. An entry or exit
  sends one order for that strategy's size and the exchange nets it, so a long
  and a short on the same coin offset instead of refusing each other;
* **Forven runs every strategy's stop and target** (``forven.mark_watcher``),
  because one exchange position cannot carry many independent stops;
* one **disaster stop** per coin rests on the exchange for the whole net
  position, just beyond the furthest strategy stop on the net side. It only
  fires when Forven was not there to close the rows first;
* live capital is divided into **slots**, a slot being one full-size position.
  The slot count comes from how many of the live strategies have been in a
  trade at once, capped by what the install's own balance can carry;
* the books are checked against the exchange by **net position per coin**. A
  difference that persists blocks new entries on that coin and is shown to the
  operator, who decides how to resolve it. The engine never trades on its own
  to "fix" a difference.

Master wallet only: it will not turn on while direction books (sub-accounts)
are enabled. Turning it on takes over open live positions; turning it off waits
for them to close.

On by default: an install that has never chosen is switched over by the daemon
(``auto_activate``). An operator can turn it off on the Risk page.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from forven.db import _database_identity, get_db, get_db_immediate, kv_delete, kv_get, kv_set, kv_write_scope
from forven.exchange.entry_guard import EntryBound, NettingAdjustment, account_tag, maintenance_scope
from forven.portfolio.carry import CarryReceipt

log = logging.getLogger("forven.live_netting")

# Its own key, not the shared settings blob: that blob is rewritten whole by the
# Settings page, and the switch must only ever change through set_enabled(),
# which refuses while a live position is open.
SETTINGS_KV_KEY = "forven:live_netting:config"
SLOTS_KV_KEY = "forven:live_netting:slots"
SWEEP_KV_KEY = "forven:live_netting:last_sweep"

DEFAULTS = {
    "live_netting_enabled": False,
    # Share of time the slots must cover; the rest is when an entry is blocked.
    "live_netting_slot_coverage_pct": 95.0,
    # The disaster stop sits this far beyond the furthest strategy stop.
    "live_netting_disaster_gap_pct": 0.5,
    # Operator's own slot count. 0 = calculated.
    "live_netting_slots_override": 0,
}

MIN_ORDER_USD = 10.0
HISTORY_DAYS = 180
SLOT_REFRESH_SECONDS = 3600.0
# A row with no stop of its own still needs a level for the disaster stop.
NO_STOP_FALLBACK_FRAC = 0.10
# A difference between the books and the exchange must be seen on this many
# sweeps in a row before it counts: an order in flight looks like one briefly.
MISMATCH_CONFIRM_SWEEPS = 2
ORDER_SETTLE_SECONDS = 5.0
PENDING_CLOSE_GRACE_SECONDS = 120.0
# After a trade's close order fills, a second close for the same trade is
# refused for this long: by then the first caller has closed the row.
CLOSE_CLAIM_SECONDS = 20.0

# Close refusals that are the engine waiting, not an execution failure: the
# caller retries and must not alert or hand the strategy back for review.
_HOLD_MARKERS = ("not sending another close", "close held for retry")


def is_hold(reason: object) -> bool:
    text = str(reason or "")
    return any(marker in text for marker in _HOLD_MARKERS)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS live_netting_stops (
    coin       TEXT PRIMARY KEY,
    oid        TEXT,
    direction  TEXT NOT NULL,
    size       REAL NOT NULL,
    price      REAL NOT NULL,
    placed_at  TEXT,
    error      TEXT
);
CREATE TABLE IF NOT EXISTS live_netting_closing (
    trade_id   TEXT PRIMARY KEY,
    at         REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS live_netting_carry (
    coin        TEXT PRIMARY KEY,
    units       REAL NOT NULL,
    updated_at  TEXT,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS live_netting_carry_owner (
    coin TEXT PRIMARY KEY REFERENCES live_netting_carry(coin) ON DELETE CASCADE,
    account TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_netting_carry_pending (
    coin TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, before_units REAL NOT NULL,
    order_units REAL NOT NULL, testnet INTEGER NOT NULL, started_at TEXT NOT NULL,
    held_before REAL NOT NULL, account TEXT NOT NULL, client_id TEXT NOT NULL, closing_trade TEXT
);
-- A manual repair and a carry order must compete for the same coin. Keep
-- the existing primary key and pending checks, including on older profiles.
CREATE TABLE IF NOT EXISTS live_netting_adjustment_terms (
    request_id TEXT PRIMARY KEY REFERENCES live_netting_carry_pending(request_id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK (purpose IN ('carry','operator_repair')),
    book TEXT NOT NULL, reduce_only INTEGER NOT NULL CHECK (reduce_only IN (0,1)),
    binding TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_netting_carry_receipts (
    request_id TEXT PRIMARY KEY, account TEXT NOT NULL, venue_id TEXT NOT NULL, coin TEXT NOT NULL,
    payload TEXT NOT NULL, remaining REAL NOT NULL, settled_at TEXT NOT NULL, UNIQUE(account,venue_id)
);
CREATE TABLE IF NOT EXISTS live_netting_carry_fills (
    account TEXT NOT NULL, fill_id TEXT NOT NULL, request_id TEXT NOT NULL,
    PRIMARY KEY(account,fill_id)
);
CREATE TABLE IF NOT EXISTS live_netting_mismatch (
    coin            TEXT PRIMARY KEY,
    book_units      REAL NOT NULL,
    exchange_units  REAL NOT NULL,
    seen            INTEGER NOT NULL DEFAULT 1,
    first_seen      TEXT,
    last_seen       TEXT,
    note            TEXT
);
"""

_enabled_cache: dict = {"at": 0.0, "value": False, "database": None}
_ENABLED_TTL_SECONDS = 2.0
_coin_locks: dict[str, threading.RLock] = {}
_coin_locks_guard = threading.Lock()
_last_order_at: dict[str, float] = {}
# trade_id -> (coin, signed units, time): a close that has filled on the exchange
# while its row is still OPEN for the instant before the caller books it.
_filled_closes: dict[str, tuple[str, float, float]] = {}
_schema_ready: list[tuple[str, int, int, int] | bool] = [False]


# --- small helpers ---------------------------------------------------------------


def coin_of(asset: object) -> str:
    return str(asset or "").strip().upper().split("/", 1)[0]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso() -> str:
    return _now().isoformat()


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _lock(coin: str) -> threading.RLock:
    with _coin_locks_guard:
        return _coin_locks.setdefault(coin, threading.RLock())


def _same(a: float, b: float) -> bool:
    """Two position sizes that differ only by float or lot dust."""
    return abs(a - b) <= max(1e-9, 1e-6 * max(abs(a), abs(b)))


def _ensure_schema() -> None:
    # A new profile or restored database must initialize its own netting tables.
    identity = _database_identity()
    if identity is not None and _schema_ready[0] == identity:
        return
    with get_db() as conn:
        conn.executescript(SCHEMA_SQL)
    _schema_ready[0] = identity or False


def _testnet() -> bool:
    from forven.exchange.hyperliquid import resolve_configured_testnet

    return resolve_configured_testnet(default_testnet=True)


def _notify(event: str, coin: str, title: str, summary: str, *, severity: str = "critical") -> None:
    try:
        from forven.notifications import emit_notification

        emit_notification(
            event, severity=severity, source="live_netting", title=title, summary=summary,
            dedupe_key=f"{event}:{coin}",
        )
    except Exception as exc:  # noqa: BLE001 - an alert must never break an order path
        log.error("live netting: could not send %s alert for %s: %s", event, coin, exc)
    try:
        from forven.db import log_activity

        log_activity(severity if severity != "info" else "info", "live_netting", f"{title}: {summary}")
    except Exception:  # noqa: BLE001
        pass


# --- settings --------------------------------------------------------------------


def settings() -> dict:
    try:
        raw = kv_get(SETTINGS_KV_KEY, {})
    except Exception:  # noqa: BLE001
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    out["live_netting_enabled"] = _as_bool(raw.get("live_netting_enabled"), False)
    for key in ("live_netting_slot_coverage_pct", "live_netting_disaster_gap_pct"):
        value = _float(raw.get(key))
        if value is not None and value >= 0:
            out[key] = value
    out["live_netting_slot_coverage_pct"] = min(max(out["live_netting_slot_coverage_pct"], 50.0), 100.0)
    out["live_netting_disaster_gap_pct"] = min(out["live_netting_disaster_gap_pct"], 20.0)
    try:
        out["live_netting_slots_override"] = max(int(raw.get("live_netting_slots_override") or 0), 0)
    except (TypeError, ValueError):
        out["live_netting_slots_override"] = 0
    return out


def _books_on() -> bool:
    try:
        from forven.exchange import books

        return bool(books.books_enabled())
    except Exception:  # noqa: BLE001 - unknown routing: do not net
        return True


def enabled() -> bool:
    """True when live orders on the master wallet go through the engine.

    A failed read keeps the last known answer. Flipping to "off" on a locked
    database would hand netted trades to the one-position-per-coin rules for a
    moment, and those would misread a shared position.
    """
    now = time.time()
    identity = _database_identity()
    cached = _enabled_cache.copy()
    same_database = identity is not None and cached.get("database") == identity
    if same_database and now - float(cached["at"]) <= _ENABLED_TTL_SECONDS:
        return bool(cached["value"])
    try:
        from forven.sim.clock import is_sim_active

        raw = kv_get(SETTINGS_KV_KEY, {})
        switch = _as_bool(raw.get("live_netting_enabled"), False) if isinstance(raw, dict) else False
        value = switch and not is_sim_active() and not _books_on()
    except Exception as exc:  # noqa: BLE001
        log.warning("live netting: switch unreadable (%s); using this profile's last known state", exc)
        return same_database and bool(cached["value"])
    _enabled_cache.update(at=now, value=value, database=identity)
    return value


def active_for(vault_address: object = None) -> bool:
    """Whether an order on this account is the engine's. Sub-accounts never are."""
    return not vault_address and enabled()


def _invalidate_enabled() -> None:
    _enabled_cache.update(at=0.0, value=False, database=None)


def _switch_chosen() -> bool:
    """Whether this install has a stored choice (on or off) rather than the default."""
    raw = kv_get(SETTINGS_KV_KEY, {})
    return isinstance(raw, dict) and "live_netting_enabled" in raw


def _write_switch(value: bool | None) -> None:
    """Store the switch. None forgets the choice, so the install is back on the default."""
    raw = kv_get(SETTINGS_KV_KEY, {})
    raw = dict(raw) if isinstance(raw, dict) else {}
    if value is None:
        raw.pop("live_netting_enabled", None)
    else:
        raw["live_netting_enabled"] = bool(value)
    kv_set(SETTINGS_KV_KEY, raw)
    _invalidate_enabled()


def _own_order_ids(row: dict) -> list[str]:
    sd = row["signal_data"]
    found = [sd.get("exchange_stop_order_id"), sd.get("exchange_take_profit_order_id"),
             *(sd.get("recovery_open_order_ids") or [])]
    return [str(oid) for oid in found if oid]


def _check_takeover(
    conn: sqlite3.Connection, rows: list[dict], account: str, testnet: bool, *, protected: bool,
) -> None:
    """Only the unchanged wallet and lots may replace their individual stops."""
    if (_books_on() or account != _stop_account(testnet) or _has_unconfirmed_order(rows)
            or open_rows(connection=conn) != rows):
        raise ValueError("Verify the original wallet, trades and pending orders before switching on live netting.")
    for coin in {row["coin"] for row in rows}:
        lots = [row for row in rows if row["coin"] == coin]
        _require_adjustment_wallet(conn, coin, lots, account, testnet)
        if conn.execute(
            """SELECT 1 FROM live_netting_carry_pending WHERE coin=?
               UNION ALL SELECT 1 FROM live_netting_carry WHERE coin=? AND units<>0""", (coin, coin),
        ).fetchone():
            raise ValueError(f"Reconcile the outstanding {coin} adjustment before switching on live netting.")
        if not protected:
            continue
        stop = conn.execute("SELECT * FROM live_netting_stops WHERE coin=?", (coin,)).fetchone()
        receipt = kv_get(_stop_receipt_key(coin))
        net = book_net(coin, lots)
        if (not stop or not stop["oid"] or stop["error"]
                or stop["direction"] != ("long" if net > 0 else "short") or not _same(stop["size"], abs(net))
                or not _stop_matches(receipt, dict(stop), lots, testnet, account)
                or any(stop["oid"] in _own_order_ids(row) for row in lots)):
            raise ValueError(f"Verify the replacement {coin} stop before retiring individual orders.")


def _undo_takeover_stops(
    rows: list[dict], placed: dict[str, str], account: str, wallet: tuple[bool, str],
) -> None:
    """Roll back only this attempt's newly placed orders while the old protection still owns the lots."""
    for coin, oid in placed.items():
        try:
            with _lock(coin):
                with get_db() as conn:
                    _check_takeover(conn, rows, account, wallet[0], protected=False)
                    stop = conn.execute("SELECT * FROM live_netting_stops WHERE coin=?", (coin,)).fetchone()
                    lots = [r for r in rows if r["coin"] == coin]
                    receipt = kv_get(_stop_receipt_key(coin))
                    if (not stop or stop["oid"] != oid or settings()["live_netting_enabled"]
                            or not _stop_matches(receipt, dict(stop), lots, wallet[0], account)):
                        continue
                if not _cancel_stop(coin, oid, wallet):
                    continue
                with kv_write_scope() as conn:
                    if (account == _stop_account(wallet[0]) and conn.execute(
                        "DELETE FROM live_netting_stops WHERE coin=? AND oid=? AND placed_at=?",
                        (coin, oid, stop["placed_at"]),
                    ).rowcount):
                        kv_delete(_stop_receipt_key(coin))
        except Exception:
            log.warning("Review the additional protective stop for %s after interrupted takeover", coin, exc_info=True)


def _take_over_open_positions(rows: list[dict]) -> dict:
    """Verify the replacements, then switch the entire book before retiring individual orders."""
    from forven.exchange.risk import _exit_wallet

    _ensure_schema()
    testnet = _testnet()
    network, owner, account = _exit_wallet(None)
    if network is not testnet or not owner or not account:
        raise ValueError("Verify the original wallet and network before switching on live netting.")
    wallet = (testnet, owner)
    with get_db() as conn:
        _check_takeover(conn, rows, account, testnet, protected=False)
    positions = exchange_positions(testnet, expected_wallet=wallet)
    coins = sorted({r["coin"] for r in rows})
    for coin in coins:
        books, held = book_net(coin, rows), float(positions.get(coin, 0.0))
        if not _same(books, held):
            raise ValueError(
                f"{coin}: Forven's live trades add up to {books:g} but the exchange holds {held:g}. "
                "Nothing was changed. Fix that difference first, then turn the engine on."
            )

    # Keep individual orders in service throughout the venue calls. A pending
    # placement, a changed wallet or a competing close cannot authorize cleanup.
    placed: dict[str, str] = {}
    try:
        for coin in coins:
            state = refresh_disaster_stop(coin, testnet=testnet, takeover=(account, rows, placed))
            if state not in ("placed", "kept"):
                raise ValueError(
                    f"Unverified disaster stop on {coin}. Nothing was changed on the individual trades. "
                    "Review the wallet and its protective orders before trying again."
                )

        with kv_write_scope() as conn:
            _check_takeover(conn, rows, account, testnet, protected=True)
            for row in rows:
                data = {**row["signal_data"], "netting": True, "netting_taken_over_at": _iso(),
                        "netting_account": account}
                conn.execute("UPDATE trades SET signal_data=? WHERE id=?", (json.dumps(data), row["trade_id"]))
            _write_switch(True)
            netted = open_rows(connection=conn)
    except Exception:
        _undo_takeover_stops(rows, placed, account, wallet)
        raise
    rows = netted
    _invalidate_enabled()
    try:
        from forven.mark_watcher import invalidate_armed_cache

        invalidate_armed_cache()
    except Exception:  # noqa: BLE001
        pass

    leftover: list[str] = []
    for row in rows:
        orders = _own_order_ids(row)
        failed = []
        for oid in orders:
            try:
                with get_db() as conn:
                    _check_takeover(conn, rows, account, testnet, protected=True)
                if not _cancel_stop(row["coin"], oid, wallet):
                    failed.append(oid)
            except Exception:  # noqa: BLE001
                failed.append(oid)
        if not failed:
            try:
                with kv_write_scope() as conn:
                    _check_takeover(conn, rows, account, testnet, protected=True)
                    row["signal_data"].update(
                        exchange_stop_requested=False, exchange_take_profit_requested=False,
                        exchange_stop_order_id=None, exchange_take_profit_order_id=None, recovery_open_order_ids=[],
                    )
                    conn.execute(
                        "UPDATE trades SET signal_data=? WHERE id=?", (json.dumps(row["signal_data"]), row["trade_id"]),
                    )
            except ValueError:
                # Already switched. Keep the identifiers if a newer owner has
                # taken over the lot while the cancellation was in flight.
                failed = orders
        leftover.extend(f"{row['coin']} #{oid}" for oid in failed)
    if leftover:
        _notify(
            "live_netting_takeover_leftover", "takeover",
            "Old stop orders may still be resting",
            "The engine is on, but these orders could not be confirmed cancelled: "
            f"{', '.join(leftover)}. Check the open orders on the exchange and cancel them by hand.",
            severity="warning",
        )
    return {"taken_over": [r["trade_id"] for r in rows], "coins": coins, "uncancelled": leftover}


BOOKS_NOTICE_KV_KEY = "forven:live_netting:books_notice_sent"


def _tell_books_users_once() -> None:
    try:
        if kv_get(BOOKS_NOTICE_KV_KEY, None):
            return
        kv_set(BOOKS_NOTICE_KV_KEY, {"at": _iso()})
    except Exception:  # noqa: BLE001 - a notice must never break the daemon pass
        return
    _notify(
        "live_netting_books_on", "install",
        "Shared coins is off while you use separate long and short accounts",
        "Live strategies can now share coins, but only on the main wallet. To switch: with no live position open, "
        "move the USDC from both sub-accounts back to your main wallet on Hyperliquid (Sub-Accounts page, Transfer), "
        "then turn off Settings > Hyperliquid > \"Separate long and short accounts\". Shared coins turns on by itself "
        "within a minute.",
        severity="info",
    )


AUTO_RETRY_SECONDS = 600.0
_auto_last_try = [0.0]


def auto_activate() -> str | None:
    """Switch an install over by itself. Returns what happened, None when nothing to do.

    The engine is the default way to trade live. The stored switch stays the
    one source of truth (so a position is never under two sets of rules); an
    install that has never chosen is moved onto the engine here, with any open
    live positions taken over the safe way. An operator who turned it off is
    left alone. If the takeover cannot be done cleanly it changes nothing,
    tells the operator once, and tries again later.
    """
    if _switch_chosen():
        return None  # already on, or the operator's own choice
    if _books_on():
        # Sub-account trading keeps the one-position-per-coin rules. Say once how
        # to switch, so the operator is not left wondering why nothing changed.
        _tell_books_users_once()
        return None
    from forven.sim.clock import is_sim_active

    if is_sim_active():
        return None  # a simulation never touches the real switch or the exchange
    now = time.time()
    if now - _auto_last_try[0] < AUTO_RETRY_SECONDS:
        return None
    _auto_last_try[0] = now
    try:
        out = set_enabled(True)
    except Exception as exc:  # noqa: BLE001 - nothing was changed; retry later
        log.warning("live netting: could not switch this install over yet: %s", exc)
        _notify(
            "live_netting_auto_activation_waiting", "install",
            "Shared coins not switched on yet",
            f"Forven tried to move live trading onto the shared-coin engine and left everything as it was: {exc} "
            "It will try again in 10 minutes. You can also turn it on from the Risk page.",
            severity="warning",
        )
        return f"waiting: {exc}"
    taken = len((out.get("takeover") or {}).get("taken_over") or [])
    _notify(
        "live_netting_auto_activated", "install",
        "Live strategies can now share coins",
        "Live trading now runs on the shared-coin engine: any number of live strategies can trade the same coin, "
        "Forven runs each strategy's stop and target, and one disaster stop per coin rests on the exchange. "
        + (f"{taken} open live position(s) were taken over. " if taken else "")
        + "You can turn it off on the Risk page.",
        severity="info",
    )
    return "activated"


def set_enabled(value: bool) -> dict:
    """Turn the engine on or off.

    On: open live positions are taken over (see ``_take_over_open_positions``).
    Off: refused while a live position is open. Several strategies may share a
    coin by then, and the one-position-per-coin rules cannot hold that.
    """
    value = bool(value)
    current = bool(settings()["live_netting_enabled"])
    if value == current:
        return status()
    if value and _books_on():
        raise ValueError(
            "\"Separate long and short accounts\" (direction books) is on. The shared-coin engine runs "
            "on the main wallet only: move the USDC from both sub-accounts to the main wallet, then "
            "turn that setting off in Settings > Hyperliquid."
        )
    rows = open_rows()
    takeover = None
    if value and rows:
        takeover = _take_over_open_positions(rows)
    elif rows:
        coins = ", ".join(sorted({r["coin"] for r in rows}))
        raise ValueError(
            f"{len(rows)} live position(s) are open ({coins}). The engine can be turned off once they "
            "have closed: the old rules allow only one position per coin."
        )
    else:
        with kv_write_scope() as conn:
            if open_rows(connection=conn) or (value and _books_on()):
                raise ValueError("The live trades or wallet routing changed. Review them before switching.")
            _write_switch(value)
    try:
        from forven.db import log_activity

        log_activity("warning", "live_netting", f"Live netting engine turned {'ON' if value else 'OFF'}")
    except Exception:  # noqa: BLE001
        pass
    out = status()
    if takeover:
        out["takeover"] = takeover
    return out


def update_settings(
    *, slots_override: int | None = None, slot_coverage_pct: float | None = None,
    disaster_gap_pct: float | None = None,
) -> dict:
    """Operator's settings. None leaves a value as it is; 0 slots = calculated."""
    raw = kv_get(SETTINGS_KV_KEY, {})
    raw = dict(raw) if isinstance(raw, dict) else {}
    if slots_override is not None:
        if int(slots_override) < 0:
            raise ValueError("Slots must be 0 (calculated) or more.")
        raw["live_netting_slots_override"] = int(slots_override)
    if slot_coverage_pct is not None:
        if not 50.0 <= float(slot_coverage_pct) <= 100.0:
            raise ValueError("Slot coverage must be between 50 and 100 percent.")
        raw["live_netting_slot_coverage_pct"] = float(slot_coverage_pct)
    if disaster_gap_pct is not None:
        if not 0.0 <= float(disaster_gap_pct) <= 20.0:
            raise ValueError("The disaster stop gap must be between 0 and 20 percent.")
        raw["live_netting_disaster_gap_pct"] = float(disaster_gap_pct)
    kv_set(SETTINGS_KV_KEY, raw)
    return status()


# --- the books -------------------------------------------------------------------


def _armed_levels(sd: dict) -> tuple[float | None, float | None]:
    """(stop, target) Forven enforces for a row: the same levels the mark watcher arms."""
    def pos(value: object) -> float | None:
        number = _float(value)
        return number if number is not None and number > 0 else None

    stop = pos(sd.get("stop_loss_price")) or pos(sd.get("stop_loss"))
    manual = str(sd.get("stop_loss_source") or "").strip().lower() == "manual"
    if sd.get("kernel_managed") and not manual and not sd.get("late_entry"):
        effective = pos(sd.get("effective_stop_price"))
        if effective is not None:
            stop = effective
    target = pos(sd.get("take_profit_price")) or pos(sd.get("take_profit"))
    return stop, target


def open_rows(coin: str | None = None, *, connection: sqlite3.Connection | None = None) -> list[dict]:
    """OPEN live trades on the master wallet: the rows the exchange position is the sum of."""
    from forven.trade_state import is_local_only_paper_trade, parse_trade_signal_data

    from contextlib import nullcontext
    with (nullcontext(connection) if connection is not None else get_db()) as conn:
        raw = conn.execute(
            "SELECT * FROM trades WHERE status = 'OPEN' "
            "AND LOWER(COALESCE(execution_type, 'live')) = 'live'"
        ).fetchall()
    out: list[dict] = []
    wanted = coin_of(coin) if coin else None
    for item in raw:
        trade = dict(item)
        book = str(trade.get("book") or "").strip().lower()
        if book not in ("", "main"):
            continue  # routed to a sub-account or a named wallet: not the engine's
        if is_local_only_paper_trade(trade):
            continue
        row_coin = coin_of(trade.get("asset"))
        if not row_coin or (wanted and row_coin != wanted):
            continue
        size = abs(_float(trade.get("size")) or 0.0)
        if size <= 0:
            continue
        sd = parse_trade_signal_data(trade.get("signal_data"))
        stop, target = _armed_levels(sd)
        side = -1 if str(trade.get("direction") or "long").strip().lower() == "short" else 1
        entry = (
            _float(trade.get("fill_entry_price")) or _float(trade.get("entry_price"))
            or _float(trade.get("signal_entry_price"))
        )
        out.append({
            "trade_id": str(trade.get("id")),
            "strategy_id": str(trade.get("strategy_id") or trade.get("strategy") or ""),
            "coin": row_coin,
            "side": side,
            "size": size,
            "entry_price": entry,
            "confirmed": bool((_float(trade.get("fill_entry_price")) or 0) > 0
                              and not sd.get("pending_open_reconcile") and not sd.get("fill_persistence_failed")),
            "stop_price": stop,
            "target_price": target,
            "leverage": _float(trade.get("leverage")) or 1.0,
            "exchange_leverage": _float(sd.get("exchange_leverage")),
            "opened_at": trade.get("opened_at"),
            "signal_data": sd,
        })
    return out


def book_net(coin: str, rows: list[dict] | None = None) -> float:
    rows = open_rows(coin) if rows is None else [r for r in rows if r["coin"] == coin_of(coin)]
    return float(sum((Decimal(str(r["side"])) * Decimal(str(r["size"])) for r in rows), Decimal("0")))


def expected_position(coin: str, rows: list[dict] | None = None) -> float:
    """What the exchange should hold now: the books plus the carry, less closes
    that have filled (or were carried) but whose row the caller has not closed yet."""
    coin = coin_of(coin)
    rows = open_rows(coin) if rows is None else [r for r in rows if r["coin"] == coin]
    net_dec = sum((Decimal(str(r["side"])) * Decimal(str(r["size"])) for r in rows), Decimal("0"))
    net_dec += Decimal(str(carry(coin)))
    open_ids = {r["trade_id"] for r in rows}
    now = time.time()
    for trade_id, (fill_coin, units, at) in list(_filled_closes.items()):
        if now - at > CLOSE_CLAIM_SECONDS or (fill_coin == coin and trade_id not in open_ids):
            _filled_closes.pop(trade_id, None)
        elif fill_coin == coin:
            net_dec -= Decimal(str(units))
    return float(net_dec)


# --- carry: closes too small to send ----------------------------------------------
#
# Closing one strategy's slice can need an order under the exchange's $10
# minimum (a $9.60 probation long, say, after the price fell). When that order
# would add to the position, or reduce only part of it, the exchange refuses
# it. Such a close is booked at the mid without an order, and the units the
# exchange still holds for it are carried here: the coin's expected position is
# the books plus the carry. The carry is sent with the next close on the coin
# that takes it past the minimum, by the sweep once it is worth $10, or as a
# reduce-only flatten once no live trade is left on the coin.


def carry(coin: str) -> float:
    """Units the exchange holds on top of the books for closes too small to send."""
    _ensure_schema()
    with get_db() as conn:
        row = conn.execute("SELECT units FROM live_netting_carry WHERE coin = ?", (coin_of(coin),)).fetchone()
    return float(row["units"]) if row else 0.0


def carries() -> dict[str, float]:
    _ensure_schema()
    with get_db() as conn:
        rows = conn.execute("SELECT coin, units FROM live_netting_carry").fetchall()
    return {str(r["coin"]): float(r["units"]) for r in rows if not _same(float(r["units"]), 0.0)}


def _owned_carry(conn: sqlite3.Connection, coin: str, account: str | None) -> float:
    """A matching balance cannot establish the wallet of a pre-upgrade residual."""
    row = conn.execute(
        """SELECT c.units,o.account FROM live_netting_carry c
           LEFT JOIN live_netting_carry_owner o USING(coin) WHERE c.coin=?""", (coin,),
    ).fetchone()
    if not account or (row and row["account"] != account):
        raise ValueError("Verify the original carry wallet and network.")
    return float(row["units"]) if row else 0.0


def _write_carry(
    conn: sqlite3.Connection, coin: str, units: float, note: str | None, *, account: str | None,
) -> None:
    _owned_carry(conn, coin, account)
    if _same(units, 0.0) or abs(units) < 1e-9:
        conn.execute("DELETE FROM live_netting_carry WHERE coin = ?", (coin,))
    else:
        conn.execute(
            "INSERT INTO live_netting_carry (coin, units, updated_at, note) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(coin) DO UPDATE SET units = excluded.units, updated_at = excluded.updated_at, "
            "note = excluded.note",
            (coin, float(units), _iso(), note),
        )
        conn.execute(
            "INSERT INTO live_netting_carry_owner(coin,account) VALUES (?,?) ON CONFLICT(coin) DO NOTHING",
            (coin, account),
        )


def _set_carry(coin: str, units: float, note: str | None = None) -> None:
    _ensure_schema()
    account = _stop_account(_testnet())
    with get_db_immediate() as conn:
        _write_carry(conn, coin_of(coin), units, note, account=account)


def _carry_pending(coin: str) -> bool:
    _ensure_schema()
    with get_db() as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM live_netting_carry_pending WHERE coin=?",
                (coin_of(coin),),
            ).fetchone()
        )


def _require_adjustment_wallet(
    conn: sqlite3.Connection, coin: str, rows: list[dict], account: str | None, testnet: bool,
) -> float:
    from forven.daemon import account_scope
    from forven.exchange.hyperliquid import _configured_main_wallet
    from forven.portfolio import maker_close

    address = _configured_main_wallet()
    if not account or account != maker_close.netting_account_tag(address, testnet):
        raise ValueError("Verify the original wallet and network before adjusting the book.")
    carried = _owned_carry(conn, coin, account)
    for row in rows:
        if row["signal_data"].get("netting_account") not in (None, account):
            raise ValueError("Verify the original trade wallet and network.")
        maker_close.require_entry_owner(
            conn, row["trade_id"], account_tag(address), testnet=testnet, scope_lookup=account_scope,
        )
    return carried


def _adjustment_binding(conn: sqlite3.Connection, request_id: str, purpose: str, book: str, reduce: int) -> str:
    """Bind the original order, wallet and inventory through settlement and late receipt replay."""
    from forven.portfolio.models import identity

    row = conn.execute(
        """SELECT coin,request_id,before_units,order_units,testnet,started_at,held_before,account,client_id,closing_trade
           FROM live_netting_carry_pending WHERE request_id=?""", (request_id,),
    ).fetchone()
    if not row:
        raise ValueError("carry_claim_changed")
    return identity(dict(row), purpose, book, reduce)


def _check_adjustment_binding(
    conn: sqlite3.Connection, request_id: str, *, legacy_receipt: bool = False,
) -> None:
    terms = conn.execute(
        "SELECT purpose, book, reduce_only, binding FROM live_netting_adjustment_terms WHERE request_id=?",
        (request_id,),
    ).fetchone()
    # Previously-issued carry requests used a decimal nanosecond timestamp.
    # Retain their receipt recovery without accepting a newer detached repair.
    if (legacy_receipt and not terms and request_id.startswith("netting-carry:")
            and request_id.rsplit(":", 1)[-1].isdigit() and len(request_id.rsplit(":", 1)[-1]) < 32):
        return
    if not terms or terms["binding"] != _adjustment_binding(
        conn, request_id, terms["purpose"], terms["book"], terms["reduce_only"],
    ):
        raise ValueError("carry_claim_changed")


def _reserve_adjustment(
    conn: sqlite3.Connection, coin: str, *, before: float, owed: float, testnet: bool, held: float,
    account: str, reduce_only: bool, purpose: str, rows: list[dict], closing_trade: str | None = None,
) -> str | None:
    from uuid import uuid4

    from forven.exchange.hyperliquid import _build_order_cloids

    carried = _require_adjustment_wallet(conn, coin, rows, account, testnet)
    request_id = f"netting-{purpose}:{coin}:{uuid4().hex}"
    label = "exit" if reduce_only else "entry"
    client_id = str(_build_order_cloids(request_id, [label])[label])
    if not _same(before, carried):
        return None
    changed = conn.execute(
        """INSERT INTO live_netting_carry_pending
           (coin,request_id,before_units,order_units,testnet,started_at,held_before,account,client_id,closing_trade)
           VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(coin) DO NOTHING""",
        (coin, request_id, before, owed, int(testnet), _iso(), held, account, client_id, closing_trade),
    ).rowcount
    if not changed:
        return None
    book = _stop_book(rows)
    binding = _adjustment_binding(conn, request_id, purpose, book, int(reduce_only))
    conn.execute(
        """INSERT INTO live_netting_adjustment_terms(request_id,purpose,book,reduce_only,binding)
           VALUES (?,?,?,?,?)""", (request_id, purpose, book, int(reduce_only), binding),
    )
    return request_id


def _claim_carry(
    coin: str,
    before: float,
    owed: float,
    testnet: bool,
    *,
    held: float,
    closing_trade: str | None = None,
    close_book: str | None = None,
    reduce_only: bool = False,
) -> str | None:
    """Record a possible send before I/O. Never expire an ambiguous IOC into a retry."""
    account = _stop_account(testnet)
    if not account or (not testnet and not closing_trade and not _same(before, owed)):
        return None
    with get_db_immediate() as conn:
        if closing_trade:
            signed = Decimal(str(owed)) - Decimal(str(before))
            if not close_book or shared_close_inventory(
                conn, coin, closing_trade, float(abs(signed)), held, testnet,
                side=1 if signed > 0 else -1, expected_account=account,
            ) != close_book:
                raise ValueError("Shared book changed before carry submission")
        return _reserve_adjustment(
            conn, coin, before=before, owed=owed, testnet=testnet, held=held, account=account,
            reduce_only=reduce_only, purpose="carry", rows=open_rows(coin, connection=conn),
            closing_trade=closing_trade,
        )


def _finish_carry(coin: str, request_id: str, units: float) -> None:
    account = _stop_account(_testnet())
    with get_db_immediate() as conn:
        _check_adjustment_binding(conn, request_id)
        row = conn.execute(
            """SELECT before_units,coalesce(c.units,0),p.account,a.purpose FROM live_netting_carry_pending p
               JOIN live_netting_adjustment_terms a USING(request_id)
               LEFT JOIN live_netting_carry c USING(coin) WHERE p.coin=? AND p.request_id=?""",
            (coin, request_id),
        ).fetchone()
        if not row or not _same(row[0], row[1]) or row["account"] != account or row["purpose"] != "carry":
            raise ValueError("carry changed during settlement")
        _write_carry(conn, coin, units, "left over from a partly filled carry order", account=account)
        conn.execute("DELETE FROM live_netting_carry_pending WHERE request_id=?", (request_id,))


def _carry_quantity(result: object, amount: float) -> float | None:
    if not isinstance(result, dict) or result.get("error") or isinstance(result.get("filled_size"), bool):
        return None
    quantity = _float(result.get("filled_size"))
    if quantity is None or not math.isfinite(quantity) or not 0 < quantity <= abs(amount):
        return None
    return quantity


def _is_min_order_refusal(reason: object) -> bool:
    from forven.execution_results import definitive_open_refusal

    text = (definitive_open_refusal(reason) or "").lower()
    return "minimum value" in text or "min trade ntl" in text


def coin_leverage(coin: str) -> float:
    """Highest exchange leverage any open row on the coin was sized with."""
    return max((r["exchange_leverage"] or 0.0 for r in open_rows(coin)), default=0.0)


def disaster_level(
    rows: list[dict],
    net_units: float,
    gap_pct: float,
    *,
    carry_mark: float | None = None,
) -> tuple[str, float] | None:
    """(position side, trigger price): just beyond the furthest stop on the net side.

    When only carried units remain on the net side (no strategy rows on that side),
    synthesizes a protective fallback stop from ``carry_mark`` so carry is never
    left without an exchange emergency stop.
    """
    gap = max(gap_pct, 0.0) / 100.0
    if _same(net_units, 0.0):
        return None
    side = 1 if net_units > 0 else -1
    stops: list[float] = []
    for row in rows:
        if row["side"] != side:
            continue
        stop = row.get("stop_price")
        if not stop and row.get("entry_price"):
            stop = row["entry_price"] * (1.0 - side * NO_STOP_FALLBACK_FRAC)
        if stop:
            stops.append(float(stop))
    if not stops and carry_mark and math.isfinite(float(carry_mark)) and float(carry_mark) > 0:
        stops.append(float(carry_mark) * (1.0 - side * NO_STOP_FALLBACK_FRAC))
    if not stops:
        return None
    if side > 0:
        return "long", min(stops) * (1.0 - gap)
    return "short", max(stops) * (1.0 + gap)


# --- reading the exchange --------------------------------------------------------


def verified_exchange_positions(payload: object) -> list[dict[str, object]]:
    """Validate every row before any consumer infers that a position is absent."""
    from forven.exchange.risk import _normalize_exchange_positions

    if not isinstance(payload, dict) or payload.get("error") or payload.get("degraded"):
        raise ValueError("Exchange positions are unavailable. Verify the account and retry.")
    return _normalize_exchange_positions(payload.get("positions"))


def _parse_positions(rows: list[dict[str, object]]) -> dict[str, float]:
    """Convert risk-normalized positions into signed sizes."""
    out: dict[str, float] = {}
    for row in rows:
        coin = coin_of(row["asset"])
        size = float(row["size"])
        if row["direction"] == "short":
            size = -size
        out[coin] = out.get(coin, 0.0) + size
    return out


def exchange_positions(
    testnet: bool | None = None, *, expected_wallet: tuple[bool, str] | None = None,
) -> dict[str, float]:
    """Signed net position per coin on the master wallet. Raises when unreadable."""
    from forven.exchange.hyperliquid import get_positions

    bound = {"expected_wallet": expected_wallet} if expected_wallet else {}
    payload = get_positions(testnet=_testnet() if testnet is None else testnet, **bound)
    return _parse_positions(verified_exchange_positions(payload))


def _orders_by_coin(open_orders: object) -> dict[str, dict[str, dict]]:
    """Validate the whole snapshot before treating any missing stop as fired."""
    incomplete = "Incomplete exchange orders. Wait for a complete wallet update."
    if not isinstance(open_orders, list):
        raise ValueError(incomplete)
    out: dict[str, dict[str, dict]] = {}
    for order in open_orders:
        if not isinstance(order, dict):
            raise ValueError(incomplete)
        asset = order.get("coin") or order.get("asset")
        oid = order.get("oid") or order.get("orderId") or order.get("order_id")
        if (
            not isinstance(asset, str) or not coin_of(asset)
            or type(oid) not in (int, str) or not str(oid).strip()
        ):
            raise ValueError(incomplete)
        by_id = out.setdefault(coin_of(asset), {})
        order_id = str(oid).strip()
        if order_id in by_id:
            raise ValueError(incomplete)
        by_id[order_id] = order
    return out


# --- mismatch state --------------------------------------------------------------


def mismatches(*, confirmed_only: bool = False) -> dict[str, dict]:
    _ensure_schema()
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM live_netting_mismatch").fetchall()
    out = {}
    for row in rows:
        item = dict(row)
        item["confirmed"] = int(item.get("seen") or 0) >= MISMATCH_CONFIRM_SWEEPS
        if confirmed_only and not item["confirmed"]:
            continue
        out[str(item["coin"])] = item
    return out


def coin_block_reason(coin: str) -> str | None:
    """Why no new entry may be taken on this coin now, or None."""
    if _carry_pending(coin):
        return f"{coin_of(coin)}: carry settlement is unconfirmed. Verify the original order and fills."
    item = mismatches().get(coin_of(coin))
    if not item:
        return None
    if item.get("note"):
        # A vanished protective order or a changed wallet warrants an
        # immediate entry hold, even during the normal two-sample check.
        return f"{coin_of(coin)}: {item['note']}"
    if not item["confirmed"]:
        return None
    return (
        f"the books and the exchange disagree on {coin_of(coin)} (books {item['book_units']:g}, "
        f"exchange {item['exchange_units']:g}). New entries on it are paused until that is resolved "
        "on the Live netting page."
    )


def _record_mismatch(coin: str, book: float, held: float, note: str | None = None) -> int:
    _ensure_schema()
    now = _iso()
    with get_db() as conn:
        row = conn.execute("SELECT seen FROM live_netting_mismatch WHERE coin = ?", (coin,)).fetchone()
        seen = int(row["seen"]) + 1 if row else 1
        conn.execute(
            "INSERT INTO live_netting_mismatch (coin, book_units, exchange_units, seen, first_seen, last_seen, note) "
            "VALUES (?, ?, ?, 1, ?, ?, ?) "
            "ON CONFLICT(coin) DO UPDATE SET book_units = excluded.book_units, "
            "exchange_units = excluded.exchange_units, seen = live_netting_mismatch.seen + 1, "
            "last_seen = excluded.last_seen, note = excluded.note",
            (coin, book, held, now, now, note),
        )
    return seen


def _clear_mismatch(coin: str) -> None:
    _ensure_schema()
    with get_db() as conn:
        conn.execute("DELETE FROM live_netting_mismatch WHERE coin = ?", (coin,))


# --- one close per trade ---------------------------------------------------------
#
# A reduce-only close cannot be sent twice by mistake: the second finds nothing
# to reduce. On a shared position it can, and it would sell another strategy's
# part. The mark watcher, the scanner and an operator's manual close can all
# reach the same trade within a second of each other, from different processes,
# so the claim lives in the database.


def _claim_close(trade_id: str, *, account: str | None = None, testnet: bool | None = None) -> str | None:
    """Reserve the right to close this trade. Returns why not, or None when claimed."""
    _ensure_schema()
    now = time.time()
    with get_db_immediate() as conn:
        row = conn.execute("SELECT status,signal_data,asset FROM trades WHERE id = ?", (trade_id,)).fetchone()
        if row is not None:
            if conn.execute(
                """SELECT 1 FROM live_netting_carry_pending p JOIN live_netting_adjustment_terms USING(request_id)
                   WHERE p.coin=? AND purpose='operator_repair'""", (coin_of(row["asset"]),),
            ).fetchone():
                return "operator repair requires reconciliation"
            try:
                signal = json.loads(row["signal_data"] or "{}")
            except (TypeError, ValueError):
                return "unreadable close state"
            if not isinstance(signal, dict):
                return "unreadable close state"
            if "pending_maker_close" in signal:
                return "maker close requires reconciliation"
            if signal.get("pending_close_reconcile"):
                return "close requires reconciliation"
            if signal.get("netting_account") and signal["netting_account"] != account:
                return "verify the trade's original wallet and network"
            if testnet is not None:
                from forven.daemon import account_scope
                from forven.exchange.hyperliquid import _configured_main_wallet
                from forven.portfolio import maker_close

                try:
                    maker_close.require_entry_owner(
                        conn, trade_id, account_tag(_configured_main_wallet()), testnet=testnet, scope_lookup=account_scope,
                    )
                except ValueError:
                    return "verify the trade's original wallet and network"
        if row is not None and str(row["status"] or "").strip().upper() != "OPEN":
            return "trade is already closed"
        claim = conn.execute("SELECT at FROM live_netting_closing WHERE trade_id = ?", (trade_id,)).fetchone()
        if claim is not None and now - float(claim["at"]) < CLOSE_CLAIM_SECONDS:
            return "a close for this trade was just sent"
        conn.execute(
            "INSERT INTO live_netting_closing (trade_id, at) VALUES (?, ?) "
            "ON CONFLICT(trade_id) DO UPDATE SET at = excluded.at",
            (trade_id, now),
        )
        conn.execute("DELETE FROM live_netting_closing WHERE at < ?", (now - 3600.0,))
    return None


def _release_close(trade_id: str) -> None:
    try:
        with get_db() as conn:
            conn.execute("DELETE FROM live_netting_closing WHERE trade_id = ?", (trade_id,))
    except Exception as exc:  # noqa: BLE001 - the claim expires on its own
        log.debug("live netting: close claim for %s not released: %s", trade_id, exc)


def reduction_booked(trade_id: str, quantity: float) -> None:
    """The residual is now durable. Do not subtract an in-flight slice a second time."""
    pending = _filled_closes.get(trade_id)
    if not pending or abs(pending[1]) != quantity:
        return
    with _lock(pending[0]):
        if _filled_closes.get(trade_id) == pending:
            _filled_closes.pop(trade_id, None)
            _release_close(trade_id)


# --- orders ----------------------------------------------------------------------


def _resolve_unknown_fill(result: dict, coin: str, held_before: float, signed_units: float,
                          testnet: bool, price_key: str) -> dict:
    """An order whose reply carried no fill price: read the position to see what filled.

    The legacy path parks such an order for the one-position-per-coin reconcile
    to work out later. Here the position is shared, so it is settled at once:
    the change in the exchange position is what filled, priced at the mid the
    order was sent against (and flagged as an estimate).
    """
    try:
        held_after = exchange_positions(testnet).get(coin, 0.0)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"order sent on {coin} but its fill could not be confirmed ({exc})"}
    moved = held_after - held_before
    filled = abs(moved) if moved * signed_units > 0 else 0.0
    if filled <= max(1e-9, abs(signed_units) * 1e-6):
        return {"error": f"order on {coin} did not fill"}
    out = dict(result)
    out.pop("fill_price_unknown", None)
    out[price_key] = out.get("mid")
    out["filled_size"] = min(filled, abs(signed_units))
    out["netting_fill_price_estimated"] = True
    return out


def _require_increase_allowed() -> None:
    from forven.exchange.risk import is_trading_allowed

    allowed, reason = is_trading_allowed()
    if not allowed:
        raise ValueError(f"Cannot increase exposure. {reason}")


def shared_close_inventory(
    conn: sqlite3.Connection, coin: str, trade_id: str, units: float, held: float, testnet: bool,
    *, side: int, claim: dict | None = None, expected_account: str | None = None,
) -> str:
    """Bind a through-zero or carried close to the book that explains the wallet position.

    Rebuild this snapshot after pricing and before every signed attempt. Only the
    closing trade's own durable claim may appear between those two reads.
    """
    from forven.portfolio import maker_close
    from forven.portfolio.book import kv
    from forven.portfolio.models import identity
    from forven.portfolio.sizing import decimal, positive

    account = _stop_account(testnet)
    if (not conn.in_transaction or not account or _books_on()
            or (expected_account is not None and account != expected_account)
            or not _as_bool(kv(conn, SETTINGS_KV_KEY).get("live_netting_enabled"))
            or conn.execute("SELECT 1 FROM live_netting_carry_pending WHERE coin=?", (coin,)).fetchone()):
        raise ValueError("Shared wallet or carry unavailable")
    rows = open_rows(coin, connection=conn)
    owed = decimal(_require_adjustment_wallet(conn, coin, rows, account, testnet))
    leg = next((row for row in rows if row["trade_id"] == trade_id), None)
    if (not leg or leg["side"] != side or not 0 < units <= leg["size"]
            or (claim is not None and held * side >= units)
            or sum((r["side"] * positive(r["size"]) for r in rows), owed) != decimal(held)):
        raise ValueError("Shared position changed")
    if claim is not None:
        data = leg["signal_data"]
        if data.get(maker_close.KEY) != claim or not data.get("pending_close_reconcile"):
            raise ValueError("Shared close changed")
        data.pop(maker_close.KEY)
        data.pop("pending_close_reconcile")
        data.pop("pending_close_reconcile_at", None)
    if _has_unconfirmed_order(rows):
        raise ValueError("Unconfirmed shared position")
    lots = []
    for row in sorted(rows, key=lambda item: item["trade_id"]):
        original = conn.execute(
            """SELECT t.strategy,t.source,t.asset,t.direction,t.size,t.book,t.entry_price,t.fill_entry_price,
                      c.account_tag,s.account_tag AS submitted_owner,s.client_id,s.units,s.price_limit,
                      a.venue_id,a.price,a.units AS confirmed_units,l.at
               FROM trades t LEFT JOIN portfolio_strict_context c ON c.trade_id=t.id
               LEFT JOIN portfolio_strict_submissions s ON s.trade_id=t.id
               LEFT JOIN portfolio_strict_acknowledgements a ON a.trade_id=t.id
               LEFT JOIN live_netting_closing l ON l.trade_id=t.id WHERE t.id=?""", (row["trade_id"],),
        ).fetchone()
        entry_oid = row["signal_data"].get("entry_exchange_order_id")
        if (not original or original["direction"] not in ("long", "short") or original["size"] <= 0
                or (row["trade_id"] != trade_id and original["at"] is not None
                    and original["at"] > time.time() - CLOSE_CLAIM_SECONDS)
                or not row["confirmed"]
                or (original["account_tag"] and (
                    not original["submitted_owner"] or positive(original["units"]) < positive(row["size"])
                ))
                or (original["venue_id"] and (
                    positive(original["confirmed_units"]) < positive(row["size"])
                    or positive(original["price"]) != positive(row["entry_price"])
                    or (entry_oid is not None and str(entry_oid) != str(original["venue_id"]))
                ))
                or row["signal_data"].get("reconcile_account") not in (None, account)):
            raise ValueError("Shared lot unverified")
        # A cleared marker or mark-to-market telemetry does not change ownership.
        lots.append((row["trade_id"], row["strategy_id"], row["opened_at"], row["leverage"],
                     row["signal_data"].get("netting_account"), entry_oid,
                     tuple(original)))
    return identity(account, coin, trade_id, positive(units), decimal(held), owed, lots)


def _adjustment_guard(
    coin: str, request_id: str, *, testnet: bool, reduce_only: bool, purpose: str,
    owed: float, rows: list[dict] | None = None,
) -> Callable[[str, bool], None]:
    """Verify each signed attempt against the persisted leg, after waiting or pricing."""
    from forven.exchange.hyperliquid import _build_order_cloids
    from forven.portfolio.maker_close import netting_account_tag

    label = "exit" if reduce_only else "entry"
    expected_client = str(_build_order_cloids(request_id, [label])[label])

    def before_submit(address: str, resolved_testnet: bool) -> None:
        if resolved_testnet is not testnet:
            raise ValueError("Network changed during adjustment.")
        held = exchange_positions(testnet).get(coin, 0.0)
        account = netting_account_tag(address, testnet)
        if not account or account != _stop_account(testnet) or not enabled():
            raise ValueError("Wallet or netting settings changed during adjustment.")
        with get_db_immediate() as conn:
            _check_adjustment_binding(conn, request_id)
            claim = conn.execute(
                """SELECT p.*,a.*,coalesce(c.units,0) AS carried FROM live_netting_carry_pending p
                   JOIN live_netting_adjustment_terms a USING(request_id)
                   LEFT JOIN live_netting_carry c USING(coin) WHERE p.coin=? AND p.request_id=?""",
                (coin, request_id),
            ).fetchone()
            current = open_rows(coin, connection=conn)
            if (not claim or claim["account"] != account or bool(claim["testnet"]) is not testnet
                    or claim["client_id"] != expected_client or claim["order_units"] != owed
                    or claim["purpose"] != purpose or bool(claim["reduce_only"]) is not reduce_only
                    or not _same(claim["held_before"], held) or claim["before_units"] != claim["carried"]
                    or claim["book"] != _stop_book(current)):
                raise ValueError("The adjustment, position or book changed. Reconcile the original order.")
            _require_adjustment_wallet(conn, coin, current, account, testnet)
            if rows is not None:
                _require_mismatch_snapshot(conn, coin, rows, request_id=request_id)
            elif _has_unconfirmed_order(current):
                raise ValueError("A trade order needs reconciliation.")
        if not reduce_only:
            _require_increase_allowed()

    return before_submit


def _maintenance_order(
    coin: str,
    side: str,
    units: float,
    *,
    testnet: bool,
    purpose: str,
    idempotency_key: str,
    close_lot: tuple[str, float] | None = None,
    crossing_book: str | None = None,
    repair_check: Callable[[str, bool], None] | None = None,
) -> dict:
    """Only the locked netting owner can supply this per-call adjustment proof."""
    from forven.exchange import hyperliquid as hl

    if purpose == "carry":
        repair_check = _adjustment_guard(
            coin, idempotency_key, testnet=testnet, reduce_only=False, purpose=purpose,
            owed=units if side == "sell" else -units,
        )
    if testnet and purpose == "close":
        _require_increase_allowed()
    wallet = account_tag(hl._configured_main_wallet())
    if not wallet or _testnet() is not testnet:
        return {"status": "err", "error": "Cannot verify the original wallet or network"}
    proof = NettingAdjustment(coin, side, units, testnet, purpose, idempotency_key, wallet)
    with maintenance_scope(proof):
        return hl.market_order(
            coin, side, units, testnet=testnet, idempotency_key=idempotency_key, maintenance=proof,
            **({"close_lot": close_lot, "crossing_book": crossing_book} if purpose == "close" else {}),
            **({"repair_check": repair_check} if repair_check is not None else {}),
        )


def market_order(
    asset: str, side: str, size: float,
    stop_loss_price: float | None = None,
    take_profit_price: float | None = None,
    idempotency_key: str | None = None,
    testnet: bool = True,
    vault_address: str | None = None,
    *, entry_bound: EntryBound | None = None,
    testnet_sizing_check: Callable[[], None] | None = None,
) -> dict:
    """Entry order. Same call as ``hyperliquid.market_order``.

    Through the engine the order carries no stop or target of its own: those
    would be sized for one strategy but act on the shared position. Forven runs
    them, and the coin's disaster stop is re-set straight after the fill.
    """
    from forven.exchange import hyperliquid as hl

    if not active_for(vault_address):
        kwargs: dict = {
            "stop_loss_price": stop_loss_price, "take_profit_price": take_profit_price,
            "idempotency_key": idempotency_key, "testnet": testnet,
        }
        if vault_address:
            kwargs["vault_address"] = vault_address
        if entry_bound is not None:
            kwargs["entry_bound"] = entry_bound
        if testnet_sizing_check is not None:
            kwargs["testnet_sizing_check"] = testnet_sizing_check
        return hl.market_order(asset, side, size, **kwargs)

    coin = coin_of(asset)
    blocked = coin_block_reason(coin)
    if blocked:
        return {"error": f"entry skipped: {blocked}"}
    is_buy = str(side).strip().upper() in ("B", "BUY", "LONG")
    signed = abs(float(size)) * (1 if is_buy else -1)
    with _lock(coin):
        held_before = exchange_positions(testnet).get(coin, 0.0)
        stop = _tracked_stops().get(coin)
        if stop and _stop_account_changed(stop, testnet, _stop_account(testnet)):
            return {"error": f"entry skipped: verify the original {coin} wallet and network"}
        if not testnet and entry_bound:
            existing = [r for r in open_rows(coin) if r["trade_id"] != entry_bound.trade_id]
            if not _same(held_before, expected_position(coin,existing)):
                return {"status":"err","error":f"{coin}: wallet position changed, reconcile before opening"}
        if stop and stop.get("oid") and _same(held_before, 0.0) and not _same(expected_position(coin), 0.0):
            return {"error": f"entry skipped: verify the {coin} protective stop fill in Live netting"}
        try:
            result = hl.market_order(
                coin, side, abs(float(size)), idempotency_key=idempotency_key, testnet=testnet,
                **({"entry_bound": entry_bound} if entry_bound is not None else {}),
                **({"testnet_sizing_check": testnet_sizing_check} if testnet_sizing_check is not None else {}),
            )
            if isinstance(result, dict) and not result.get("error") and result.get("fill_price_unknown"):
                # On a shared real account a net position change cannot identify
                # this order, its fills or its execution price.
                if testnet:
                    result = _resolve_unknown_fill(result, coin, held_before, signed, testnet, "entry_price")
        finally:
            _last_order_at[coin] = time.time()
    if isinstance(result, dict) and not result.get("error"):
        result["netting"] = True
    return result


def close_position(
    asset: str, size: float, side: str = "sell", testnet: bool = True,
    vault_address: str | None = None, *, slippage_bps: float | None = None,
    trade_id: str | None = None, maker_first: bool = False, lot_size: float | None = None,
) -> dict:
    """Exit order for ONE strategy's position. Same call as ``hyperliquid.close_position``.

    ``side`` is the order side, so "sell" takes out a long. When the exchange
    holds at least that much on the strategy's side, this is the usual
    reduce-only close. When it holds less, other strategies' opposite positions
    are netted against this one, and taking it out means the exchange position
    must move through zero: a plain order then, sent only while the books and
    the exchange agree. If they are known to disagree, only what really is there
    is reduced and the rest is closed in the books alone, so the engine never
    opens exposure the books cannot account for.
    """
    from forven.exchange import hyperliquid as hl

    # Carry the original local size even if a manual slice or a wallet
    # mismatch reduces the submitted quantity. The time-limited netting
    # lock alone cannot prove what happened to a signed request.
    claimed = str(trade_id or "").strip() or None
    close_kwargs: dict = {"testnet": testnet}
    if slippage_bps is not None:
        close_kwargs["slippage_bps"] = slippage_bps
    if claimed:
        close_kwargs["close_lot"] = (claimed, size if lot_size is None else lot_size)
    if maker_first:
        close_kwargs.update(maker_first=True, maker_trade_id=claimed)
    if not active_for(vault_address):
        if vault_address:
            close_kwargs["vault_address"] = vault_address
        return hl.close_position(asset, size, side, **close_kwargs)

    coin = coin_of(asset)
    size = abs(float(size or 0.0))
    if not math.isfinite(size) or size <= 0:
        return {"error": f"close size for {coin} is non-positive"}
    is_buy = str(side).strip().lower() in ("b", "buy")
    row_side = -1 if is_buy else 1  # buying closes a short
    if claimed:
        refused = _claim_close(claimed, account=_stop_account(testnet), testnet=testnet)
        if refused:
            return {"error": f"{coin}: {refused}; not sending another close", "netting_close_refused": True}
    try:
        result = _close_locked(coin, size, side, row_side, testnet, close_kwargs, claimed)
    except Exception:
        if claimed:
            _release_close(claimed)
        raise
    if claimed and (
        not isinstance(result, dict) or result.get("error")
        or (_float(result.get("filled_size")) or 0.0) + max(1e-9, size * 1e-6) < size
        or (result.get("maker_close_client_id") and result.get("filled_size") != size)
    ):
        # A durable order claim, if present, continues to block a retry.
        _release_close(claimed)
    return result


def _carry_close(
    coin: str, size: float, row_side: int, held: float, mid: float, testnet: bool,
    trade_id: str | None, close_book: str | None,
) -> tuple[dict, str]:
    """Close one slice whose own order would be under the exchange minimum.

    Its units join the coin's carry. When that takes the carry to the minimum
    or past it, the whole carry is sent as one order now; otherwise the slice
    is closed in the books at the mid and the exchange keeps the units.
    """
    if not trade_id or not close_book or _carry_pending(coin):
        return {"error": f"{coin}: carry settlement is unconfirmed"}, "carry_pending"
    before = carry(coin)
    owed = float(Decimal(str(before)) + row_side * Decimal(str(size)))
    base = {"requested_size": size, "netting_carry_before": before}
    if abs(owed) * mid + 1e-9 >= MIN_ORDER_USD:
        sign = 1 if owed > 0 else -1
        request_id = _claim_carry(
            coin, before, owed, testnet, held=held, closing_trade=trade_id, close_book=close_book,
        )
        if not request_id:
            return {"error": f"{coin}: carry settlement is pending"}, "carry_pending"
        try:
            raw = _maintenance_order(
                coin, "sell" if sign > 0 else "buy", abs(owed),
                idempotency_key=request_id, testnet=testnet, purpose="carry",
            )
        except Exception as exc:  # noqa: BLE001
            if not _is_min_order_refusal(exc):
                raise
            raw = {"error": str(exc), "status": "err"}
        from forven.execution_results import definitive_open_refusal

        result = _close_shape(raw, coin, held, -owed, testnet)
        if _is_min_order_refusal(result):
            _finish_carry(coin, request_id, before)  # explicit no fill
        elif result.get("error"):
            if definitive_open_refusal(raw):
                _finish_carry(coin, request_id, before)
            return result, "carry_sent"
        else:
            filled = _carry_quantity(result, owed)
            if filled is None:
                return {"error": f"{coin}: carry fill quantity unknown"}, "carry_pending"
            _finish_carry(coin, request_id, float(Decimal(str(owed)) - sign * Decimal(str(filled))))
            result.update(base)
            result["filled_size"] = size  # the row is closed in full; anything unfilled stays carried
            result["netting_carry_sent_units"] = filled
            return result, "carry_sent"
    # A book-only exit has no exchange receipt to establish ownership. Check
    # the same wallet again, then compare and write the carry in one transaction.
    from forven.exchange.risk import _exit_wallet

    network, owner, account = _exit_wallet(None)
    if network is not testnet or not owner or not account:
        raise ValueError("Shared wallet changed before carry settlement")
    held_now = exchange_positions(testnet, expected_wallet=(testnet, owner)).get(coin, 0.0)
    with get_db_immediate() as conn:
        if shared_close_inventory(
            conn, coin, trade_id, size, held_now, testnet, side=row_side, expected_account=account,
        ) != close_book:
            raise ValueError("Shared book changed before carry settlement")
        _write_carry(conn, coin, owed, f"close of {size:g} {coin} under the ${MIN_ORDER_USD:.0f} minimum",
                     account=account)
    log.warning(
        "live netting: %s close of %g (about $%.2f) is under the $%.0f minimum: booked at the mid %s, "
        "the exchange keeps it as carry (now %g)", coin, size, size * mid, MIN_ORDER_USD, mid, owed,
    )
    return {
        **base, "status": "ok", "mid": mid, "exit_price": mid, "close_price": mid, "filled_size": size,
        "netting_under_minimum_close": True, "netting_carry_after": owed, "netting_fill_price_estimated": True,
    }, "carried"


def _close_locked(coin: str, size: float, side: str, row_side: int, testnet: bool, close_kwargs: dict,
                  trade_id: str | None = None) -> dict:
    from forven.exchange import hyperliquid as hl

    mid_cache: list[float | None] = []

    def mid() -> float | None:
        if not mid_cache:
            mid_cache.append(_float(hl.get_all_mids(testnet).get(coin)))
        return mid_cache[0]

    def refused_ok(call, *args, **kwargs):
        # The exchange's minimum refusal comes back raised: hand it on as an error reply.
        try:
            return call(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            if _is_min_order_refusal(exc):
                return {"error": str(exc), "status": "err"}
            raise

    def under_minimum() -> bool:
        price = mid()
        return bool(price) and size * price + 1e-9 < MIN_ORDER_USD

    def inventory(held: float) -> str | None:
        from forven.db import get_db_best_effort

        if not trade_id:
            return None
        try:
            with get_db_best_effort() as conn:
                conn.execute("BEGIN")
                return shared_close_inventory(conn, coin, trade_id, size, held, testnet, side=row_side)
        except (ValueError, sqlite3.Error) as exc:
            log.info("Cannot verify the shared %s book for %s: %s", coin, trade_id, exc)
            return None

    with _lock(coin):
        record_settle = True
        try:
            held = exchange_positions(testnet).get(coin, 0.0)
            stop = _tracked_stops().get(coin)
            if not testnet and held * row_side < size and not _same(held * row_side, size):
                # A through-zero order can increase net exposure. Demand an
                # actual, confirmed master-wallet leg and its claimed close.
                leg = next((r for r in open_rows(coin) if r["trade_id"] == trade_id), None)
                if (not leg or leg["side"] != row_side or not math.isfinite(size) or size > leg["size"]
                        or not leg["confirmed"] or leg["signal_data"].get("pending_close_reconcile")
                        or trade_id in _filled_closes or _carry_pending(coin)):
                    record_settle = False
                    return {"error": f"{coin}: verify the original leg before a netting close",
                            "netting_close_refused": True}
            if stop and _stop_account_changed(stop, testnet, _stop_account(testnet)):
                record_settle = False
                return {"error": f"{coin}: verify the original wallet and network; close held for retry"}
            same_side = held * row_side
            if same_side >= size or _same(same_side, size):
                whole = _same(same_side, size)
                close_book = inventory(held) if not whole else None
                if not whole and under_minimum():
                    # Part of the position, under the minimum: a reduce-only order is refused too.
                    result, mode = _carry_close(coin, size, row_side, held, mid(), testnet, trade_id, close_book)
                else:
                    result = refused_ok(hl.close_position, coin, size, side, **close_kwargs)
                    mode = "reduce"
                    if _is_min_order_refusal(result) and close_book and mid():
                        result, mode = _carry_close(coin, size, row_side, held, mid(), testnet, trade_id, close_book)
            else:
                books = expected_position(coin)
                if _same(held, books):
                    from forven.exchange.risk import is_trading_allowed

                    crossing_book = inventory(held) if is_trading_allowed()[0] else None
                    if same_side > 0 and not crossing_book:
                        # A shared exit past zero would open the opposite side
                        # of the wallet. During a halt reduce only to flat.
                        direct = {k: v for k, v in close_kwargs.items() if k not in ("maker_first", "maker_trade_id")}
                        result = hl.close_position(coin, same_side, side, **direct)
                        mode = "reduce_available"
                    elif not crossing_book:
                        record_settle = False
                        return {"error": f"{coin}: verify the shared position before a netting close",
                                "netting_close_refused": True}
                    elif under_minimum():
                        # Taking it out adds to the other side's position: a plain order under $10.
                        result, mode = _carry_close(coin, size, row_side, held, mid(), testnet, trade_id, crossing_book)
                    else:
                        raw = refused_ok(
                            _maintenance_order, coin, side, size,
                            idempotency_key=f"netting-close:{coin}:{time.time_ns()}", testnet=testnet, purpose="close",
                            close_lot=close_kwargs.get("close_lot"), crossing_book=crossing_book,
                        )
                        result = _close_shape(raw, coin, held, -row_side * size, testnet)
                        mode = "through_zero"
                        if _is_min_order_refusal(result) and mid():
                            result, mode = _carry_close(coin, size, row_side, held, mid(), testnet, trade_id, crossing_book)
                elif coin in mismatches(confirmed_only=True):
                    reducible = max(min(same_side, size), 0.0)
                    if reducible > max(1e-9, size * 1e-6):
                        # A mismatched partial wallet can only reduce what is
                        # actually there. It cannot claim this trade's full lot.
                        direct = {k: v for k, v in close_kwargs.items() if k not in ("maker_first", "maker_trade_id")}
                        result = hl.close_position(coin, reducible, side, **direct)
                        mode = "reduce_available"
                    else:
                        if stop and stop.get("oid"):
                            record_settle = False
                            return {"error": f"{coin}: awaiting the protective stop fill; close held for retry"}
                        if not mid():
                            return {"error": f"Could not get mid price for {coin}"}
                        result = {
                            "status": "ok", "mid": mid(), "exit_price": mid(), "close_price": mid(),
                            "requested_size": size, "filled_size": size, "netting_unbacked_close": True,
                        }
                        mode = "books_only"
                        log.warning(
                            "live netting: %s close of %s booked without an order: the exchange holds %s, "
                            "nothing on that side to close", coin, size, held,
                        )
                else:
                    record_settle = False
                    return {
                        "error": (
                            f"{coin}: exchange position {held:g} does not match the books {books:g} yet; "
                            "close held for retry"
                        )
                    }
            if isinstance(result, dict) and not result.get("error"):
                filled = _float(result.get("filled_size")) or 0.0
                if result.get("exit_price") is None and filled > 0:
                    result["exit_price"] = result.get("mid")
                    result["netting_fill_price_estimated"] = True
                result["netting"] = True
                result["netting_close_mode"] = mode
                # Only a FULL fill: after a partial one the caller shrinks the row
                # itself, so the books already show what is left. A carried close
                # counts: the carry now holds its units until the row is closed.
                complete = filled == size if result.get("maker_close_client_id") else filled + max(1e-9, size * 1e-6) >= size
                if trade_id and mode != "books_only" and complete:
                    _filled_closes[trade_id] = (coin, row_side * size, time.time())
            return result
        finally:
            if record_settle:
                _last_order_at[coin] = time.time()


def _close_shape(raw: object, coin: str, held_before: float, signed_units: float, testnet: bool) -> dict:
    """Give a plain order's reply the shape of a ``close_position`` reply."""
    if not isinstance(raw, dict):
        return {"error": f"close order on {coin} returned no data"}
    if raw.get("error"):
        return raw
    if raw.get("fill_price_unknown"):
        if not testnet:
            return {"error": f"{coin}: netting fill unconfirmed", "fill_price_unknown": True}
        raw = _resolve_unknown_fill(raw, coin, held_before, signed_units, testnet, "entry_price")
        if raw.get("error"):
            return raw
    oid = raw.get("entry_order_id") or raw.get("order_id")
    out = {
        "status": raw.get("status", "ok"),
        "mid": raw.get("mid"),
        "exit_price": raw.get("entry_price"),
        "close_price": raw.get("entry_price"),
        "requested_size": raw.get("requested_size"),
        "filled_size": raw.get("filled_size"),
        "portfolio_execution": raw.get("portfolio_execution"),
    }
    if oid is not None:
        out["order_id"] = oid
        out["exit_order_id"] = oid
    if raw.get("netting_fill_price_estimated"):
        out["netting_fill_price_estimated"] = True
    if raw.get("maker_close_client_id"):
        for key in ("maker_close_client_id", "close_account", "maker_close_legs", "exit_fee_usd", "client_order_ids"):
            if key in raw:
                out[key] = raw[key]
    return out


# --- the disaster stop -----------------------------------------------------------


def _tracked_stops() -> dict[str, dict]:
    _ensure_schema()
    with get_db() as conn:
        return {str(r["coin"]): dict(r) for r in conn.execute("SELECT * FROM live_netting_stops").fetchall()}


def disaster_stop_oids(coin: str | None = None) -> set[str]:
    """Order ids of the engine's resting disaster stops (never to be swept as strays)."""
    try:
        tracked = _tracked_stops()
    except Exception:  # noqa: BLE001
        return set()
    wanted = coin_of(coin) if coin else None
    return {
        str(item["oid"]) for key, item in tracked.items()
        if item.get("oid") and (wanted is None or key == wanted)
    }


def _stop_receipt_key(coin: str) -> str:
    return f"forven:live_netting:stop:{coin}"


def _stop_account(testnet: bool) -> str | None:
    # The netting book holds the master account only. Attaching an unrelated
    # named wallet must not change the identity of a protective master stop.
    from forven.exchange.hyperliquid import _configured_main_wallet
    from forven.portfolio.maker_close import netting_account_tag

    try:
        master = _configured_main_wallet().strip().lower()
        if not master or testnet is not _testnet():
            return None
        return netting_account_tag(master, testnet)
    except Exception:
        return None


def manual_netted_evidence(result: dict, account: str | None, testnet: bool) -> dict:
    """Keep the filled IOC evidence on manual closes, including nested receipts."""
    from forven.execution_results import netted_close_metadata

    if not result.get("netting") or not account or _stop_account(testnet) != account:
        return {}
    evidence = netted_close_metadata(result, account)
    legs = result.get("maker_close_legs")
    if legs:
        if (not isinstance(legs, list) or len(legs) != 1 or not isinstance(legs[0], dict)
                or legs[0].get("phase") != "ioc" or not legs[0].get("oid")):
            evidence["netting_ambiguous_order"] = True
        else:
            oid = str(legs[0]["oid"])
            if evidence.setdefault("exit_exchange_order_id", oid) != oid:
                evidence["netting_ambiguous_order"] = True
    return evidence


def _stop_account_changed(stop: dict | None, testnet: bool, account: str | None) -> bool:
    if not stop or not stop.get("oid"):
        return False
    receipt = kv_get(_stop_receipt_key(stop["coin"]), None)
    if receipt is None:
        # Old stops stay in service. Lack of a receipt never authorizes
        # automatic settlement against the currently selected account.
        return False
    return not (
        isinstance(receipt, dict) and receipt.get("testnet") is testnet
        and account and receipt.get("account") == account
    )


def _stop_book(rows: list[dict]) -> str:
    from forven.portfolio.protection import stop_book

    return stop_book(rows)


def _save_stop(
    coin: str, *, oid: str | None, direction: str, size: float, price: float, error: str | None,
    testnet: bool, account: str | None, rows: list[dict],
    expected: tuple[dict | None, float] | None = None,
) -> bool:
    """Bind an accepted order to its original wallet and book before reporting it."""
    placed = _iso()
    with kv_write_scope() as conn:
        if expected is not None:
            previous, net = expected
            current = conn.execute("SELECT * FROM live_netting_stops WHERE coin=?", (coin,)).fetchone()
            carry_row = conn.execute("SELECT units FROM live_netting_carry WHERE coin=?", (coin,)).fetchone()
            if ((dict(current) if current else None) != previous or open_rows(coin, connection=conn) != rows
                    or net != book_net(coin, rows) + (carry_row["units"] if carry_row else 0.0)
                    or (account and account != _stop_account(testnet))
                    or (not account and previous and previous.get("oid"))):
                return False
            if account:
                _require_adjustment_wallet(conn, coin, rows, account, testnet)
        conn.execute(
            "INSERT INTO live_netting_stops (coin, oid, direction, size, price, placed_at, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(coin) DO UPDATE SET oid = excluded.oid, direction = excluded.direction, "
            "size = excluded.size, price = excluded.price, placed_at = excluded.placed_at, error = excluded.error",
            (coin, oid, direction, size, price, placed, error),
        )
        if oid:
            kv_set(_stop_receipt_key(coin), {
                "coin": coin, "oid": oid, "placed_at": placed, "direction": direction, "size": size,
                "price": price, "testnet": testnet, "account": account, "book": _stop_book(rows),
            })
        else:
            kv_delete(_stop_receipt_key(coin))
    return True


def _cancel_stop(coin: str, oid: object, wallet: tuple[bool, str]) -> bool:
    from forven.exchange.hyperliquid import cancel_order

    try:
        result = cancel_order(coin, int(str(oid)), testnet=wallet[0], protective_cleanup=True, expected_wallet=wallet)
        return isinstance(result, dict) and result.get("status") == "ok" and not result.get("error")
    except Exception as exc:  # noqa: BLE001
        log.info("live netting: old disaster stop %s on %s not cancelled (%s)", oid, coin, exc)
        return False


def _resting_stop_oid(result: object, coin: str, direction: str, size: float, owner: str) -> str | None:
    """An already filled trigger or a conflicting response cannot replace a resting stop."""
    from forven.portfolio import maker_close

    if not isinstance(result, dict) or result.get("error") or result.get("status") not in (None, "ok"):
        return None
    oid = str(result.get("stop_order_id") or "")
    if not oid.isdecimal() or not int(oid):
        return None
    echoes = [result]
    if "response" in result:
        status = maker_close.single_status(result)
        resting = (status or {}).get("resting")
        if not isinstance(resting, dict) or str(resting.get("oid")) != oid:
            return None
        echoes.extend([result["response"], result["response"]["data"], resting])
    for fields in echoes:
        if (fields.get("coin", coin) != coin or fields.get("reduceOnly", True) is not True
                or ("side" in fields and fields["side"] != ("B" if direction == "short" else "A"))
                or ("origSz" in fields and _float(fields["origSz"]) != size)
                or any(key in fields and account_tag(fields[key]) != owner for key in ("user", "account", "address"))):
            return None
    return oid


def refresh_disaster_stop(
    coin: str, *, testnet: bool | None = None, open_order_ids: dict | None = None,
    snapshot: tuple[float, dict | None] | None = None,
    takeover: tuple[str, list[dict], dict[str, str]] | None = None,
) -> str:
    """Make the coin's resting disaster stop match the books. Returns what was done.

    Place-before-cancel: the old stop stays until the new one is accepted, so
    the position is never left without one by a rejected replacement.
    """
    from forven.exchange.hyperliquid import get_open_orders, place_protective_stop
    from forven.exchange.risk import _exit_wallet

    coin = coin_of(coin)
    testnet = _testnet() if testnet is None else testnet
    _ensure_schema()
    with _lock(coin):
        from forven import shared_pool

        if takeover is not None:
            expected_account, original, placed = takeover
            with get_db() as conn:
                _check_takeover(conn, original, expected_account, testnet, protected=False)
            rows = [row for row in original if row["coin"] == coin]
        else:
            rows = open_rows(coin)
        # Registration precedes submission. Re-read inside the coin lock: a
        # scheduler sweep may have started before an entry was registered.
        # Never cancel, flip or resize protection using a requested quantity.
        net = book_net(coin, rows) + carry(coin)
        current = _tracked_stops().get(coin)
        network, owner, account = _exit_wallet(None)
        if (network is not testnet or not owner or not account or account != _stop_account(testnet)
                or (takeover and account != expected_account) or _stop_account_changed(current, testnet, account)):
            return "wallet changed"
        wallet = (testnet, owner)
        try:
            with get_db() as conn:
                _require_adjustment_wallet(conn, coin, rows, account, testnet)
        except ValueError:
            return "wallet changed"
        if _has_unconfirmed_order(rows) or (
            not testnet and shared_pool.pool_active() and any(not r["confirmed"] for r in rows)
        ):
            # A matching venue read can still protect an otherwise uncovered
            # position during reconciliation. Never take existing protection
            # away or infer a flat wallet from a disputed local leg.
            if snapshot is None or not net or (current and current.get("oid")):
                return "pending"
        if snapshot is not None:
            held, previous = snapshot
            if previous != current or not _same(held, net):
                return "changed"
        carry_mark = None

        if shared_pool.pool_active() and not _same(carry(coin), 0.0) and not any(r["side"] == (1 if net > 0 else -1) for r in rows):
            try:
                from forven.exchange.hyperliquid import get_all_mids

                carry_mark = _float(get_all_mids(testnet).get(coin))
            except Exception:
                carry_mark = None
        want = disaster_level(rows, net, settings()["live_netting_disaster_gap_pct"], carry_mark=carry_mark)
        current_oid = str(current["oid"]) if current and current.get("oid") else None
        if current_oid:
            receipt = kv_get(_stop_receipt_key(coin))
            if not isinstance(receipt, dict) or any(
                receipt.get(k) != current[k] for k in ("oid", "coin", "placed_at", "direction", "size", "price")
            ):
                return "pending"
            if takeover:
                # A previous partial activation may have left a confirmed stop.
                # Never trust its old placement alone to retire individual orders.
                orders = get_open_orders(testnet=testnet, expected_wallet=wallet)
                open_order_ids = _orders_by_coin(orders).get(coin, {})

        if want is None and net != 0:
            # A carried residual can outlive the last strategy. A missing trigger
            # is not proof of a flat wallet. Keep the last stop and escalate.
            _notify(
                "live_netting_disaster_stop_failed", coin,
                f"Verify residual protection ({coin})",
                f"{net:g} {coin} remains without a verified stop reference. "
                "Reconcile the position, orders and fills before taking new risk.",
            )
            return "failed"

        if want is None:
            if takeover is not None:
                return "pending"
            if current:
                if current_oid and not _cancel_stop(coin, current_oid, wallet):
                    return "pending"
                with kv_write_scope() as conn:
                    if account != _stop_account(testnet):
                        return "wallet changed"
                    deleted = conn.execute(
                        "DELETE FROM live_netting_stops WHERE coin = ? AND oid IS ? AND placed_at IS ?",
                        (coin, current_oid, current["placed_at"]),
                    ).rowcount
                    if deleted:
                        kv_delete(_stop_receipt_key(coin))
                return "removed"
            return "none"

        direction, price = want
        size = abs(net)
        still_resting = open_order_ids is None or (current_oid is not None and current_oid in open_order_ids)
        if (
            current and current_oid and still_resting and current["direction"] == direction
            and _same(float(current["size"]), size)
            and abs(float(current["price"]) - price) <= abs(price) * 1e-5
        ):
            return "kept"

        try:
            result = place_protective_stop(coin, direction, size, price, testnet=testnet, expected_wallet=wallet)
        except Exception as exc:  # noqa: BLE001
            result = {"error": str(exc)}
        new_oid = _resting_stop_oid(result, coin, direction, size, owner)
        if not new_oid or new_oid == current_oid or any(new_oid in _own_order_ids(row) for row in rows):
            error = str((result or {}).get("error") if isinstance(result, dict) else result)[:300]
            log.error("live netting: disaster stop for %s could not be set (%s)", coin, error)
            if takeover is not None or account != _stop_account(testnet):
                return "failed"
            if current:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE live_netting_stops SET error=? WHERE coin=? AND oid IS ? AND placed_at IS ?",
                        (error, coin, current_oid, current["placed_at"]),
                    )
            else:
                _save_stop(coin, oid=None, direction=direction, size=size, price=price, error=error,
                           testnet=testnet, account=account, rows=rows, expected=(current, net))
            _notify(
                "live_netting_disaster_stop_failed", coin,
                f"Disaster stop not set ({coin})",
                f"The exchange refused the {coin} disaster stop at {price:.6g}: {error}. Forven still "
                "runs each strategy's own stop; it will try again within a minute.",
                severity="warning",
            )
            return "failed"
        # Never attribute an in-flight placement to a newly selected wallet.
        if account != _stop_account(testnet):
            if current_oid:
                return "wallet changed"
            account = None
        if not _save_stop(coin, oid=str(new_oid), direction=direction, size=size, price=price, error=None,
                          testnet=testnet, account=account, rows=rows, expected=(current, net)):
            return "changed"
        if current_oid and current_oid != str(new_oid) and account:
            _cancel_stop(coin, current_oid, wallet)
        if takeover and account and not current_oid:
            placed[coin] = new_oid
        return "placed"


_POST_FILL_SWEEP_RETRY_DELAYS = (1.0, 1.5)


def _post_fill_stop_visible(coin: str) -> bool:
    """True when either no resting stop is expected or the latest sweep sees it."""
    try:
        tracked = _tracked_stops().get(coin)
        expected_oid = str(tracked.get("oid") or "").strip() if isinstance(tracked, dict) else ""
        if not expected_oid:
            return True
        last = kv_get(SWEEP_KV_KEY, {})
        if not isinstance(last, dict) or last.get("read_failed"):
            return False
        resting = last.get("resting_stops")
        return isinstance(resting, dict) and str(resting.get(coin) or "").strip() == expected_oid
    except Exception:
        return True


def after_fill(asset: str, *, testnet: bool | None = None) -> None:
    """Call after a live open or close is in the books. Never raises."""
    try:
        if enabled():
            coin = coin_of(asset)
            refresh_disaster_stop(coin, testnet=testnet)
            try:
                from forven.mark_watcher import invalidate_armed_cache

                invalidate_armed_cache()
            except Exception:
                pass
            from forven import shared_pool

            if shared_pool.pool_active():
                # Immediately read back independent venue positions and resting
                # stops so subsequent signals in the same scan see verified
                # protection instead of a stale pre-fill sweep snapshot.
                # If Hyperliquid's REST open-orders view hasn't propagated the
                # newly placed stop OID yet, retry briefly so later coins in the
                # same scan don't cascade into protection_unknown refusals.
                sweep(testnet=testnet)
                for delay in _POST_FILL_SWEEP_RETRY_DELAYS:
                    if _post_fill_stop_visible(coin):
                        break
                    time.sleep(delay)
                    sweep(testnet=testnet)
    except Exception as exc:  # noqa: BLE001 - the periodic sweep retries
        log.warning("live netting: disaster stop refresh after fill failed for %s: %s", asset, exc)


# --- the periodic sweep ----------------------------------------------------------


def _stop_matches(
    receipt: object, tracked: dict, rows: list[dict], testnet: bool, account: str | None,
) -> bool:
    """No current wallet or reused order ID can stand in for the original receipt."""
    return bool(
        isinstance(receipt, dict)
        and account and receipt.get("account") == account and receipt.get("testnet") is testnet
        and receipt.get("book") == _stop_book(rows)
        and all(receipt.get(k) == tracked[k] for k in ("coin", "oid", "placed_at", "direction", "size", "price"))
    )


def _stop_fill(tracked: dict, testnet: bool) -> tuple[float, str | None] | None:
    """Only a full, unambiguous exit has a realizable weighted fill price."""
    try:
        from forven.exchange.hyperliquid import get_user_fills

        fills = get_user_fills(testnet=testnet)
        if not isinstance(fills, list) or tracked["direction"] not in ("long", "short"):
            return None
        side = "A" if tracked["direction"] == "long" else "B"
        seen: set[tuple] = set()
        notional = units = 0.0
        times: list[int] = []
        for fill in fills:
            if not isinstance(fill, dict):
                return None
            if str(fill.get("oid")) != str(tracked["oid"]):
                continue
            if (
                str(fill.get("coin") or "").strip().upper() != tracked["coin"]
                or ("side" in fill and fill["side"] != side)
                or ("dir" in fill and str(fill["dir"]).strip().lower() != "close " + tracked["direction"])
                or isinstance(fill.get("px"), bool) or isinstance(fill.get("sz"), bool)
            ):
                return None
            px, sz = _float(fill.get("px")), _float(fill.get("sz"))
            if px is None or px <= 0 or sz is None or sz <= 0:
                return None
            tid = fill.get("tid")
            key = ("tid", str(tid)) if tid is not None else (fill.get("hash"), fill.get("time"), px, sz)
            if key in seen:
                return None
            seen.add(key)
            if type(fill.get("time")) is int:
                times.append(fill["time"])
            notional += px * sz
            units += sz
        if not units or not math.isclose(units, tracked["size"], rel_tol=1e-9, abs_tol=1e-12):
            return None
        price = notional / units
        if not math.isfinite(price) or price <= 0:
            return None
        # The final fill completes the exit. A missing timestamp must not
        # invalidate an otherwise proven close or invent an exchange time.
        placed = _parse_ts(tracked.get("placed_at"))
        filled_at = None
        if times and len(times) == len(seen) and 0 < min(times) <= max(times) <= _now().timestamp() * 1000:
            last = datetime.fromtimestamp(max(times) / 1000, tz=timezone.utc)
            if placed and last >= placed:
                filled_at = last.isoformat()
        return price, filled_at
    except Exception:  # Incomplete or unavailable history must keep the mismatch open.
        return None


def _close_rows_in_books(
    rows: list[dict],
    price: float | None,
    reason: str,
    source: str,
    extra: dict,
    *,
    coin: str,
    account: str | None,
    testnet: bool,
    close_incomplete: bool | None = None,
) -> list[str]:
    from forven.exchange.risk import release
    from forven.trade_state import close_trade_record, trade_close_batch

    def release_closed(trade_id: str) -> None:
        try:
            release(trade_id)
        except Exception:  # noqa: BLE001
            pass

    closed: list[str] = []
    # Every lot, the discrepancy and the carry belong to one wallet snapshot.
    # Recheck them together after all venue reads. Release only after commit.
    with trade_close_batch() as batch:
        if testnet is not _testnet():
            raise ValueError("The network changed before local settlement.")
        _require_mismatch_snapshot(batch.connection, coin, rows)
        _require_adjustment_wallet(batch.connection, coin, rows, account, testnet)
        for row in rows:
            result = close_trade_record(
                row["trade_id"], signal_exit_price=price, exit_price=price, close_reason=reason,
                close_incomplete=close_incomplete,
                close_price_source=source if price is not None else "missing_price",
                extra_signal_data=extra, batch=batch,
            )
            if result and result.get("updated"):
                closed.append(row["trade_id"])
            else:
                raise ValueError("The trades changed. Refresh Live netting before closing these books.")
        _write_carry(batch.connection, coin, 0.0, None, account=account)
        batch.connection.execute("DELETE FROM live_netting_mismatch WHERE coin=?", (coin,))
    for trade_id in closed:
        release_closed(trade_id)
    return closed


def _has_unconfirmed_order(rows: list[dict]) -> bool:
    from forven.portfolio import maker_close

    return any(
        row["signal_data"].get("pending_close_reconcile")
        or maker_close.KEY in row["signal_data"]
        or maker_close.emergency_pending(row["signal_data"])
        or row["signal_data"].get("pending_open_reconcile")
        or row["signal_data"].get("fill_persistence_failed")
        or row["signal_data"].get("entry_finalization_state") in ("order_pending", "reconcile_required", "pending_reconciliation")
        for row in rows
    )


def _require_mismatch_snapshot(
    conn: sqlite3.Connection, coin: str, rows: list[dict], *, request_id: str | None = None,
) -> None:
    """A manual adjustment cannot consume or trade against an unconfirmed exit."""
    from forven.portfolio import maker_close

    pending_leg = conn.execute(
        """SELECT purpose FROM live_netting_carry_pending LEFT JOIN live_netting_adjustment_terms USING(request_id)
           WHERE coin=? AND request_id IS NOT ?""", (coin, request_id),
    ).fetchone()
    if pending_leg:
        kind = "Operator repair" if pending_leg["purpose"] == "operator_repair" else "Carry settlement"
        raise ValueError(f"{kind} is unconfirmed. Reconcile the original order first.")
    if open_rows(coin, connection=conn) != rows:
        raise ValueError("The trades changed. Refresh Live netting and reconcile the original order first.")
    pending = "A trade order is unconfirmed. Reconcile the original order first."
    if _has_unconfirmed_order(rows):
        raise ValueError(pending)
    cutoff = time.time() - CLOSE_CLAIM_SECONDS
    for row in rows:
        current = conn.execute(
            "SELECT t.signal_data,c.at FROM trades t LEFT JOIN live_netting_closing c ON c.trade_id=t.id "
            "WHERE t.id=? AND t.status='OPEN'", (row["trade_id"],),
        ).fetchone()
        if not current or (current["at"] is not None and current["at"] > cutoff):
            raise ValueError(pending)
        # open_rows tolerates unreadable metadata for display. A manual
        # repair needs positive evidence that there is no other close owner.
        try:
            data = json.loads(current["signal_data"] or "{}")
        except (TypeError, ValueError) as exc:
            raise ValueError(pending) from exc
        if not isinstance(data, dict) or maker_close.KEY in data or maker_close.emergency_pending(data):
            raise ValueError(pending)


def _verify_flat_after_fill(coin: str, oid: str, testnet: bool) -> bool:
    """Fill history may arrive after the position or protective order changed."""
    from forven.exchange.hyperliquid import get_open_orders

    try:
        orders = _orders_by_coin(get_open_orders(testnet=testnet))
        return oid not in orders.get(coin, {}) and exchange_positions(testnet).get(coin, 0.0) == 0.0
    except Exception:
        return False


def _settle_missing_stop(
    coin: str, rows: list[dict], tracked: dict, testnet: bool, account: str,
    price: float, *, operator: bool = False, filled_at: str | None = None,
) -> list[str]:
    """Consume one confirmed exit once. The operator path records a separate manual mark."""
    from forven.exchange.risk import release
    from forven.trade_state import close_trade_record, trade_close_batch

    changed = "The wallet, stop or trades changed. Refresh Live netting and verify the original account."
    # Keep venue reads outside both the SQLite write transaction and the
    # automatic close lock. An exit on a still-open position takes priority.
    if account != _stop_account(testnet) or not _verify_flat_after_fill(coin, tracked["oid"], testnet):
        raise ValueError(changed)
    with _lock(coin):
        if account != _stop_account(testnet):
            raise ValueError(changed)
        with trade_close_batch() as batch:
            conn = batch.connection
            if operator:
                _require_mismatch_snapshot(conn, coin, rows)
            current = conn.execute("SELECT * FROM live_netting_stops WHERE coin=?", (coin,)).fetchone()
            if not current or dict(current) != tracked or (
                not operator and (open_rows(coin, connection=conn) != rows or _has_unconfirmed_order(rows))
            ):
                raise ValueError(changed)
            receipt = kv_get(_stop_receipt_key(coin), None)
            if not (operator and receipt is None) and not _stop_matches(receipt, tracked, rows, testnet, account):
                raise ValueError(changed)
            if not operator:
                position = tracked["size"] * (1 if tracked["direction"] == "long" else -1)
                if (not math.isclose(position, book_net(coin, rows) + carry(coin), rel_tol=1e-9, abs_tol=1e-12)
                        or not _same(position, expected_position(coin, rows))):
                    raise ValueError(changed)
            closed: list[str] = []
            for row in rows:
                if not operator and conn.execute(
                    "SELECT 1 FROM live_netting_closing WHERE trade_id=? AND at>?",
                    (row["trade_id"], time.time() - CLOSE_CLAIM_SECONDS),
                ).fetchone():
                    raise ValueError(changed)
                if operator:
                    extra_signal_data: dict[str, object] = {"netting_operator_close": True}
                else:
                    extra_signal_data = {
                        "netting": True,
                        "netting_disaster_stop": True,
                        "netting_disaster_stop_oid": tracked["oid"],
                        "netting_close_mode": "disaster_stop",
                        "netting_exchange_filled_at": filled_at,
                        "netting_reconciled_at": _now().isoformat(),
                    }
                    if account:
                        extra_signal_data["netting_account"] = account
                        extra_signal_data["netting_close_account"] = account
                    if tracked.get("oid") is not None:
                        extra_signal_data["exit_exchange_order_id"] = str(tracked["oid"])
                result = close_trade_record(
                    row["trade_id"], signal_exit_price=price if operator else tracked["price"], exit_price=price,
                    fill_exit_price=None if operator else price,
                    close_reason="netting_books_closed" if operator else "disaster_stop",
                    close_price_source="netting_operator" if operator else "netting_disaster_stop",
                    extra_signal_data=extra_signal_data,
                    batch=batch,
                )
                if not result or not result.get("updated") or result.get("exit_price") != price:
                    raise ValueError(changed)
                closed.append(row["trade_id"])
            conn.execute("DELETE FROM live_netting_stops WHERE coin=?", (coin,))
            _write_carry(conn, coin, 0.0, None, account=account)
            conn.execute("DELETE FROM live_netting_mismatch WHERE coin=?", (coin,))
            kv_delete(_stop_receipt_key(coin))

    for trade_id in closed:
        try:
            release(trade_id)
        except Exception:
            log.warning("live netting: risk release pending after settlement of %s", trade_id)
    return closed


def _handle_disaster_fired(coin: str, rows: list[dict], tracked: dict, testnet: bool) -> bool:
    """A vanished trigger is not a fill. Leave all exposure held until proven."""
    account = _stop_account(testnet)
    receipt = kv_get(_stop_receipt_key(coin), None)
    if not account or not _stop_matches(receipt, tracked, rows, testnet, account):
        return False
    fill = _stop_fill(tracked, testnet)
    if fill is None:
        return False
    price, filled_at = fill
    try:
        closed = _settle_missing_stop(coin, rows, tracked, testnet, account, price, filled_at=filled_at)
    except (ValueError, sqlite3.Error) as exc:
        log.warning("live netting: holding %s for review after a settlement conflict (%s)", coin, type(exc).__name__)
        return False
    _notify(
        "live_netting_disaster_stop_fired", f"{coin}:{tracked.get('oid')}",
        f"Disaster stop fired ({coin})",
        f"The exchange closed the whole {coin} position at about {price:.6g}. Forven was not able to "
        f"close the strategies' own stops first. {len(closed)} live trade(s) were closed in the books "
        "at that price." + (f" Exchange filled at {filled_at}." if filled_at else " Exchange fill time unavailable."),
    )
    return True


def _clear_stale_pending_closes(rows: list[dict]) -> None:
    """A close marked 'pending' that did not happen: free it so the close is retried."""
    from forven.portfolio import maker_close

    cutoff = _now() - timedelta(seconds=PENDING_CLOSE_GRACE_SECONDS)
    for row in rows:
        sd = row["signal_data"]
        if not sd.get("pending_close_reconcile") or maker_close.KEY in sd or maker_close.emergency_pending(sd):
            # Neither a resting order nor an account-wide emergency exit is
            # resolved by an equal net position or an expired lease.
            continue
        try:
            marked = datetime.fromisoformat(str(sd.get("pending_close_reconcile_at")).replace("Z", "+00:00"))
            if marked.tzinfo is None:
                marked = marked.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue  # Unknown age cannot prove the previous attempt expired.
        if marked > cutoff:
            continue
        try:
            with get_db_immediate() as conn:
                current = conn.execute(
                    "SELECT signal_data FROM trades WHERE id=? AND status='OPEN'", (row["trade_id"],),
                ).fetchone()
                if not current or json.loads(current["signal_data"] or "{}") != sd:
                    continue  # A later request owns this row now.
                updated = {**sd, "pending_close_reconcile": False, "netting_pending_close_cleared_at": _iso()}
                conn.execute(
                    "UPDATE trades SET signal_data=? WHERE id=?", (json.dumps(updated), row["trade_id"]),
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("live netting: could not clear pending close on %s: %s", row["trade_id"], exc)


def _observed_stops(
    tracked: dict, orders: dict[str, dict[str, dict]], *, testnet: bool,
) -> tuple[dict[str, str], dict[str, dict]]:
    """Bind stop IDs and exact mainnet trigger prices to one order read."""
    from forven.exchange import hyperliquid as hl
    from forven.portfolio.protection import reduces_only, verified_stop_tick
    from forven.portfolio.sizing import fmt, positive

    observed = {}
    ticks = {}
    precision = None
    for coin, stop in tracked.items():
        oid = str(stop.get("oid") or "")
        order = orders.get(coin, {}).get(oid)
        if not oid or not order or stop.get("error"):
            continue
        try:
            if "sz" in order:
                order_sz = positive(order["sz"])
                expected_sz = positive(stop.get("size"))
                # Allow IEEE-754 conversion noise (e.g. 0.0142 + 0.0233 = 0.037500000000000006),
                # matching forven.portfolio.protection.shared_stops; never an entire lot.
                tolerance = Decimal("1e-12") * max(Decimal(1), expected_sz)
                if abs(order_sz - expected_sz) > tolerance:
                    continue
            if "side" in order and order["side"] != ("A" if stop["direction"] == "long" else "B"):
                continue
            if (
                order.get("tpsl") not in (None, "sl")
                or "take profit" in str(order.get("orderType", "")).lower()
            ):
                continue
            if any(key in order and order[key] is not True for key in ("reduceOnly", "isTrigger")):
                continue
            if testnet:
                # Testnet's compact open-order response can omit trigger terms.
                if "triggerPx" in order and positive(order["triggerPx"]) != positive(stop["price"]):
                    continue
            else:
                if (
                    order.get("coin") != coin or str(order.get("oid")) != oid
                    or order.get("orderType") != "Stop Market"
                    or order.get("isTrigger") is not True
                    or order.get("reduceOnly") is not True
                    or not reduces_only(order)
                    or not {"sz", "side", "triggerPx"} <= order.keys()
                    or stop.get("direction") not in ("long", "short")
                ):
                    continue
                if precision is None:
                    # Do not use placement's precision fallback to prove an
                    # existing stop. One missing meta read holds admission.
                    try:
                        precision = hl._get_sz_decimals(hl.constants.MAINNET_API_URL) or {}
                    except Exception:
                        log.warning("Could not verify mainnet stop price precision")
                        precision = {}
                szd = precision.get(coin) if isinstance(precision, dict) else None
                trigger = verified_stop_tick(stop["price"], order["triggerPx"], szd)
                ticks[coin] = {"oid": oid, "price": fmt(trigger), "size_decimals": szd}
            observed[coin] = oid
        except (TypeError, ValueError, KeyError):
            continue
    return observed, ticks


def _publish_sweep(started_ns: int, evidence: dict) -> bool:
    """A late response cannot clear a newer failed check, or hide a recovery."""
    with kv_write_scope(timeout_seconds=0.25):
        prior = kv_get(SWEEP_KV_KEY, {})
        if isinstance(prior, dict):
            previous = prior.get("started_ns")
            if type(previous) is int and previous > started_ns:
                return False
            if evidence.get("read_failed"):
                evidence["last_success_at"] = prior.get("at") or prior.get("last_success_at")
        kv_set(SWEEP_KV_KEY, {**evidence, "started_ns": started_ns})
    return True


def confirm_replacement_stops() -> bool:
    """Read back a mainnet replacement without running any order maintenance.

    Never clear mismatch or failure evidence here. Only a regular sweep can
    recover those cases. Check the same wallet, positions and current stop IDs
    before publishing. A newer sweep always wins.
    """
    from forven import shared_pool
    from forven.db import get_db_best_effort
    from forven.exchange.hyperliquid import get_open_orders
    from forven.portfolio.timeline import shared_check

    started_ns = time.time_ns()
    try:
        if not enabled() or not shared_pool.pool_active():
            return False
        prior = kv_get(SWEEP_KV_KEY, {})
        account = _stop_account(False)
        if (
            not account or account != prior.get("account") or prior.get("network") != "mainnet"
            or not isinstance(prior.get("positions"), dict)
            or any(prior.get(k) for k in ("read_failed", "mismatched", "confirmed", "disaster_fired", "carry"))
            or mismatches() or carries()
        ):
            return False
        tracked = _tracked_stops()
        reading = "positions"
        try:
            positions = exchange_positions(False)
            reading = "orders"
            orders = _orders_by_coin(get_open_orders(testnet=False))
            observed_ms = time.time_ns() // 1_000_000
        except Exception:
            _publish_sweep(started_ns, {
                "read_failed": reading, "failed_at": _iso(), "network": "mainnet",
            })
            return False
        observed, ticks = _observed_stops(tracked, orders, testnet=False)
        if account != _stop_account(False) or tracked != _tracked_stops():
            return False
        # A changed position must be reconciled by a full sweep. Publish the
        # observation without renewal of any previous stop proof in that case.
        matched = positions == prior["positions"]
        evidence = {
            **prior, "positions": positions, "resting_stops": observed if matched else {},
            "resting_stop_ticks": ticks if matched else {},
            "at": datetime.fromtimestamp(observed_ms / 1000, timezone.utc).isoformat(),
        }
        if not _publish_sweep(started_ns, evidence) or not matched:
            return False
        shared_check(get_db_best_effort, evidence, observed_ms)
        return set(observed) == set(tracked) == {k for k, v in positions.items() if v}
    except Exception:
        log.warning("Could not verify replacement stops independently", exc_info=True)
        return False


def sweep(*, positions: dict[str, float] | None = None, open_orders: list | None = None,
          testnet: bool | None = None) -> dict:
    """Check every coin's books against the exchange and keep the disaster stops right.

    Reads only, plus protective-stop upkeep. A difference is recorded and, once
    confirmed on a second sweep, blocks new entries on that coin and alerts the
    operator. The one case settled here is a fired disaster stop.
    """
    if not enabled():
        return {}
    _ensure_schema()
    rows = open_rows()
    tracked = _tracked_stops()
    known = mismatches()
    with get_db() as conn:
        pending = {str(row[0]) for row in conn.execute("SELECT coin FROM live_netting_carry_pending")}
    from forven import shared_pool

    testnet = _testnet() if testnet is None else testnet
    pool_read = not testnet and positions is None and open_orders is None and shared_pool.pool_active()
    if not pool_read and not rows and not tracked and not known and not carries() and not pending and positions is None:
        return {}

    account = _stop_account(testnet)
    started_ns = time.time_ns()
    reading = "positions"
    try:
        if positions is None:
            positions = exchange_positions(testnet)
        reading = "orders"
        if open_orders is None:
            from forven.exchange.hyperliquid import get_open_orders

            open_orders = get_open_orders(testnet=testnet)
        orders_by_coin = _orders_by_coin(open_orders)
    except Exception:
        # A failed read invalidates the previous sweep immediately. Do not
        # infer flat positions or missing stops. Let the read adapter own its
        # retries and never replay the order-maintenance part of this sweep.
        try:
            _publish_sweep(started_ns, {
                "read_failed": reading, "failed_at": _iso(),
                "network": "testnet" if testnet else "mainnet",
            })
        except Exception:
            log.warning("Could not record an unavailable netting snapshot")
        raise

    by_coin: dict[str, list[dict]] = {}
    for row in rows:
        by_coin.setdefault(row["coin"], []).append(row)

    out: dict = {"coins": 0, "mismatched": [], "confirmed": [], "disaster_fired": [], "stops": {}, "carry": {}}
    carried = carries()
    observed_ms = time.time_ns() // 1_000_000
    now = time.time()
    for coin in sorted(set(by_coin) | set(tracked) | set(known) | set(positions) | set(carried) | pending):
        out["coins"] += 1
        if now - _last_order_at.get(coin, 0.0) < ORDER_SETTLE_SECONDS:
            continue  # an order of ours just went through: let the read catch up
        coin_rows = by_coin.get(coin, [])
        # Skip coins with a fresh in-flight order_pending entry (save-then-send window)
        # so the background sweep cannot record a false mismatch before the HTTP send completes.
        if any(
            not r.get("confirmed")
            and (r.get("signal_data") or {}).get("entry_finalization_state") == "order_pending"
            and (opened := _parse_ts(r.get("opened_at"))) is not None
            and (_now() - opened).total_seconds() < max(ORDER_SETTLE_SECONDS, 30.0)
            for r in coin_rows
        ):
            continue
        held = float(positions.get(coin, 0.0))
        stop = tracked.get(coin)
        wrong_account = _stop_account_changed(stop, testnet, account)
        if not wrong_account and (coin_rows or coin in carried or coin in pending):
            try:
                with get_db() as conn:
                    _require_adjustment_wallet(conn, coin, coin_rows, account, testnet)
                    pending_owner = conn.execute(
                        "SELECT account FROM live_netting_carry_pending WHERE coin=?", (coin,),
                    ).fetchone()
                    if pending_owner and pending_owner["account"] != account:
                        wrong_account = True
            except ValueError:
                wrong_account = True
        if not wrong_account and coin in carried and not coin_rows and _same(held, 0.0) and not _carry_pending(coin):
            _set_carry(coin, 0.0)  # closed on the exchange (by hand, or the flatten below)
            carried.pop(coin, None)
        books = expected_position(coin, coin_rows)
        order_ids = orders_by_coin.get(coin, {})

        if coin in pending or _carry_pending(coin):
            out["carry"][coin] = "pending reconciliation"
            # Never infer the order status from a flat snapshot. Keep stop
            # maintenance running and leave all mismatch evidence intact.
            if not wrong_account and _same(books,held):
                try:
                    out["stops"][coin] = refresh_disaster_stop(
                        coin, testnet=testnet, open_order_ids=order_ids, snapshot=(held, stop),
                    )
                except Exception as exc:  # noqa: BLE001
                    out["stops"][coin] = f"error: {exc}"
                continue
        if not wrong_account and _same(books, held):
            if coin in carried:
                out["carry"][coin] = _settle_carry(coin, coin_rows, held, testnet)
            if coin in known:
                _clear_mismatch(coin)
            _clear_stale_pending_closes(coin_rows)
            try:
                out["stops"][coin] = refresh_disaster_stop(
                    coin, testnet=testnet, open_order_ids=order_ids, snapshot=(held, stop),
                )
            except Exception as exc:  # noqa: BLE001
                out["stops"][coin] = f"error: {exc}"
            continue

        stop_gone = bool(stop and stop.get("oid") and str(stop["oid"]) not in order_ids)
        note = None
        if wrong_account:
            note = "Verify the original wallet, network and stop fill history in Live netting."
        elif stop_gone:
            note = "The stop is no longer resting. Verify the original wallet and complete fill history in Live netting."
        seen = _record_mismatch(coin, books, held, note)
        out["mismatched"].append(coin)
        if seen < MISMATCH_CONFIRM_SWEEPS:
            continue
        if (not wrong_account and stop_gone and held == 0.0 and coin_rows
                and _handle_disaster_fired(coin, coin_rows, stop, testnet)):
            out["disaster_fired"].append(coin)
            continue
        out["confirmed"].append(coin)
        if seen == MISMATCH_CONFIRM_SWEEPS:
            _notify(
                "live_netting_mismatch", coin,
                f"Books and exchange disagree ({coin})",
                f"Forven's live trades on {coin} add up to {books:g} but the exchange holds {held:g}. "
                f"New entries on {coin} are paused. {note or 'Open the Live netting page to resolve it.'}",
            )
    try:
        # Publish the original observation first. A placement response
        # cannot attest to a replacement being on the book.
        observed, ticks = _observed_stops(tracked, orders_by_coin, testnet=testnet)
        evidence = {
            "at": datetime.fromtimestamp(observed_ms / 1000, timezone.utc).isoformat(),
            "positions": positions, "resting_stops": observed,
            "resting_stop_ticks": ticks,
            "network": "testnet" if testnet else "mainnet",
            "account": account if account == _stop_account(testnet) else None,
            **{k: v for k, v in out.items() if k != "stops"},
        }
        if not _publish_sweep(started_ns, evidence):
            return out
        if not testnet and observed:
            from forven.db import get_db_best_effort
            from forven.portfolio.timeline import shared_check

            shared_check(get_db_best_effort, evidence, observed_ms)
        if pool_read and any(v in {"placed", "removed", "changed"} for v in out["stops"].values()):
            confirm_replacement_stops()
    except Exception:  # noqa: BLE001
        log.warning("Could not record the netting sweep evidence")
    return out


_dust_flatten_tried: dict[str, float] = {}
DUST_FLATTEN_RETRY_SECONDS = 3600.0


def _settle_carry(coin: str, rows: list[dict], held: float, testnet: bool) -> str:
    """Send the coin's carry once it can be: worth the minimum, or all that is left."""
    from forven.exchange import hyperliquid as hl

    owed = carry(coin)
    if _same(owed, 0.0):
        return "none"
    if _carry_pending(coin):
        return "pending reconciliation"
    with _lock(coin):
        try:
            price = _float(hl.get_all_mids(testnet).get(coin))
            if not price:
                return "no price"
            side = "sell" if owed > 0 else "buy"
            if not rows:
                # Only the carry is left: a reduce-only flatten of the whole position,
                # which the exchange takes under the minimum too. Tried hourly.
                if time.time() - _dust_flatten_tried.get(coin, 0.0) < DUST_FLATTEN_RETRY_SECONDS:
                    return "waiting"
                request_id = _claim_carry(coin, owed, owed, testnet, held=held, reduce_only=True)
                if not request_id:
                    return "pending reconciliation"
                _dust_flatten_tried[coin] = time.time()
                result = hl.close_position(
                    coin, abs(held), side, testnet=testnet, idempotency_key=request_id,
                    repair_check=_adjustment_guard(
                        coin, request_id, testnet=testnet, reduce_only=True, purpose="carry", owed=owed,
                    ),
                )
            elif abs(owed) * price + 1e-9 >= MIN_ORDER_USD:
                request_id = _claim_carry(coin, owed, owed, testnet, held=held)
                if not request_id:
                    return "pending reconciliation"
                result = _maintenance_order(
                    coin, side, abs(owed), idempotency_key=request_id, testnet=testnet, purpose="carry",
                )
            else:
                return "held"
        except Exception as exc:  # noqa: BLE001
            log.warning("live netting: carry of %g %s unconfirmed: %s", owed, coin, exc)
            return f"error: {exc}"
        finally:
            _last_order_at[coin] = time.time()
    from forven.execution_results import definitive_open_refusal

    if definitive_open_refusal(result):
        _finish_carry(coin, request_id, owed)
        return "refused"
    filled = _carry_quantity(result, owed)
    if filled is None:
        return "pending reconciliation"
    left = float(Decimal(str(owed)) - (1 if owed > 0 else -1) * Decimal(str(filled)))
    _finish_carry(coin, request_id, left)
    _dust_flatten_tried.pop(coin, None)
    return "sent"


def reconcile(snapshot: dict, *, testnet: bool) -> dict:
    """The reconcile pass for the master wallet while the engine is on.

    The one-trade-per-position matcher cannot be used: with shared coins a
    trade has no exchange position of its own to be matched to. The check is
    the net position per coin; confirmed differences are returned as
    discrepancies, which is what pauses new entries until an operator acts.
    """
    rows = snapshot["positions"] if "positions" in snapshot else verified_exchange_positions(
        {"positions": snapshot["raw_positions"]},
    )
    positions = _parse_positions(rows)
    sweep(positions=positions, open_orders=snapshot["open_orders"], testnet=testnet)
    discrepancies = [
        {
            "type": "netting_position_mismatch",
            "details": (
                f"{coin}: live trades add up to {item['book_units']:g} but the exchange holds "
                f"{item['exchange_units']:g}"
            ),
        }
        for coin, item in sorted(mismatches(confirmed_only=True).items())
    ]
    if not testnet:
        from forven.portfolio.confirmation import strict_ids

        with get_db() as conn:
            claimed = strict_ids(conn)
        for row in open_rows():
            if row["trade_id"] in claimed and not row["confirmed"]:
                discrepancies.append({
                    "type": "entry_execution_unverified",
                    "details": f"Trade {row['trade_id']} has no matched order receipt. Its risk remains reserved.",
                })
    return {
        "sqlite_open": len(open_rows()),
        "exchange_open": len([c for c, v in positions.items() if not _same(v, 0.0)]),
        "discrepancies": discrepancies,
        "informational": [],
        "adopted_positions": [],
        "adopted_count": 0,
        "resolved_actions": [],
        "synced": not discrepancies,
        "testnet": bool(testnet),
        "netting": True,
    }


def close_offset_rows_after_flatten(prices: dict[str, float] | None = None) -> list[str]:
    """After the kill switch flattened the account: close rows no position backs.

    The flatten closes every row on a coin the exchange held. Rows that offset
    each other exactly (the exchange held nothing) are left over; with trading
    halted they are closed in the books at the current price.
    """
    if not enabled():
        return []
    by_coin: dict[str, list[dict]] = {}
    try:
        _ensure_schema()
        testnet = _testnet()
        account = _stop_account(testnet)
        for row in open_rows():
            by_coin.setdefault(row["coin"], []).append(row)
        positions = exchange_positions(testnet)
    except Exception as exc:  # noqa: BLE001
        log.error("live netting: could not read positions after the flatten: %s", exc)
        return []
    if prices is None:
        try:
            from forven.exchange.hyperliquid import get_all_mids

            prices = get_all_mids(testnet)
        except Exception:  # noqa: BLE001
            prices = {}
    closed: list[str] = []
    for coin, rows in by_coin.items():
        # One empty response does not prove the fate of unmatched orders.
        # Only genuinely offsetting, settled entries qualify for this path.
        if not _same(float(positions.get(coin, 0.0)), 0.0) or not _same(book_net(coin, rows), 0.0):
            continue
        if _has_unconfirmed_order(rows) or _carry_pending(coin):
            continue
        price = _float((prices or {}).get(coin))
        offset_extra: dict[str, object] = {
            "netting": True,
            "netting_offset_close": True,
            "netting_close_mode": "kill_switch_netting_offset",
            "exit_exchange_order_id": None,
        }
        if account:
            offset_extra["netting_account"] = account
            offset_extra["netting_close_account"] = account
        if price is not None:
            offset_extra["netting_offset_reference_price"] = price
        try:
            closed += _close_rows_in_books(
                rows, price, "kill_switch", "kill_switch_netting_offset",
                offset_extra, close_incomplete=True, coin=coin, account=account, testnet=testnet,
            )
        except (sqlite3.Error, ValueError):
            log.warning("live netting: offset trades for %s require reconciliation", coin)
            continue
        try:
            refresh_disaster_stop(coin)
        except Exception:  # noqa: BLE001
            pass
    return closed


# --- operator tools --------------------------------------------------------------


def _repair_leg(
    coin: str, delta: float, *, held: float, carried: float, rows: list[dict],
    account: str, testnet: bool, reduce_only: bool, final: bool,
) -> None:
    """Commit a unique adjustment before each effect, including the leg beyond flat."""
    from forven.exchange import hyperliquid as hl
    from forven.execution_results import definitive_open_refusal

    if not reduce_only:
        _require_increase_allowed()
    side = "buy" if delta > 0 else "sell"
    with get_db_immediate() as conn:
        _require_mismatch_snapshot(conn, coin, rows)
        request = _reserve_adjustment(
            conn, coin, before=carried, owed=-delta, held=held, account=account, testnet=testnet,
            reduce_only=reduce_only, purpose="operator_repair", rows=rows,
        )
        if not request:
            raise ValueError("The adjustment changed. Reconcile the original order.")
    guard = _adjustment_guard(
        coin, request, testnet=testnet, reduce_only=reduce_only, purpose="operator_repair", owed=-delta, rows=rows,
    )
    if reduce_only:
        result = hl.close_position(
            coin, abs(delta), side, testnet=testnet, idempotency_key=request, repair_check=guard,
        )
    else:
        result = _maintenance_order(
            coin, side, abs(delta), testnet=testnet, purpose="operator_repair",
            idempotency_key=request, repair_check=guard,
        )
    refused = definitive_open_refusal(result)
    if not refused and (
        _carry_quantity(result, delta) != abs(delta)
        or not _same(exchange_positions(testnet).get(coin, 0.0), held + delta)
    ):
        raise ValueError("Adjustment unconfirmed. Reconcile the original order before another attempt.")
    if account != _stop_account(testnet):
        raise ValueError("Wallet changed. Reconcile the original adjustment.")
    with get_db_immediate() as conn:
        _require_mismatch_snapshot(conn, coin, rows, request_id=request)
        _check_adjustment_binding(conn, request)
        _require_adjustment_wallet(conn, coin, rows, account, testnet)
        cleared = conn.execute(
            """DELETE FROM live_netting_carry_pending WHERE coin=? AND request_id=? AND account=?
               AND before_units=coalesce((SELECT units FROM live_netting_carry WHERE coin=?),0)""",
            (coin, request, account, coin),
        )
        if cleared.rowcount != 1:
            raise ValueError("The adjustment changed. Reconcile the original order.")
        if final and not refused:
            _write_carry(conn, coin, 0, None, account=account)
            conn.execute("DELETE FROM live_netting_mismatch WHERE coin=?", (coin,))
    if refused:
        raise ValueError("The adjustment was refused. Check current limits and refresh Live netting.")


def resolve_mismatch(coin: str, action: str) -> dict:
    """Operator's choice for a coin whose books and exchange position differ.

    ``trade_to_books``: send the order that makes the exchange hold what the
    books say. ``close_books``: the exchange is right and holds nothing, so
    close the coin's live trades in the books at the current price, no order.
    """
    from forven.exchange import hyperliquid as hl

    coin = coin_of(coin)
    action = str(action or "").strip().lower()
    if not enabled():
        raise ValueError("The netting engine is off.")
    testnet = _testnet()
    account = _stop_account(testnet)
    with _lock(coin):
        rows = open_rows(coin)
        if any(r["signal_data"].get("netting_account") and r["signal_data"]["netting_account"] != account for r in rows):
            raise ValueError("Verify the original wallet and network before resolving these trades.")
        books = book_net(coin, rows)
        held = exchange_positions(testnet).get(coin, 0.0)
        raw_mid = hl.get_all_mids(testnet).get(coin)
        mid = None if isinstance(raw_mid, bool) else _float(raw_mid)
        stop = _tracked_stops().get(coin)
        if _stop_account_changed(stop, testnet, account) or account != _stop_account(testnet):
            raise ValueError("Verify the original wallet and network before resolving this stop.")
        carried = carry(coin)
        matches = _same(books + carried, held)
        with get_db_immediate() as conn:
            _require_mismatch_snapshot(conn, coin, rows)
            _require_adjustment_wallet(conn, coin, rows, account, testnet)
            if matches:
                conn.execute("DELETE FROM live_netting_mismatch WHERE coin=?", (coin,))
        if matches:
            refresh_disaster_stop(coin, testnet=testnet)
            return {"ok": True, "action": "none", "detail": f"{coin} already matches."}
        if stop and stop.get("oid") and _same(held, 0.0) and action in {"trade_to_books", "close_books"}:
            orders = _orders_by_coin(hl.get_open_orders(testnet=testnet))
            if str(stop["oid"]) not in orders.get(coin, {}):
                if action != "close_books":
                    raise ValueError("Check the missing stop and fills before sending another order.")
                if not account or account != _stop_account(testnet):
                    raise ValueError("Verify the original wallet and network before closing these books.")
                if not mid or mid <= 0:
                    raise ValueError(f"No current price for {coin}. Refresh Live netting and retry.")
                closed = _settle_missing_stop(coin, rows, stop, testnet, account, mid, operator=True)
                return {"ok": True, "action": action, "closed_trades": closed}
        if action == "close_books":
            if not _same(held, 0.0):
                raise ValueError(
                    f"The exchange still holds {held:g} {coin}. Close it on the exchange first, or "
                    "choose to trade the exchange to the books."
                )
            closed = _close_rows_in_books(
                rows, mid, "netting_books_closed", "netting_operator",
                {"netting_operator_close": True}, coin=coin, account=account, testnet=testnet,
            )
            refresh_disaster_stop(coin, testnet=testnet)
            return {"ok": True, "action": action, "closed_trades": closed}
        if action != "trade_to_books":
            raise ValueError("action must be 'trade_to_books' or 'close_books'")
        if not mid:
            raise ValueError(f"No price for {coin}.")
        # Convert once at the venue boundary. Floating-point subtraction can
        # otherwise lose one whole lot when the SDK rounds down.
        delta = float(Decimal(str(books)) - Decimal(str(held)))
        if abs(delta) * mid + 1e-9 < MIN_ORDER_USD:
            raise ValueError(
                f"The difference ({abs(delta):g} {coin}, about ${abs(delta) * mid:.2f}) is under the "
                f"exchange's ${MIN_ORDER_USD:.0f} minimum order."
            )
        if not account:
            raise ValueError("Cannot verify the original wallet and network.")
        reduction = math.copysign(min(abs(delta), abs(held)), delta) if held * delta < 0 else 0.0
        rest = float(Decimal(str(delta)) - Decimal(str(reduction)))
        try:
            if reduction:
                _repair_leg(
                    coin, reduction, held=held, carried=carried, rows=rows, account=account,
                    testnet=testnet, reduce_only=True, final=not rest,
                )
            if rest:
                if abs(rest) * mid + 1e-9 < MIN_ORDER_USD:
                    raise ValueError("Residual adjustment is under the minimum. Reconcile the partial repair.")
                _repair_leg(
                    coin, rest, held=float(Decimal(str(held)) + Decimal(str(reduction))),
                    carried=carried, rows=rows, account=account,
                    testnet=testnet, reduce_only=False, final=True,
                )
        finally:
            _last_order_at[coin] = time.time()
        _last_order_at[coin] = 0.0
        refresh_disaster_stop(coin, testnet=testnet)
        return {"ok": True, "action": action, "orders": int(bool(reduction)) + int(bool(rest)), "delta_units": delta}


# --- slots -----------------------------------------------------------------------


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _cohort_weights() -> dict[str, float] | None:
    """Live strategy -> share of a slot it trades at (probation size, else 1.0)."""
    from forven.exchange.risk import live_cohort_ids
    from forven.netting_shadow import size_fractions

    cohort = live_cohort_ids()
    if cohort is None:
        return None
    with get_db() as conn:
        return size_fractions(conn, set(cohort), 100.0)


def _merge_intervals(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def _history_intervals(weights: dict[str, float]) -> list[tuple]:
    """Full-size (1.0) non-overlapping exposure intervals for the live cohort.

    Slots are budgeted at full size (1.0) so probation's 25%/50% multiplier
    actually reduces dollar risk instead of shrinking the slot denominator and
    cancelling itself out. Failed trades and historical paper trades outside a
    strategy's home market are excluded, and overlapping intervals for the same
    strategy are merged so one strategy never counts as multiple slots.
    """
    if not weights:
        return []
    from forven.multi_coin import coin_key

    now = _now()
    since = (now - timedelta(days=HISTORY_DAYS)).isoformat()
    with get_db() as conn:
        rows = conn.execute(
            """SELECT COALESCE(t.strategy_id, t.strategy) AS sid, t.opened_at, t.closed_at,
                      t.status, t.execution_type, COALESCE(t.asset, t.symbol) AS trade_asset,
                      s.symbol AS home_symbol
               FROM trades t LEFT JOIN strategies s ON s.id = COALESCE(t.strategy_id, t.strategy)
               WHERE t.opened_at >= ?
                 AND UPPER(COALESCE(t.status, '')) IN ('OPEN', 'CLOSED')""",
            (since,),
        ).fetchall()
    per_strategy: dict[str, list[tuple[datetime, datetime]]] = {}
    for row in rows:
        sid = str(row["sid"] or "")
        if sid not in weights:
            continue
        kind = str(row["execution_type"] or "").lower()
        if kind in {"paper", "paper_challenger"}:
            home, actual = coin_key(row["home_symbol"]), coin_key(row["trade_asset"])
            if home and actual and actual != home:
                continue
        start = _parse_ts(row["opened_at"])
        end = _parse_ts(row["closed_at"]) if str(row["status"] or "").upper() != "OPEN" else now
        if start is None or end is None or end <= start:
            continue
        per_strategy.setdefault(sid, []).append((start, end))
    return [(start, end, 1.0) for spans in per_strategy.values() for start, end in _merge_intervals(spans)]


_SLOT_HISTORY_BASIS = "full_size_home_market"


def slot_state(equity: float | None, *, refresh: bool = False, store_cache: bool = True) -> dict | None:
    """The slot plan for this install's balance. None when it cannot be worked out.

    The count is recalculated when the live cohort or a strategy's size changes,
    at most hourly otherwise. It never resizes a trade that is already open.
    Read-only reports pass store_cache=False to leave the admission cache alone.
    """
    from forven.netting_shadow import slot_plan

    eq = _float(equity)
    if eq is None or eq <= 0:
        return None
    weights = _cohort_weights()
    if weights is None:
        return None
    cfg = settings()
    signature = sorted((sid, round(w, 4)) for sid, w in weights.items())
    cached = kv_get(SLOTS_KV_KEY, None)
    fresh = (
        isinstance(cached, dict) and not refresh
        and cached.get("history_basis") == _SLOT_HISTORY_BASIS
        and cached.get("signature") == [list(item) for item in signature]
        and cached.get("coverage_pct") == cfg["live_netting_slot_coverage_pct"]
        and time.time() - float(cached.get("computed_ts") or 0.0) < SLOT_REFRESH_SECONDS
        and abs(float(cached.get("equity_usd") or 0.0) - eq) <= 0.10 * eq
    )
    if fresh:
        plan = dict(cached)
    else:
        smallest = min(weights.values(), default=1.0) or 1.0
        plan = slot_plan(
            eq, _history_intervals(weights),
            coverage_pct=cfg["live_netting_slot_coverage_pct"],
            # Leverage 1 for the ceiling: an order at the smallest size in use must
            # clear the exchange minimum even for a strategy that uses no leverage.
            leverage=1.0, smallest_size_pct=smallest * 100.0,
        )
        plan.update(
            history_basis=_SLOT_HISTORY_BASIS,
            signature=[list(item) for item in signature], coverage_pct=cfg["live_netting_slot_coverage_pct"],
            computed_ts=time.time(), computed_at=_iso(), equity_usd=round(eq, 2),
            cohort_size=len(weights), smallest_size_pct=round(smallest * 100.0, 2),
        )
        if store_cache:
            try:
                kv_set(SLOTS_KV_KEY, plan)
            except Exception:  # noqa: BLE001
                pass
    override = int(cfg["live_netting_slots_override"] or 0)
    if override > 0:
        plan["slots_calculated"] = plan["slots"]
        plan["slots"] = override
        plan["override"] = True
    plan["slot_usd"] = round(eq / max(int(plan["slots"]), 1), 4)
    plan["weights"] = weights
    return plan


def slot_slice(equity: float | None) -> tuple[float | None, dict]:
    """Sizing base for one live order: one slot. Same contract as ``risk.live_equity_slice``."""
    meta: dict = {"cohort_size": None, "account_equity_usd": None, "slice_usd": None, "netting": True}
    eq = _float(equity)
    if eq is None or eq <= 0:
        return None, {**meta, "reason": "account equity unavailable"}
    try:
        plan = slot_state(eq)
    except Exception as exc:  # noqa: BLE001 - fail closed, never guess a size
        return None, {**meta, "account_equity_usd": round(eq, 2), "reason": f"slot plan failed: {exc}"}
    if plan is None:
        return None, {**meta, "account_equity_usd": round(eq, 2), "reason": "live cohort unreadable"}
    return float(plan["slot_usd"]), {
        "cohort_size": plan.get("cohort_size"),
        "account_equity_usd": round(eq, 2),
        "slice_usd": plan["slot_usd"],
        "slots": plan["slots"],
        "slots_wanted": plan.get("slots_wanted"),
        "slots_capital_cap": plan.get("slots_capital_cap"),
        "netting": True,
    }


def slot_share(row: dict, weights: dict[str, float] | None = None) -> float:
    """How much of one slot an open trade takes: 1 at full size, its share on probation."""
    probation = row["signal_data"].get("probation")
    size_pct = _float(probation.get("size_pct")) if isinstance(probation, dict) else None
    if size_pct is not None:
        return min(max(size_pct / 100.0, 0.0), 1.0)
    return (weights or {}).get(row["strategy_id"], 1.0) if isinstance(probation, dict) else 1.0


def slots_in_use(rows: list[dict] | None = None, weights: dict[str, float] | None = None) -> float:
    rows = open_rows() if rows is None else rows
    return sum(slot_share(row, weights) for row in rows)


def slot_admission(strategy_id: str, equity: float | None) -> tuple[bool, str]:
    """Whether a slot is free for this strategy's next entry."""
    try:
        plan = slot_state(equity)
    except Exception as exc:  # noqa: BLE001
        return False, f"slot plan unavailable ({exc}); live entry refused"
    if plan is None:
        return False, "slot plan unavailable (no live balance or cohort); live entry refused"
    weights = plan.get("weights") or {}
    need = float(weights.get(str(strategy_id), 1.0))
    used = slots_in_use(weights=weights)
    total = float(plan["slots"])
    if used + need > total + 1e-9:
        return False, (
            f"all live slots are in use ({used:g} of {total:g}; this entry needs {need:g}). "
            "It can trade when a live position closes."
        )
    return True, f"slot free ({used:g} of {total:g} in use)"


# --- status ----------------------------------------------------------------------


def _entry_holds(plan: dict | None, rows: list[dict]) -> dict | None:
    """Existing-position-only decisions from one execution scan, never order authority."""
    from forven.strategies.sizing import LIVE_PROTECTIVE_STOP_HOLD

    if plan:
        members = set(plan.get("weights") or {})
    else:
        from forven.exchange.risk import live_cohort_ids

        members = set(live_cohort_ids() or ())
    if not members:
        return None
    state = kv_get("scanner_state", {})
    if not isinstance(state, dict) or state.get("requested_execution") is not True:
        return None
    scan = _parse_ts(state.get("last_scan"))
    diagnostics = state.get("diagnostics")
    # A later signal-only scan can retain the previous execution timestamp.
    if (not scan or scan > _now() or scan != _parse_ts(state.get("last_execution_scan"))
            or not isinstance(diagnostics, dict)):
        return None
    open_ids = {row["strategy_id"] for row in rows}
    held = []
    for sid in sorted(members, key=lambda s: (s not in open_ids, s)):
        item = diagnostics.get(sid)
        if (not isinstance(item, dict) or item.get("strategy_id") != sid
                or item.get("execution_decision") != "manage_existing_only"):
            continue
        reason = str(item.get("blocked_reason") or "")
        engine = reason.endswith("engine changed; revalidation required")
        hold = {"strategy_id": sid, "engine_changed": engine, "has_position": sid in open_ids}
        if reason == LIVE_PROTECTIVE_STOP_HOLD:
            hold["protective_stop_missing"] = True
        held.append(hold)
    if not held:
        return None
    return {
        "scanned_at": scan.isoformat(), "stale": _now() - scan > timedelta(minutes=20),
        "cohort_size": len(members), "strategies": held,
    }


def _display_trigger(stop: dict, sweep: dict, account: str | None) -> str | None:
    """Show an exchange trigger only when the current tracked order was observed."""
    from forven.portfolio.book import MAX_ACCOUNT_AGE_MS
    from forven.portfolio.protection import verified_stop_tick
    from forven.portfolio.sizing import fmt

    try:
        coin = stop["coin"]
        at = _parse_ts(sweep.get("at"))
        tick = sweep["resting_stop_ticks"][coin]
        if (not account or account != sweep.get("account") or sweep.get("network") != "mainnet"
                or not at or not 0 <= (_now() - at).total_seconds() * 1000 <= MAX_ACCOUNT_AGE_MS
                or not stop.get("oid") or stop.get("error") or sweep.get("read_failed")
                or tick["oid"] != stop["oid"] or sweep["resting_stops"][coin] != stop["oid"]):
            return None
        return fmt(verified_stop_tick(stop["price"], tick["price"], tick["size_decimals"]))
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return None


def status() -> dict:
    cfg = settings()
    out: dict = {
        "enabled": bool(cfg["live_netting_enabled"]),
        "active": enabled(),
        "books_on": _books_on(),
        "settings": cfg,
        "coins": [],
        "slots": None,
    }
    try:
        _ensure_schema()
        rows = open_rows()
        tracked = _tracked_stops()
        known = mismatches()
        carried = carries()
        last = kv_get(SWEEP_KV_KEY, None)
        last = last if isinstance(last, dict) else {}
        held = last.get("positions") if isinstance(last.get("positions"), dict) else {}
        out["last_sweep_at"] = last.get("at")
        scope = _stop_account(False) if tracked and last.get("network") == "mainnet" else None
        by_coin: dict[str, list[dict]] = {}
        for row in rows:
            by_coin.setdefault(row["coin"], []).append(row)
        for coin in sorted(set(by_coin) | set(tracked) | set(known) | set(carried)):
            coin_rows = by_coin.get(coin, [])
            stop = tracked.get(coin)
            issue = known.get(coin)
            out["coins"].append({
                "coin": coin,
                "book_units": book_net(coin, coin_rows),
                "carry_units": carried.get(coin, 0.0),
                "exchange_units": held.get(coin, 0.0) if out["last_sweep_at"] else None,
                "long_units": sum(r["size"] for r in coin_rows if r["side"] > 0),
                "short_units": sum(r["size"] for r in coin_rows if r["side"] < 0),
                "disaster_stop": (
                    {**{k: stop.get(k) for k in ("oid", "direction", "size", "price", "placed_at", "error")},
                     "observed_trigger": _display_trigger(stop, last, scope)}
                    if stop else None
                ),
                "mismatch": (
                    {k: issue.get(k) for k in ("book_units", "exchange_units", "seen", "first_seen", "confirmed", "note")}
                    if issue else None
                ),
                "trades": [
                    {
                        **{k: r.get(k) for k in ("trade_id", "strategy_id", "side", "size", "entry_price", "stop_price", "target_price", "opened_at")},
                        "slot_share": slot_share(r),
                    }
                    for r in coin_rows
                ],
            })
        equity = None
        try:
            ds = kv_get("daemon_state", {}) or {}
            equity = _float(ds.get("account_equity")) or _float((ds.get("exchange_account") or {}).get("accountValue"))
        except Exception:  # noqa: BLE001
            equity = None
        from forven import shared_pool

        out["allocator"] = shared_pool.allocator_mode()
        if out["allocator"] == "pool":
            from forven.exchange.risk import live_portfolio_exposure, pool_view

            out["shared_pool"] = pool_view(equity, live_portfolio_exposure())
        plan = slot_state(equity) if equity and out["allocator"]!="pool" else None
        if plan:
            used = slots_in_use(rows, plan.get("weights"))
            out["slots"] = {
                **{k: plan.get(k) for k in (
                    "slots", "slots_wanted", "slots_capital_cap", "capital_bound", "slot_usd", "override",
                    "slots_calculated", "cohort_size", "smallest_size_pct", "equity_usd", "computed_at",
                )},
                "in_use": used,
            }
            try:
                from forven.netting_shadow import slot_history_review

                out["slots"]["history_review"] = slot_history_review(plan)
            except Exception as exc:  # noqa: BLE001 — a diagnostic must never hide the active book
                log.debug("Slot history review unavailable: %s", exc)
        if out["active"]:
            try:
                out["entry_holds"] = _entry_holds(plan, rows)
            except Exception as exc:  # noqa: BLE001 — slot status must survive missing scanner diagnostics
                log.debug("Live entry holds unavailable: %s", exc)
    except Exception as exc:  # noqa: BLE001 - status must always answer
        out["error"] = str(exc)
    return out


def reconcile_carry_receipt(proof: CarryReceipt) -> float:
    """Resolve a lost carry or operator repair from matched terminal evidence.

    This internal reconciliation primitive has no HTTP or agent action. It
    cannot send an order or invent a strategy close. A closing strategy must
    already have been reconciled by its normal exit owner before the carry
    associated with its exit can be settled.
    """
    from forven.portfolio.carry import verify
    from forven.portfolio.models import encode
    from forven.portfolio.sizing import decimal

    _ensure_schema()
    coin = coin_of(proof.asset)
    payload = encode(proof)
    with _lock(coin):
        account = _stop_account(proof.testnet)
        if not account or account != proof.account:
            raise ValueError("carry_account_mismatch")
        with get_db() as conn:
            prior = conn.execute(
                "SELECT payload,remaining FROM live_netting_carry_receipts WHERE request_id=?",
                (proof.request_id,),
            ).fetchone()
            if prior:
                if prior["payload"] != payload:
                    raise ValueError("carry_receipt_changed")
                return float(prior["remaining"])
        # Fetch outside the SQLite transaction, under the existing coin lock.
        held = exchange_positions(proof.testnet).get(coin, 0.0)
        if _stop_account(proof.testnet) != account:
            raise ValueError("carry_account_mismatch")
        with get_db_immediate() as conn:
            row = conn.execute(
                """SELECT p.*,coalesce(c.units,0) AS carried,a.purpose,a.book FROM live_netting_carry_pending p
                   LEFT JOIN live_netting_adjustment_terms a USING(request_id)
                   LEFT JOIN live_netting_carry c USING(coin) WHERE p.coin=? AND p.request_id=?""",
                (coin, proof.request_id),
            ).fetchone()
            if not row or decimal(row["before_units"]) != decimal(row["carried"]):
                raise ValueError("carry_claim_changed")
            _check_adjustment_binding(conn, proof.request_id, legacy_receipt=True)
            movement = verify(dict(row), proof, account=account, held=held)
            owed = decimal(row["before_units"])
            if row["closing_trade"] and movement:
                trade = conn.execute(
                    """SELECT status,asset,book,signal_data FROM trades WHERE id=? AND execution_type='live'""",
                    (row["closing_trade"],),
                ).fetchone()
                if (
                    not trade
                    or coin_of(trade["asset"]) != coin
                    or trade["book"] not in (None, "", "main")
                    or trade["status"] != "CLOSED"
                    or str(json.loads(trade["signal_data"] or "{}").get("exit_exchange_order_id"))
                    != proof.venue_id
                ):
                    raise ValueError("carry_exit_reconciliation_required")
                owed = decimal(row["order_units"])
            if row["purpose"] == "operator_repair":
                rows = open_rows(coin, connection=conn)
                _require_adjustment_wallet(conn, coin, rows, account, proof.testnet)
                _require_mismatch_snapshot(conn, coin, rows, request_id=proof.request_id)
                if row["book"] != _stop_book(rows):
                    raise ValueError("carry_repair_book_changed")
                left = float(owed)
                if movement and _same(book_net(coin, rows), held):
                    left = 0.0
                    conn.execute("DELETE FROM live_netting_mismatch WHERE coin=?", (coin,))
            else:
                left = float(owed + movement)
            try:
                conn.execute(
                    """INSERT INTO live_netting_carry_receipts
                       (request_id,account,venue_id,coin,payload,remaining,settled_at) VALUES(?,?,?,?,?,?,?)""",
                    (proof.request_id, account, proof.venue_id, coin, payload, left, _iso()),
                )
                conn.executemany(
                    "INSERT INTO live_netting_carry_fills(account,fill_id,request_id) VALUES(?,?,?)",
                    [(account, fill.fill_id, proof.request_id) for fill in proof.fills],
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("carry_receipt_reused") from exc
            if row["purpose"] is None:
                # A pre-upgrade claim carried its original wallet and client
                # ID. Only a verified terminal receipt may restore that owner.
                conn.execute(
                    """INSERT INTO live_netting_carry_owner(coin,account)
                       SELECT coin,? FROM live_netting_carry WHERE coin=? ON CONFLICT(coin) DO NOTHING""",
                    (account, coin),
                )
            _write_carry(conn, coin, left, "confirmed by terminal adjustment receipt", account=account)
            conn.execute("DELETE FROM live_netting_carry_pending WHERE request_id=?", (proof.request_id,))
        return left


def retire_offsetting_legs(
    coin: str,
    *,
    mark_price: float | None = None,
    reason: str = "Emergency zero-net ledger retirement",
    actor: str = "operator",
    confirm: str | None = None,
) -> dict:
    """Sec 7a atomic ledger adjustment retiring equal opposing legs during a halt.

    Never invents venue fills. Only retires exact equal opposite units at one
    verified mark price when the coin has zero unresolved mismatch, preserving
    loss history and excluding the retired legs from trial credit.
    """
    if str(confirm or "").strip().upper() != "RETIRE ZERO NET":
        raise ValueError("Type RETIRE ZERO NET to authorize emergency zero-net leg retirement.")
    c = coin_of(coin)
    from decimal import Decimal
    from forven.db import get_db_immediate
    from forven.exchange.hyperliquid import get_open_orders
    from forven.portfolio.book import kv
    from forven.portfolio.pool_access import write
    from forven.price_snapshot import fresh_prices
    from forven.scanner import _live_size_step

    _ensure_schema()
    if mark_price is not None:
        raise ValueError("Caller-supplied marks are not permitted")
    if not c or not reason.strip():
        raise ValueError("Asset and audit reason required")

    def snapshot(conn: sqlite3.Connection) -> tuple:
        halt=kv(conn,"system_state")
        if halt.get("paused") is not True or not halt.get("paused_at"):
            raise ValueError("Active operator halt required")
        rows=open_rows(c,connection=conn)
        expected={r["trade_id"] for r in rows}
        raw=conn.execute("SELECT id,asset FROM trades WHERE status='OPEN' AND lower(coalesce(execution_type,'live'))='live'").fetchall()
        actual={r["id"] for r in raw if coin_of(r["asset"])==c}
        ledger={r[0] for r in conn.execute("SELECT trade_id FROM portfolio_positions WHERE execution_type='live' AND asset=?",(c,))}
        if not expected or actual!=expected or ledger!=expected or _has_unconfirmed_order(rows):
            raise ValueError("Unresolved ledger or order")
        if any(not r["confirmed"] or r["signal_data"].get("netting_account")!=account or
               r["signal_data"].get("entry_finalization_state")!="finalized_direct" or r["signal_data"].get("pending_close") for r in rows):
            raise ValueError("Unconfirmed or foreign leg")
        if (conn.execute("SELECT 1 FROM live_netting_mismatch WHERE coin=?",(c,)).fetchone()
            or conn.execute("SELECT 1 FROM live_netting_carry_pending WHERE coin=?",(c,)).fetchone()
            or conn.execute("SELECT 1 FROM live_netting_carry WHERE coin=? AND units!=0",(c,)).fetchone()
            or conn.execute("SELECT 1 FROM live_netting_stops WHERE coin=? AND oid IS NOT NULL",(c,)).fetchone()
            or kv(conn,"forven:live_netting:stop:"+c).get("oid")):
            raise ValueError("Unresolved stop, mismatch or carry")
        return halt["paused_at"],sorted(rows,key=lambda r:r["trade_id"])

    with _lock(c):
        testnet=_testnet()
        account=_stop_account(testnet)
        if not account:
            raise ValueError("Account not verified")
        with get_db() as conn:
            before=snapshot(conn)
        step=_live_size_step(c)
        if not step:
            raise ValueError("Lot size unknown")
        started=time.monotonic()
        if exchange_positions(testnet).get(c,0)!=0 or _orders_by_coin(get_open_orders(testnet=testnet)).get(c):
            raise ValueError("Venue must be flat with no outstanding orders")
        if _stop_account(testnet)!=account or _testnet()!=testnet:
            raise ValueError("Account changed")
        with get_db_immediate(timeout_seconds=1) as conn:
            halt_at,rows=snapshot(conn)
            if (halt_at,rows)!=before or time.monotonic()-started>10 or _stop_account(testnet)!=account:
                raise ValueError("Account, halt or ledger changed, or stale venue evidence")
            daemon=kv(conn,"daemon_state")
            px=fresh_prices(daemon).get(c)
            if not px or time.time()-float(daemon["last_tick_ts"])>30:
                raise ValueError("Fresh independent mark unavailable")
            longs=[r for r in rows if r["side"]>0]
            shorts=[r for r in rows if r["side"]<0]
            pairs=[]
            for lg in longs:
                qty=Decimal(str(lg["size"]))
                sh=next((r for r in shorts if Decimal(str(r["size"]))==qty),None)
                if not sh or qty%Decimal(str(step)) or qty<=0:
                    raise ValueError("No exact opposing whole-lot pair")
                pairs.append((lg,sh))
                shorts.remove(sh)
            if shorts or not pairs:
                raise ValueError("Cannot retire an unmatched remainder")
            now_iso=_iso()
            retired_ids: list[str]=[]
            for lg, sh in pairs:
                for leg in (lg, sh):
                    tid = leg["trade_id"]
                    row = conn.execute(
                        "SELECT entry_price, fill_entry_price, size, direction, signal_data FROM trades WHERE id = ? AND status = 'OPEN'",
                        (tid,),
                    ).fetchone()
                    if not row:
                        raise ValueError(f"Trade {tid} is no longer open.")
                    entry_px = float(row["fill_entry_price"])
                    qty = float(row["size"] or 0.0)
                    sign = 1.0 if str(row["direction"]).lower() == "long" else -1.0
                    pnl_usd = sign * (px - entry_px) * qty
                    notional = entry_px * qty
                    pnl_pct = (pnl_usd / notional * 100.0) if notional > 0 else 0.0
                    sd = json.loads(row["signal_data"] or "{}") if isinstance(row["signal_data"], str) else {}
                    sd["emergency_ledger_adjustment"] = True
                    sd["emergency_adjustment_reason"] = reason
                    sd["emergency_adjustment_actor"] = actor
                    sd["emergency_adjustment_at"] = now_iso
                    sd["emergency_adjustment_mark"] = px
                    sd["emergency_adjustment_counterparty"] = sh["trade_id"] if leg is lg else lg["trade_id"]
                    conn.execute(
                        """UPDATE trades
                           SET status = 'CLOSED', exit_price = ?, closed_at = ?,
                               pnl = ?, pnl_usd = ?, signal_data = ?
                           WHERE id = ?""",
                        (px, now_iso, pnl_pct, pnl_usd, json.dumps(sd), tid),
                    )
                    conn.execute("DELETE FROM portfolio_positions WHERE trade_id = ?", (tid,))
                    retired_ids.append(tid)
            write(conn,"forven:netting:adjustment:"+now_iso,{"trade_ids":retired_ids,"coin":c,"account":account,
              "halt_at":halt_at,"reason":reason,"actor":actor,"mark":px,"mark_at":daemon["last_tick_ts"],
              "venue_flat":True,"lot":step,"pairs":len(pairs)})

    return {
        "coin": c,
        "mark_price": px,
        "pairs_retired": len(pairs),
        "trade_ids": retired_ids,
        "net_unit_effect": 0.0,
        "net_cash_effect": 0.0,
        "reason": reason,
        "actor": actor,
        "at": now_iso,
    }
