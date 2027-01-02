import hashlib
import json
import math
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import TYPE_CHECKING

from forven.config import get_execution_mode
from forven.control_plane.manual_reconcile import ReconcileScope
from forven.db import (
    _now,
    get_daily_pnl,
    get_daily_pnl_trades,
    get_db,
    get_open_trades,
    get_recent_trades,
    get_trade_ledger_page,
    get_trades_stats,
    kv_get,
    kv_read_scope,
    log_activity,
)
from forven.exchange import hyperliquid as hl
from forven.exchange.entry_guard import account_tag
from forven.exchange.risk import release, sync_from_trades
from forven.execution_results import parse_close_receipt
from forven.portfolio import maker_close
from forven.trade_accounting import report_totals
from forven.trade_payload import protection_ids
from forven.trade_state import (
    close_trade_record,
    is_local_only_paper_trade,
    mark_trade_pending_close_reconcile,
    parse_trade_signal_data,
    trade_reached_exchange,
)
from forven.util import sanitize_json_floats

if TYPE_CHECKING:
    from forven.api_models import ForceCloseTradeBody

log = logging.getLogger("forven.api")


def _normalize_trade_direction(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"short", "sell", "s"}:
        return "short"
    return "long"


def _parse_timestamp(value: object) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_optional_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except Exception:
            return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return float(raw)
    except Exception:
        return None


def _normalize_asset_key(value: object) -> str:
    raw = str(value or "").strip().upper()
    if not raw:
        return ""
    for sep in ("/", "-", "_"):
        if sep in raw:
            raw = raw.split(sep, 1)[0]
            break
    for suffix in ("PERP", "USDT", "USDC", "USD"):
        if raw.endswith(suffix) and len(raw) > len(suffix):
            raw = raw[: -len(suffix)]
            break
    return raw.strip()


def _coerce_iso_timestamp(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric <= 0:
            return None
        try:
            if numeric > 1_000_000_000_000:
                numeric = numeric / 1000.0
            return datetime.fromtimestamp(numeric, tz=timezone.utc).isoformat()
        except Exception:
            return None
    parsed = _parse_timestamp(value)
    if parsed is None:
        return None
    return parsed.isoformat()


def _resolve_exchange_testnet() -> bool:
    """Choose HyperLiquid network with the shared exchange helper."""

    def _truthy(value: object) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}

    mode = str(get_execution_mode() or "paper").strip().lower()
    default_testnet = mode not in {"live", "mainnet"}

    try:
        creds = hl._get_creds()
    except Exception:
        creds = None
    if isinstance(creds, dict):
        raw = creds.get("USE_TESTNET")
        if raw is not None and str(raw).strip():
            return _truthy(raw)

    try:
        settings = kv_get("forven:settings", {}) or {}
    except Exception:
        settings = {}
    if isinstance(settings, dict) and settings.get("hyperliquid_testnet") is not None:
        return _truthy(settings.get("hyperliquid_testnet"))

    return bool(default_testnet)


def current_account_scope() -> str | None:
    """Resolve the current public account fingerprint for API reads and reviews."""
    from forven.daemon import account_scope

    return account_scope(_resolve_exchange_testnet())


def _master_tag() -> str:
    try:
        return account_tag(hl._configured_main_wallet())
    except FileNotFoundError:
        return ""


def _extract_exchange_open_positions(testnet: bool = True, account_address: str | None = None) -> list[dict]:
    from forven.exchange.hyperliquid import get_positions

    owner = account_tag(account_address) if account_address else _master_tag()
    payload = get_positions(
        testnet=testnet, account_address=account_address,
        **({"expected_wallet": (testnet, owner)} if owner else {}),
    )
    if (not isinstance(payload, dict) or payload.get("error") or payload.get("degraded")
            or not isinstance(payload.get("positions"), list)):
        raise ValueError("The exchange position snapshot is incomplete.")
    positions = payload["positions"]
    normalized_positions: list[dict] = []
    for raw_position in positions:
        position = raw_position.get("position", raw_position) if isinstance(raw_position, dict) else {}
        coin = _normalize_asset_key(position.get("coin") or position.get("asset"))
        raw_size = position.get("szi") if position.get("szi") is not None else position.get("size")
        signed_size = _coerce_optional_float(raw_size)
        if not coin or isinstance(raw_size, bool) or signed_size is None or not math.isfinite(signed_size):
            raise ValueError("The exchange supplied an invalid position. Wait for reconciliation.")
        if signed_size == 0:
            continue
        direction = "long" if signed_size > 0 else "short"
        abs_size = abs(signed_size)

        leverage = position.get("leverage")
        if isinstance(leverage, dict):
            leverage = leverage.get("value")

        position_value = _coerce_optional_float(position.get("positionValue") or position.get("notional"))
        mark_price = None
        if position_value is not None and abs_size > 0:
            mark_price = abs(position_value) / abs_size

        return_on_equity = _coerce_optional_float(
            position.get("returnOnEquity") or position.get("return_on_equity") or position.get("roe")
        )
        return_on_equity_pct = None
        if return_on_equity is not None:
            return_on_equity_pct = return_on_equity * 100 if abs(return_on_equity) <= 1 else return_on_equity

        margin_used = _coerce_optional_float(position.get("marginUsed") or position.get("margin_used"))
        liquidation_price = _coerce_optional_float(
            position.get("liquidationPx") or position.get("liquidationPrice") or position.get("liqPx")
        )

        opened_at = (
            _coerce_iso_timestamp(position.get("openedAt"))
            or _coerce_iso_timestamp(position.get("openTime"))
            or _coerce_iso_timestamp(position.get("timestamp"))
            or _coerce_iso_timestamp(position.get("time"))
        )

        normalized_positions.append(
            {
                "asset": coin,
                "asset_key": coin,
                "direction": direction,
                "size": abs_size,
                "entry_price": _coerce_optional_float(
                    position.get("entryPx") or position.get("entryPrice") or position.get("avgEntryPx")
                ),
                "leverage": _coerce_optional_float(leverage),
                "mark_price": mark_price,
                "position_value": position_value,
                "pnl_usd": _coerce_optional_float(
                    position.get("unrealizedPnl") or position.get("unrealized_pnl") or position.get("pnl")
                ),
                "pnl_pct": return_on_equity_pct,
                "margin_used": margin_used,
                "liquidation_price": liquidation_price,
                "opened_at": opened_at,
            }
        )
    # A malformed optional mark or return must not turn an otherwise
    # attributable position into an unrenderable 500 response.
    return sanitize_json_floats(normalized_positions)


def _active_wallet_routes() -> dict[str, str | None]:
    """Resolve named wallets even with direction books disabled. A read failure is not a flat account."""
    from forven.exchange import books

    settings = kv_get("forven:settings", {})
    if not isinstance(settings, dict):
        raise ValueError("Wallet routing is unavailable.")
    routes: dict[str, str | None] = {"main": None}
    routes.update(books.active_book_addresses(settings))
    routes.update(books.named_wallets(settings))
    return routes


def _wallet_key(row: dict, routes: dict[str, str | None]) -> str | None:
    """Collapse aliases on the same account without merging unrelated wallets."""
    label = str(row.get("book") or "main").strip().lower()
    if label not in routes:
        return None
    address = str(routes[label] or "").lower()
    return next(name for name, other in routes.items() if str(other or "").lower() == address)


@dataclass(frozen=True, slots=True)
class _WalletSnapshot:
    testnet: bool
    routes: dict[str, str | None]
    scope: str | None
    master: str

    @classmethod
    def capture(cls) -> "_WalletSnapshot":
        routes = _active_wallet_routes()
        scope = current_account_scope()
        master = _master_tag()
        if master and not scope:
            raise ValueError("Cannot confirm the configured wallet. Refresh positions.")
        return cls(_resolve_exchange_testnet(), routes, scope, master)

    def binding(self, address: str | None) -> dict:
        owner = account_tag(address) if address else self.master
        return {"expected_wallet": (self.testnet, owner)} if owner else {}

    def is_current(self) -> bool:
        try:
            return self == self.capture()
        except Exception:
            return False

    def stamp(self, book: str) -> str:
        """Bind a close control to both the master and the selected sub-account."""
        address = str(self.routes[book] or "").strip().lower()
        if not self.scope and not address:
            return ""
        return hashlib.sha256(f"{self.scope or ''}:{address}".encode()).hexdigest()[:20]


@contextmanager
def manual_reconciliation() -> Iterator[ReconcileScope]:
    """Capture one authenticated account route for CLI and API reconciliation."""
    from fastapi import HTTPException
    from filelock import FileLock, Timeout

    from forven import config, daemon
    from forven.db import ensure_db_initialized
    from forven.sim.clock import is_sim_active

    ensure_db_initialized()
    lock = FileLock(config.FORVEN_HOME / ".manual-reconcile.lock", timeout=0, mode=0o600)
    try:
        lock.acquire()
    except Timeout as exc:
        raise HTTPException(409, "Reconciliation is already running. Wait and refresh Live Trades.") from exc
    try:
        try:
            wallet = _WalletSnapshot.capture()
            state = kv_get("daemon_state", {})
            if (
                is_sim_active() or not wallet.scope or not isinstance(state, dict)
                or not daemon._exchange_credentials_status()[0]
                or wallet.testnet is not hl.resolve_configured_testnet()
                or wallet.testnet is not daemon._get_testnet()
            ):
                raise ValueError("Cannot establish one exchange account")
        except Exception as exc:
            raise HTTPException(
                503, "Could not verify the exchange wallet and network. Check Hyperliquid in Settings "
                "and review open orders in Live Trades before retrying.",
            ) from exc
        yield ReconcileScope.capture(wallet, state, held=daemon._recovery_route_in_use(state))
    finally:
        lock.release()


def _extract_all_book_exchange_positions(testnet: bool = True) -> list[dict]:
    """Collect a complete snapshot. One failed wallet makes absence unprovable."""
    routes = _active_wallet_routes()
    merged: list[dict] = []
    for label, address in routes.items():
        if _wallet_key({"book": label}, routes) != label:
            continue
        account = {"account_address": address} if address else {}
        positions = _extract_exchange_open_positions(testnet=testnet, **account)
        merged.extend({**position, "book": label} for position in positions)
    return merged


def _build_deployed_strategy_map() -> dict[str, dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, display_id, name, symbol, updated_at, stage, status "
            "FROM strategies "
            "WHERE LOWER(COALESCE(stage, status, '')) IN ('live_graduated', 'deployed') "
            "ORDER BY updated_at DESC"
        ).fetchall()

    mapping: dict[str, dict] = {}
    for row in rows:
        raw = dict(row)
        asset_key = _normalize_asset_key(raw.get("symbol"))
        if not asset_key:
            continue
        if asset_key not in mapping:
            mapping[asset_key] = raw
    return mapping


def _append_exchange_only_positions(
    trades: list[dict], exchange_positions: list[dict], *, wallet: _WalletSnapshot,
) -> list[dict]:
    routes = wallet.routes
    existing_keys = {
        (_wallet_key(trade, routes), _normalize_asset_key(trade.get("asset")),
         _normalize_trade_direction(trade.get("direction")))
        for trade in trades if not is_local_only_paper_trade(trade)
    }
    deployed_by_asset = _build_deployed_strategy_map()
    network = "testnet" if wallet.testnet else "mainnet"
    synthetic_rows: list[dict] = []

    for position in exchange_positions:
        asset_key = _normalize_asset_key(position.get("asset_key") or position.get("asset"))
        direction = _normalize_trade_direction(position.get("direction"))
        if not asset_key:
            continue
        book = _wallet_key(position, routes)
        key = (book, asset_key, direction)
        if not book or key in existing_keys:
            continue
        existing_keys.add(key)
        trade_id = f"hl:{network}:{asset_key}:{direction}"
        stamp = wallet.stamp(book)
        if stamp:
            trade_id += f":{book}:{stamp}"
        strategy_label = ""
        strategy_id = ""
        deployed = deployed_by_asset.get(asset_key)
        if deployed:
            strategy_id = str(deployed.get("id") or "").strip()
            strategy_label = str(deployed.get("display_id") or "").strip() or strategy_id

        if not strategy_label:
            strategy_label = f"{asset_key}-{network}"
        if not strategy_id:
            strategy_id = strategy_label

        synthetic_rows.append(
            {
                "id": trade_id,
                "book": book,
                "execution_type": "live",
                "strategy": strategy_label,
                "strategy_id": strategy_id,
                "asset": asset_key,
                "direction": direction,
                "entry_price": position.get("entry_price"),
                "exit_price": None,
                "size": position.get("size"),
                "risk_pct": None,
                "leverage": position.get("leverage") or 1.0,
                "pnl_pct": position.get("pnl_pct"),
                "pnl_usd": position.get("pnl_usd"),
                "status": "OPEN",
                "signal_data": {
                    "source": "exchange_sync",
                    "exchange": "hyperliquid",
                    "network": network,
                    "mark_price": position.get("mark_price"),
                    "position_value": position.get("position_value"),
                    "margin_used": position.get("margin_used"),
                    "liquidation_price": position.get("liquidation_price"),
                    "return_on_equity_pct": position.get("pnl_pct"),
                },
                "opened_at": position.get("opened_at"),
                "closed_at": None,
                "source": "exchange",
            }
        )

    if not synthetic_rows:
        return trades
    return trades + synthetic_rows


def _resolve_session_current_price(price_map: dict, symbol: str) -> float | None:
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_symbol:
        return None

    candidates = [normalized_symbol]
    if "/" in normalized_symbol:
        base = normalized_symbol.split("/", 1)[0]
        candidates.append(base)
    else:
        base = _normalize_asset_key(normalized_symbol)
        if base and base not in candidates:
            candidates.append(base)

    for key in candidates:
        if key in price_map:
            value = _coerce_optional_float(price_map.get(key))
            if value is not None:
                return value
    return None


def _stale_cleanup_allowed(
    wallet: _WalletSnapshot | None, conn: sqlite3.Connection, trade: dict,
) -> bool:
    """A newly selected wallet cannot prove an existing position has closed."""
    from forven.portfolio.confirmation import unresolved

    tid = trade["id"]
    try:
        with kv_read_scope(connection=conn):
            strict = conn.execute(
                "SELECT 1 FROM portfolio_strict_preflights WHERE trade_id=?", (tid,),
            ).fetchone()
            if wallet is None:
                return not strict
            book = _wallet_key(trade, wallet.routes)
            if not book or not wallet.is_current() or (strict and unresolved(trade)):
                return False
            address = wallet.routes[book]
            owner = account_tag(address) if address else wallet.master
            maker_close.require_entry_owner(
                conn, tid, owner, testnet=wallet.testnet, scope_lookup=lambda _: wallet.scope,
            )
            data = _parse_trade_signal_data(trade)
            if data.get("netting_account") or data.get("netting") or maker_close.emergency_pending(data):
                return False  # Only the netting or emergency reconciler can attribute this lot.
            return True
    except (TypeError, ValueError, KeyError, sqlite3.Error):
        return False


def _close_stale_open_trades(
    trade_ids: list[str],
    reason: str,
    price_map: dict | None = None,
    *,
    cancel_reduce_only: bool = True,
    verified_wallet: _WalletSnapshot | None = None,
    observed_trades: list[dict] | None = None,
) -> None:
    # M3: ``cancel_reduce_only`` controls whether the closed trade's reduce-only
    # protective stop is cancelled on the exchange. The exchange-VERIFIED-missing
    # path (read_open_trades) confirms the position is gone before calling, so it
    # keeps the default True. The unfilled-cleanup path passes False: a trade with
    # no recorded fill may STILL be a genuinely-live crash-after-fill position
    # (entry + stop placed atomically, fill written only afterwards), so its stop
    # must never be stripped without exchange confirmation.
    normalized_ids = [str(trade_id).strip() for trade_id in trade_ids if str(trade_id).strip()]
    if not normalized_ids:
        return

    resolved_price_map = price_map if isinstance(price_map, dict) else {}
    closed_at = _now()
    requested = set(normalized_ids)
    if observed_trades is None:
        observed_trades = get_open_trades()
    rows = [row for row in observed_trades if row.get("id") in requested]

    closed_ids: list[str] = []
    incomplete_ids: list[str] = []
    cancelled_reduce_only_orders: list[dict[str, object]] = []
    for row in rows:
        trade = dict(row)
        trade_id = str(trade.get("id") or "").strip()
        if not trade_id:
            continue
        signal_data = _parse_trade_signal_data(trade)
        if _trade_pending_open_reconcile(trade):
            continue  # An unrelated position cannot establish that this order never filled.
        if not cancel_reduce_only and (
            trade.get("fill_entry_price") or trade_reached_exchange(trade) or _trade_pending_close_reconcile(trade)
        ):
            continue
        close_reason = (
            "pending_close_reconcile_confirmed"
            if bool(signal_data.get("pending_close_reconcile"))
            else "stale_missing_on_exchange"
        )
        if verified_wallet and not verified_wallet.is_current():
            break
        exit_price = _resolve_session_current_price(resolved_price_map, str(trade.get("asset") or ""))
        closed = close_trade_record(
            trade_id,
            signal_exit_price=exit_price,
            exit_price=exit_price,
            close_reason=close_reason,
            close_price_source="stale_price_map" if exit_price is not None else "missing_price",
            closed_at=closed_at,
            reconcile_guard=partial(_stale_cleanup_allowed, verified_wallet),
            expected_open_fields={key: trade.get(key) for key in (
                "id", "book", "asset", "direction", "execution_type", "opened_at",
                "size", "entry_price", "fill_entry_price", "fill_exit_price", "signal_data",
                "strategy_id", "strategy", "source", "leverage",
            )},
        )
        if not closed or not closed.get("updated"):
            continue
        release(trade_id)
        if cancel_reduce_only:
            try:
                owned = set(protection_ids(trade))
                if owned and verified_wallet and verified_wallet.is_current():
                    book = _wallet_key(trade, verified_wallet.routes)
                    retired, warning = _cancel_reduce_only_orders_for_asset(
                        str(trade.get("asset") or "").strip().upper(),
                        testnet=verified_wallet.testnet,
                        vault_address=verified_wallet.routes[book],
                        only_oids=owned, wallet=verified_wallet,
                    )
                    cancelled_reduce_only_orders.extend(retired)
                    if warning:
                        log.warning("Trade %s: %s", trade_id, warning)
            except Exception as exc:
                log.warning("Could not verify protective order cleanup for %s (%s)", trade_id, type(exc).__name__)
        closed_ids.append(trade_id)
        if closed.get("close_incomplete"):
            incomplete_ids.append(trade_id)

    log_activity(
        "warning",
        "api",
        reason,
        {
            "trade_ids": closed_ids,
            "closed_at": closed_at,
            "price_source_count": len(resolved_price_map),
            "incomplete_trade_ids": incomplete_ids,
            "cancelled_reduce_only_order_ids": [item.get("oid") for item in cancelled_reduce_only_orders],
        },
    )


def _pending_execution_trade_ids() -> set[str]:
    pending: set[str] = set()
    with get_db() as conn:
        rows = conn.execute(
            # Retiring a worker is not evidence that its venue order failed.
            # Retain the original protection until the trade is reconciled.
            """SELECT input_data FROM agent_tasks t
               WHERE agent_id='execution-trader' AND LOWER(TRIM(type))='execution'
                 AND (status IN ('pending','running','interrupted','paused_manual','queued') OR
                      (status IN ('cancelled','failed') AND EXISTS (
                         SELECT 1 FROM task_audit_log a WHERE a.task_id = printf('T%05d', t.id)
                           AND a.agent_id=t.agent_id AND (
                               (t.status='cancelled' AND a.tool_name='retire_agent_task') OR
                               (t.status='failed' AND a.tool_name='execution_recovery_pending')
                           )
                      )))"""
        ).fetchall()
    for row in rows:
        payload = row["input_data"] if isinstance(row, dict) else row[0]
        if isinstance(payload, str):
            try:
                payload = json.loads(payload) if payload else {}
            except Exception:
                payload = {}
        if not isinstance(payload, dict):
            continue
        trade_id = str(payload.get("trade_id") or "").strip()
        if trade_id:
            pending.add(trade_id)
    return pending


def _parse_trade_signal_data(trade: dict) -> dict:
    return parse_trade_signal_data(trade.get("signal_data"))


def _trade_pending_open_reconcile(trade: dict) -> bool:
    signal_data = _parse_trade_signal_data(trade)
    # A crash may happen after reserving the row but before the separate
    # pending flag is recorded. A missing fill in that interval proves nothing.
    return bool(
        signal_data.get("pending_open_reconcile")
        or signal_data.get("fill_persistence_failed")
        or (str(trade.get("execution_type") or "live").lower() == "live"
            and signal_data.get("entry_finalization_state") in ("order_pending", "reconcile_required"))
    )


def _trade_pending_close_reconcile(trade: dict) -> bool:
    signal_data = _parse_trade_signal_data(trade)
    return bool(signal_data.get("pending_close_reconcile"))


def _ensure_recovered_trade_risk_rows(open_trades: list[dict]) -> list[dict]:
    recovered_trade_ids = [
        str(trade.get("id") or "").strip()
        for trade in open_trades
        if isinstance(trade, dict) and str(trade.get("source") or "").strip() == "exchange_recovered"
    ]
    recovered_trade_ids = [trade_id for trade_id in recovered_trade_ids if trade_id]
    if not recovered_trade_ids:
        return open_trades

    placeholders = ", ".join("?" for _ in recovered_trade_ids)
    with get_db() as conn:
        existing_rows = conn.execute(
            f"SELECT trade_id FROM portfolio_positions WHERE trade_id IN ({placeholders})",
            tuple(recovered_trade_ids),
        ).fetchall()
    existing_trade_ids = {str(row["trade_id"] if isinstance(row, dict) else row[0]).strip() for row in existing_rows}
    missing_trade_ids = [trade_id for trade_id in recovered_trade_ids if trade_id not in existing_trade_ids]
    if not missing_trade_ids:
        return open_trades

    sync_from_trades()
    return get_open_trades()


def _cleanup_stale_unfilled_open_trades(
    open_trades: list[dict],
    stale_grace_seconds: int,
    price_map: dict | None = None,
) -> list[dict]:
    """Auto-close OPEN trades that never received an execution fill."""
    if not open_trades:
        return []

    pending_execution_ids = _pending_execution_trade_ids()
    now_utc = datetime.now(timezone.utc)
    grace_window = timedelta(seconds=max(int(stale_grace_seconds), 0))
    stale_trade_ids: list[str] = []

    for trade in open_trades:
        trade_id = str(trade.get("id") or "").strip()
        if not trade_id or trade_id in pending_execution_ids:
            continue
        if _trade_pending_open_reconcile(trade) or trade_reached_exchange(trade):
            continue
        if _trade_pending_close_reconcile(trade):
            continue
        if is_local_only_paper_trade(trade):
            # Local-only paper trades fill instantly at the signal price by
            # definition — there is no exchange order whose fill could be
            # outstanding. Closing one here at a later cached price would
            # fabricate the outcome (Lead-1 class).
            continue
        fill_entry = _coerce_optional_float(trade.get("fill_entry_price"))
        if fill_entry is not None and fill_entry > 0:
            continue
        opened_at = _parse_timestamp(trade.get("opened_at"))
        if opened_at is not None and now_utc - opened_at <= grace_window:
            continue
        stale_trade_ids.append(trade_id)

    if stale_trade_ids:
        # M3: never strip a reduce-only protective stop from this path — a
        # no-fill-recorded trade can be a genuinely-live crash-after-fill
        # position. Only the exchange-verified-missing path (and the reconciler)
        # cancel stops, after confirming the position is gone.
        _close_stale_open_trades(
            stale_trade_ids,
            "Auto-closed stale OPEN trades with no execution fill recorded",
            price_map=price_map,
            cancel_reduce_only=False, observed_trades=open_trades,
        )
        return get_open_trades()

    return open_trades


def _resolve_open_trade_exchange_verification_mode(
    verify_exchange: bool | None,
    open_trades: list[dict] | None = None,
    daemon_state: dict | None = None,
) -> bool:
    if isinstance(verify_exchange, bool):
        return verify_exchange
    state = daemon_state if isinstance(daemon_state, dict) else {}
    if bool(state.get("recovery_active")):
        return True
    if int(state.get("reconciliation_issues", 0) or 0) > 0:
        return True
    recovery_status = str(state.get("recovery_status") or "").strip().lower()
    if recovery_status in {"blocked", "error", "checking"}:
        return True
    if open_trades:
        for trade in open_trades:
            if isinstance(trade, dict) and _trade_pending_open_reconcile(trade):
                return True
            if isinstance(trade, dict) and _trade_pending_close_reconcile(trade):
                return True
    mode = str(get_execution_mode() or "paper").strip().lower()
    return mode in {"live", "mainnet"}


def read_open_trades(verify_exchange: bool | None = None, stale_grace_seconds: int = 180) -> list[dict]:
    open_trades = get_open_trades()
    open_trades = _ensure_recovered_trade_risk_rows(open_trades)
    daemon_state = kv_get("daemon_state", {}) or {}
    raw_prices = daemon_state.get("last_prices", {})
    price_map = raw_prices if isinstance(raw_prices, dict) else {}
    open_trades = _cleanup_stale_unfilled_open_trades(
        open_trades,
        stale_grace_seconds=stale_grace_seconds,
        price_map=price_map,
    )

    should_verify_exchange = _resolve_open_trade_exchange_verification_mode(
        verify_exchange,
        open_trades=open_trades,
        daemon_state=daemon_state,
    )
    if not should_verify_exchange:
        return open_trades

    try:
        wallet = _WalletSnapshot.capture()
        routes = wallet.routes
        network = "testnet" if wallet.testnet else "mainnet"
        exchange_positions = _extract_all_book_exchange_positions(testnet=wallet.testnet)
        if not wallet.is_current():
            return open_trades
    except Exception as exc:
        log.warning("Open-trade verification unavailable (%s). Keeping local positions.", type(exc).__name__)
        return open_trades

    # An empty or unavailable account on this network is not evidence from a
    # different network. The authoritative reconciler can verify a flat book.
    open_exchange_positions = {
        (_wallet_key(pos, routes), str(pos.get("asset_key") or ""),
         _normalize_trade_direction(pos.get("direction")))
        for pos in exchange_positions
    }
    observed_books = {book for book, _, _ in open_exchange_positions if book is not None}
    # NETTING-1: with the shared-coins engine on, the exchange holds ONE net
    # position per coin for every strategy trading it. A long and a short on the
    # same coin net to nothing, and a trade against the net side never shows up,
    # so a per-trade (coin, direction) check would wrongly "close" real trades and
    # cancel the coin's reduce-only disaster stop. The engine compares books with
    # the exchange by net per coin itself (pausing the coin on a mismatch), so
    # live trades are left to it here.
    netting_on = _live_netting_active()

    now_utc = datetime.now(timezone.utc)
    grace_window = timedelta(seconds=max(int(stale_grace_seconds), 0))
    pending_execution_ids = _pending_execution_trade_ids()
    stale_trade_ids: list[str] = []
    verified_open_trades: list[dict] = []

    for trade in open_trades:
        trade_id = str(trade.get("id") or "").strip()
        asset = _normalize_asset_key(trade.get("asset"))
        direction = _normalize_trade_direction(trade.get("direction"))

        if not trade_id or not asset:
            verified_open_trades.append(trade)
            continue

        book = _wallet_key(trade, routes)
        if book not in observed_books or (book, asset, direction) in open_exchange_positions:
            verified_open_trades.append(trade)
            continue

        if trade_id in pending_execution_ids or _trade_pending_open_reconcile(trade):
            verified_open_trades.append(trade)
            continue

        if is_local_only_paper_trade(trade):
            # Lead-1: local-only paper trade — absent from the exchange by design,
            # not stale. Keep it open; never force-close at a testnet mid price.
            verified_open_trades.append(trade)
            continue

        if netting_on and book == "main":
            verified_open_trades.append(trade)
            continue

        if _trade_pending_close_reconcile(trade):
            stale_trade_ids.append(trade_id)
            continue

        opened_at = _parse_timestamp(trade.get("opened_at"))
        if opened_at is not None and now_utc - opened_at <= grace_window:
            verified_open_trades.append(trade)
            continue

        stale_trade_ids.append(trade_id)

    if stale_trade_ids:
        _close_stale_open_trades(
            stale_trade_ids,
            f"Auto-closed stale OPEN trades missing from HyperLiquid {network} positions",
            price_map=price_map, verified_wallet=wallet, observed_trades=open_trades,
        )
        # Keep positions whose current row no longer matches the earlier snapshot.
        verified_open_trades = get_open_trades()
        if not wallet.is_current():
            return verified_open_trades

    if netting_on:
        # A coin's net position belongs to the trades already open on it; only a
        # coin with no open trade at all is shown as exchange-only.
        held_assets = {
            _normalize_asset_key(trade.get("asset")) for trade in verified_open_trades
            if _wallet_key(trade, routes) == "main" and not is_local_only_paper_trade(trade)
        }
        exchange_positions = [
            pos for pos in exchange_positions
            if _wallet_key(pos, routes) != "main"
            or _normalize_asset_key(pos.get("asset_key") or pos.get("asset")) not in held_assets
        ]
    return _append_exchange_only_positions(verified_open_trades, exchange_positions, wallet=wallet)


def _live_netting_active() -> bool:
    try:
        from forven import live_netting

        return bool(live_netting.active_for(None))
    except Exception:  # leave master positions for exchange-authoritative reconciliation
        return True


def read_recent_trades(limit: int = 20):
    return get_recent_trades(limit=limit)


def _normalize_trade_filters(
    status: str | None,
    asset: str | None,
    strategy: str | None,
    direction: str | None,
    execution_type: str | None,
    opened_from: str | None,
    opened_to: str | None,
    search: str | None,
) -> dict:
    """Coerce raw ledger query params into the canonical filter kwargs shared by the
    list / count / stats DB helpers (so the blotter table and its stat bar stay in
    lockstep)."""
    def _clean(v: str | None) -> str | None:
        s = str(v).strip() if v is not None else ""
        return s or None

    return {
        "status": (_clean(status) or "").upper() or None,
        "asset": (_clean(asset) or "").upper() or None,
        "strategy": _clean(strategy),
        "direction": (_clean(direction) or "").lower() or None,
        "execution_type": (_clean(execution_type) or "").lower() or None,
        "opened_from": _clean(opened_from),
        "opened_to": _clean(opened_to),
        "search": _clean(search),
    }


def read_all_trades(
    status: str | None = None,
    limit: int = 200,
    offset: int = 0,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
    opened_from: str | None = None,
    opened_to: str | None = None,
    search: str | None = None,
    sort: str | None = None,
    sort_dir: str | None = None,
) -> dict:
    """Full trade ledger (all statuses) with filtering, whitelisted sort + pagination.

    Returns the page of trades plus the filtered total so the blotter can show
    "showing N of TOTAL" and page through the whole history — not just open/recent.
    """
    safe_limit = max(1, min(int(limit or 200), 1000))
    safe_offset = max(0, int(offset or 0))
    filters = _normalize_trade_filters(
        status, asset, strategy, direction, execution_type, opened_from, opened_to, search
    )
    sort_dir_norm = "asc" if str(sort_dir or "").strip().lower() == "asc" else "desc"
    trades, total = get_trade_ledger_page(
        filters, limit=safe_limit, offset=safe_offset, sort=sort, sort_dir=sort_dir_norm,
    )
    return {
        "trades": trades,
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
        "status": filters["status"],
        "sort": str(sort or "opened_at").strip().lower() or "opened_at",
        "sort_dir": sort_dir_norm,
    }


def read_trades_stats(
    status: str | None = None,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
    opened_from: str | None = None,
    opened_to: str | None = None,
    search: str | None = None,
) -> dict:
    """Aggregate stats for the blotter stat bar over the FULL filtered ledger (same
    filters as read_all_trades, so the bar matches the table the operator is viewing).
    """
    filters = _normalize_trade_filters(
        status, asset, strategy, direction, execution_type, opened_from, opened_to, search
    )
    return get_trades_stats(**filters)


def _parse_month_bounds(month: str | None) -> tuple[str, str, str]:
    """Return (YYYY-MM, start_iso_utc, next_month_start_iso_utc)."""
    raw = str(month or "").strip()
    if not raw:
        now = datetime.now(timezone.utc)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    else:
        try:
            parsed = datetime.strptime(raw, "%Y-%m")
        except ValueError as exc:
            raise ValueError("month must be formatted as YYYY-MM") from exc
        start = datetime(parsed.year, parsed.month, 1, tzinfo=timezone.utc)
    if start.month == 12:
        end = datetime(start.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(start.year, start.month + 1, 1, tzinfo=timezone.utc)
    return start.strftime("%Y-%m"), start.isoformat(), end.isoformat()


def _parse_day_bounds(date_str: str) -> tuple[str, str, str]:
    """Return (YYYY-MM-DD, start_iso_utc, next_day_start_iso_utc)."""
    raw = str(date_str or "").strip()
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("date must be formatted as YYYY-MM-DD") from exc
    start = datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    return start.strftime("%Y-%m-%d"), start.isoformat(), end.isoformat()


def read_daily_pnl(
    month: str | None = None,
    *,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
) -> dict:
    """Realized net/gross P&L per UTC day for one calendar month plus month summary."""
    month_label, start_iso, end_iso = _parse_month_bounds(month)
    filters = _normalize_trade_filters(
        "CLOSED", asset, strategy, direction, execution_type, None, None, None
    )
    rows = get_daily_pnl(
        start_iso,
        end_iso,
        asset=filters["asset"],
        strategy=filters["strategy"],
        direction=filters["direction"],
        execution_type=filters["execution_type"],
    )
    days: list[dict] = []
    measured_count = 0
    measured_amounts: list[float] = []
    total_gross: float | None = 0.0
    total_trades = 0
    total_wins = 0
    total_losses = 0
    total_breakeven = 0
    green_days = 0
    red_days = 0
    flat_days = 0
    best_day: dict | None = None
    worst_day: dict | None = None
    max_abs_day_pnl = 0.0

    for row in rows:
        net = _coerce_optional_float(row.get("net_pnl"))
        gross = _coerce_optional_float(row.get("gross_pnl"))
        trades = int(row.get("trades") or 0)
        wins = int(row.get("wins") or 0)
        losses = int(row.get("losses") or 0)
        breakeven = int(row.get("breakeven") or 0)
        best = _coerce_optional_float(row.get("best"))
        worst = _coerce_optional_float(row.get("worst"))
        coverage = report_totals(trades, row["measured_count"], row["measured_net_pnl_usd"], digits=4)
        entry = {
            "date": str(row["day"]),
            "net_pnl": coverage.pop("net_pnl_usd"),
            **coverage,
            "gross_pnl": round(gross, 4) if gross is not None else None,
            "trades": trades,
            "wins": wins,
            "losses": losses,
            "breakeven": breakeven,
            "best": round(best, 4) if best is not None else None,
            "worst": round(worst, 4) if worst is not None else None,
        }
        days.append(entry)
        measured_count += row["measured_count"]
        if row["measured_net_pnl_usd"] is not None:
            measured_amounts.append(row["measured_net_pnl_usd"])
        total_gross = total_gross + gross if total_gross is not None and gross is not None else None
        total_trades += trades
        total_wins += wins
        total_losses += losses
        total_breakeven += breakeven
        if net is None:
            continue
        if net > 0:
            green_days += 1
        elif net < 0:
            red_days += 1
        else:
            flat_days += 1
        if abs(net) > max_abs_day_pnl:
            max_abs_day_pnl = abs(net)
        if best_day is None or net > best_day["net_pnl"]:
            best_day = {"date": entry["date"], "net_pnl": net, "trades": trades}
        if worst_day is None or net < worst_day["net_pnl"]:
            worst_day = {"date": entry["date"], "net_pnl": net, "trades": trades}

    for day in (best_day, worst_day):
        if day is not None:
            day["net_pnl"] = round(day["net_pnl"], 4)
    coverage = report_totals(total_trades, measured_count, math.fsum(measured_amounts), digits=4)
    return sanitize_json_floats({
        "month": month_label,
        "timezone": "UTC",
        "days": days,
        "summary": {
            "net_pnl": coverage.pop("net_pnl_usd"),
            **coverage,
            "gross_pnl": round(total_gross, 4) if total_gross is not None else None,
            "trades": total_trades,
            "wins": total_wins,
            "losses": total_losses,
            "breakeven": total_breakeven,
            "trading_days": len(days),
            "green_days": green_days,
            "red_days": red_days,
            "flat_days": flat_days,
            "best_day": best_day,
            "worst_day": worst_day,
            "max_abs_day_pnl": round(max_abs_day_pnl, 4),
        },
    })


def read_daily_pnl_trades(
    date: str,
    *,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
    limit: int = 200,
) -> dict:
    """Closed trades for a single UTC calendar day, newest first, with net P&L."""
    day_label, start_iso, end_iso = _parse_day_bounds(date)
    filters = _normalize_trade_filters(
        "CLOSED", asset, strategy, direction, execution_type, None, None, None
    )
    rows, total = get_daily_pnl_trades(
        start_iso,
        end_iso,
        asset=filters["asset"],
        strategy=filters["strategy"],
        direction=filters["direction"],
        execution_type=filters["execution_type"],
        limit=limit,
    )
    trades: list[dict] = []
    for row in rows:
        sd = parse_trade_signal_data(row.get("signal_data"))
        gross = _coerce_optional_float(row.get("gross_pnl_usd"))
        net = _coerce_optional_float(row.get("net_pnl_usd"))
        entry_px = _coerce_optional_float(row.get("fill_entry_price"))
        if entry_px is None:
            entry_px = _coerce_optional_float(row.get("entry_price"))
        exit_px = _coerce_optional_float(row.get("fill_exit_price"))
        if exit_px is None:
            exit_px = _coerce_optional_float(row.get("exit_price"))
        trades.append({
            "id": row["id"],
            "display_id": row.get("display_id"),
            "strategy_id": row.get("strategy_id") or row.get("strategy"),
            "strategy": row.get("strategy"),
            "strategy_name": row.get("strategy_name"),
            "asset": row.get("asset") or row.get("symbol"),
            "direction": row.get("direction"),
            "status": str(row.get("status") or "").upper(),
            "execution_type": row.get("execution_type"),
            "size": _coerce_optional_float(row.get("size")),
            "leverage": _coerce_optional_float(row.get("leverage")),
            "entry_price": entry_px,
            "exit_price": exit_px,
            "opened_at": row.get("opened_at"),
            "closed_at": row.get("closed_at"),
            "gross_pnl_usd": round(gross, 4) if gross is not None else None,
            "net_pnl_usd": round(net, 4) if net is not None else None,
            "measurement_status": row["measurement_status"],
            "fees_usd": _coerce_optional_float(row.get("fees_usd")),
            "funding_usd": _coerce_optional_float(row.get("funding_usd")),
            "close_reason": sd.get("close_reason") if isinstance(sd, dict) else None,
        })
    return sanitize_json_floats({
        "date": day_label,
        "timezone": "UTC",
        "trades": trades,
        "total": total,
    })


def _resolve_live_timeframe(strategy_id: str) -> str | None:
    """Best-effort timeframe for a live strategy: prefer an open trade's stored
    timeframe (the candle window it actually trades), else the strategy row."""
    sid = str(strategy_id or "").strip()
    if not sid:
        return None
    try:
        for trade in get_open_trades():
            if str(trade.get("strategy_id") or "").strip() == sid:
                tf = str(trade.get("timeframe") or "").strip()
                if tf:
                    return tf
    except Exception:
        pass
    try:
        with get_db() as conn:
            row = conn.execute("SELECT timeframe FROM strategies WHERE id = ?", (sid,)).fetchone()
        if row and str(row["timeframe"] or "").strip():
            return str(row["timeframe"]).strip()
    except Exception:
        pass
    return None


def read_live_indicators(strategy_id: str, timeframe: str | None = None, limit: int = 500) -> dict:
    """Indicator series + display config for a LIVE/deployed strategy's chart.

    Mirrors the paper-trading indicators endpoint. Paper "sessions" are a compat
    facade over the strategies table and the indicator engine is keyed on
    (strategy, params, symbol, timeframe) — so a deployed/live strategy resolves
    through the very same path. We delegate to the paper domain so the live chart
    gets a byte-identical SessionIndicatorsResponse shape.
    """
    from fastapi import HTTPException

    from forven.api_domains import paper as paper_domain

    sid = str(strategy_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="strategy_id is required")
    tf = (str(timeframe).strip() if timeframe else None) or _resolve_live_timeframe(sid)
    return paper_domain.get_paper_session_indicators(sid, indicators=None, limit=limit, timeframe=tf)


def read_live_markers(strategy_id: str, limit: int = 500, include_generated: bool = False) -> dict:
    """Entry/exit/blocked chart markers for a LIVE/deployed strategy.

    Delegates to the paper marker builder (reads scanner_signal_results + the
    strategy's trades/positions), which already serves deployed strategies.
    """
    from fastapi import HTTPException

    from forven.api_domains import paper as paper_domain

    sid = str(strategy_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="strategy_id is required")
    return paper_domain.get_paper_session_markers(sid, limit=limit, include_generated=include_generated)


def read_live_signals(strategy_id: str) -> dict:
    """Runtime indicators + pending ('approaching') signals for a live strategy.

    Mirrors the paper session snapshot: built from the last scan's signal output
    for this strategy via the same paper-domain helpers, so the live Signals panel
    matches paper's exactly.
    """
    from fastapi import HTTPException

    from forven.api_domains import paper as paper_domain

    sid = str(strategy_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="strategy_id is required")

    strat_row: dict = {"id": sid}
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT id, display_id, name FROM strategies WHERE id = ?", (sid,)
            ).fetchone()
        if row:
            strat_row = dict(row)
    except Exception:
        pass

    scanner_state = kv_get("scanner_state", {}) or {}
    signals = scanner_state.get("signals", {}) if isinstance(scanner_state, dict) else {}
    last_scan = str(scanner_state.get("last_scan") or _now()) if isinstance(scanner_state, dict) else _now()

    snapshot = paper_domain._scanner_strategy_payload(strat_row, signals)
    indicators, pending_signals, last_signal = paper_domain._build_session_runtime_fields(snapshot, last_scan)
    return {
        "strategy_id": sid,
        "indicators": indicators,
        "pending_signals": pending_signals,
        "last_signal": last_signal,
        "last_scan": last_scan,
    }


def mark_trade_failed(trade_id: str, body) -> dict:
    """Operator action: terminate an UNFILLED OPEN trade (a phantom whose exchange
    open never filled) — mark it FAILED and release its risk slot.

    Refuses a trade that actually holds a position (``fill_entry_price`` set): those
    must go through force-close, which sends a real reduce-only order. Idempotent via
    the underlying scanner helper.
    """
    tid = str(trade_id or "").strip()
    if not tid:
        return {"ok": False, "error": "trade_id is required"}
    with get_db() as conn:
        row = conn.execute(
            "SELECT status, fill_entry_price FROM trades WHERE id = ?", (tid,)
        ).fetchone()
    if not row:
        return {"ok": False, "error": "Trade not found"}
    status = str(row["status"] or "").strip().upper()
    if status != "OPEN":
        return {"ok": False, "error": f"Trade is {status or 'unknown'}, not OPEN — nothing to clear"}
    fill = _coerce_optional_float(row["fill_entry_price"])
    if fill is not None and fill > 0:
        return {"ok": False, "error": "Trade holds a filled position — use force-close, not mark-failed"}

    reason = str(getattr(body, "reason", "") or "").strip() or "Manually marked FAILED by operator"
    from forven.scanner import _fail_unfilled_open_trade

    _fail_unfilled_open_trade(tid, reason)
    # The scanner deliberately leaves protected or newly filled rows alone.
    # It also handles write and release failures internally. A return from
    # the helper alone cannot serve as the operator's receipt.
    with get_db() as conn:
        result = conn.execute(
            """SELECT t.status, t.failure_reason, t.fill_entry_price,
                      EXISTS(SELECT 1 FROM portfolio_positions p WHERE p.trade_id=t.id) AS reserved
               FROM trades t WHERE t.id=?""",
            (tid,),
        ).fetchone()
    if not result or result["status"] != "FAILED" or (_coerce_optional_float(result["fill_entry_price"]) or 0) > 0:
        return {"ok": False, "error": "Could not confirm the trade as FAILED. Refresh and reconcile the opening order."}
    if result["reserved"]:
        return {"ok": False, "error": "Trade marked FAILED, but the risk slot is still reserved. Review Risk."}
    return {"ok": True, "trade_id": tid, "status": "FAILED", "reason": result["failure_reason"]}


def _parse_exchange_backed_trade_id(trade_id: str) -> dict[str, str] | None:
    parts = [segment.strip() for segment in str(trade_id or "").split(":")]
    if len(parts) not in (4, 6) or parts[0].lower() != "hl":
        return None
    network, asset, direction = parts[1].lower(), _normalize_asset_key(parts[2]), parts[3].lower()
    if network not in {"testnet", "mainnet"} or not asset or asset != parts[2].upper():
        return None
    if direction not in {"long", "short"}:
        return None
    if len(parts) == 6 and (not parts[4] or not parts[5]):
        return None
    return {
        "network": network, "asset": asset, "direction": direction,
        "book": parts[4] if len(parts) == 6 else "main",
        "stamp": parts[5] if len(parts) == 6 else "",
    }


def _calculate_closed_trade_pnl(
    *,
    entry_price: float | None,
    exit_price: float | None,
    size: float | None,
    leverage: float | None,
    direction: str,
) -> tuple[float | None, float | None]:
    if entry_price is None or exit_price is None or size is None:
        return None, None
    if entry_price <= 0 or size <= 0:
        return None, None

    signed = -1.0 if _normalize_trade_direction(direction) == "short" else 1.0
    applied_leverage = float(leverage or 1.0)
    # size is contract UNITS (already leverage-embedded), so dollar P&L is just
    # price_move * units — multiplying by leverage again double-counts it.
    pnl_usd = (exit_price - entry_price) * float(size) * signed
    pnl_pct = ((exit_price - entry_price) / entry_price) * signed * applied_leverage
    return pnl_pct, pnl_usd


def _local_claims_position(wallet: _WalletSnapshot, book: str, asset: str) -> bool:
    return any(
        _wallet_key(trade, wallet.routes) == book and _normalize_asset_key(trade.get("asset")) == asset
        and not is_local_only_paper_trade(trade)
        for trade in get_open_trades()
    )


def _cancel_reduce_only_orders_for_asset(
    asset: str, *, testnet: bool, vault_address: str | None = None, only_oids: set[str] | None = None,
    wallet: _WalletSnapshot | None = None, exchange_only_book: str | None = None,
) -> tuple[list[dict], str | None]:
    from forven.exchange.hyperliquid import cancel_order, get_open_orders
    from forven.portfolio.protection import reduces_only

    results: list[dict] = []
    account = {"account_address": vault_address} if vault_address else {}
    route = {"vault_address": vault_address} if vault_address else {}
    if wallet:
        account.update(wallet.binding(vault_address))
        route.update(wallet.binding(vault_address))
    warning = None
    orders = get_open_orders(testnet=testnet, **account)
    if not isinstance(orders, list):
        return [], "Could not verify protective orders. Review the wallet before reopening this position."
    for order in orders:
        if not isinstance(order, dict):
            continue
        order_asset = _normalize_asset_key(order.get("coin") or order.get("asset"))
        if order_asset != asset:
            continue
        if not reduces_only(order):
            continue

        raw_oid = order.get("oid") or order.get("orderId") or order.get("order_id")
        if not str(raw_oid).isdecimal() or (only_oids is not None and str(raw_oid) not in only_oids):
            continue
        oid = int(raw_oid)
        # Fetching orders is a network round-trip. The account or local
        # ownership can change while waiting for that snapshot or a prior cancel.
        if wallet and (not wallet.is_current() or (
            exchange_only_book and _local_claims_position(wallet, exchange_only_book, asset)
        )):
            return results, "The wallet or position changed. Review protective orders on the original account."
        try:
            result = cancel_order(asset, oid, testnet=testnet, **route)
        except Exception:
            return results, "Cancellation was not confirmed. Review the wallet for remaining protective orders."
        if not (isinstance(result, dict) and not result.get("error") and (
            result.get("status") == "ok" or result.get("ok") is True or result.get("cancelled") is True
        )):
            warning = "Some cancellations were not confirmed. Review the wallet for remaining protective orders."
            continue
        results.append(
            {
                "asset": asset,
                "oid": oid,
                "result": result,
            }
        )
    return results, warning


def _close_rejected(
    trade_id: str, asset: str, direction: str, size: float, *, error: str, source: str
) -> dict[str, object]:
    """The venue refused / did not fill the close — the position is STILL OPEN.

    HL-CLOSE-1 caller side. ``close_position`` used to return a success-shaped
    payload carrying a fabricated ``close_price`` when a reduce-only IOC was
    rejected, so a caller checking only ``result["error"]`` booked a still-open
    position as closed at a price that never traded. It now fails closed, which
    means this branch is reached by a real "we are still exposed" event, not only
    by a pre-flight refusal. Recorded as an operator-visible activity row and
    returned with the exposure spelled out — a rejected close on a live position is
    an incident, not a form-validation error.

    Deliberately does NOT mark the trade pending-close-reconcile: nothing was
    filled, so there is no exchange state to reconcile toward. The row stays OPEN
    with its protective orders intact and the operator retries.
    """
    log.error(
        "Force-close REJECTED for %s (%s %s size=%s): %s — position remains OPEN",
        trade_id, asset, direction, size, error,
    )
    try:
        log_activity(
            "error",
            "api",
            f"Manual force-close REJECTED for {trade_id}; position is still open",
            {
                "trade_id": trade_id,
                "asset": asset,
                "direction": direction,
                "size": float(size),
                "error": error,
                "source": source,
            },
        )
    except Exception:  # noqa: BLE001 — the error response matters more than the audit row
        pass
    return {
        "ok": False,
        "error": error,
        "close_rejected": True,
        "position_still_open": True,
        "trade_id": trade_id,
        "asset": asset,
        "direction": direction,
        "source": source,
    }


def _force_close_exchange_backed_trade(trade_id: str, body: "ForceCloseTradeBody") -> dict[str, object]:
    parsed = _parse_exchange_backed_trade_id(trade_id)
    if not parsed:
        return {"ok": False, "error": "Trade not found"}

    asset = parsed["asset"]
    direction = parsed["direction"]
    testnet = parsed["network"] == "testnet"
    book = parsed["book"]
    changed = {"ok": False, "error": "The network or wallet changed. Refresh positions and review the close."}
    try:
        wallet = _WalletSnapshot.capture()
        routes = wallet.routes
        if testnet != wallet.testnet or _wallet_key(parsed, routes) != book:
            return changed
        if parsed["stamp"] != wallet.stamp(book):
            return changed
        vault = routes[book]
        account = {"account_address": vault} if vault else {}
        exchange_positions = _extract_exchange_open_positions(testnet=testnet, **account)
        if _local_claims_position(wallet, book, asset):
            return {"ok": False, "error": "A local trade now owns this position. Refresh and select that trade."}
    except Exception:
        return {"ok": False, "error": "Cannot verify this wallet. Check its connection and refresh positions."}
    route = {"vault_address": vault} if vault else {}
    position = next(
        (
            candidate
            for candidate in exchange_positions
            if _normalize_asset_key(candidate.get("asset_key") or candidate.get("asset")) == asset
            and _normalize_trade_direction(candidate.get("direction")) == direction
        ),
        None,
    )
    if not position:
        return {"ok": False, "error": "Exchange position not found"}

    size = _coerce_optional_float(position.get("size"))
    entry_price = _coerce_optional_float(position.get("entry_price"))
    leverage = _coerce_optional_float(position.get("leverage")) or 1.0
    if size is None or not math.isfinite(size) or size <= 0:
        return {"ok": False, "error": "Exchange position size must be > 0"}

    close_side = "sell" if direction == "long" else "buy"
    try:
        from forven.exchange.hyperliquid import close_position

        def still_unclaimed(address: str, network: bool) -> None:
            if (network is not testnet or not wallet.is_current()
                    or _local_claims_position(wallet, book, asset)):
                raise ValueError("Exchange position ownership changed. Refresh positions.")

        if not wallet.is_current() or _local_claims_position(wallet, book, asset):
            return changed
        # No local leg exists. Only a reduce-only exit can apply to this
        # venue position, even when shared-coin routing is enabled.
        binding = wallet.binding(vault)
        if binding:
            binding["repair_check"] = still_unclaimed
        close_result = close_position(asset, float(size), close_side, testnet=testnet, **route, **binding)
        if isinstance(close_result, dict) and close_result.get("error"):
            # HL-CLOSE-1: this branch now also catches a reduce-only IOC that came
            # back with NO FILL under a success-shaped payload — close_position fails
            # closed on that instead of returning a fabricated exit at the 3%-through-mid
            # limit that never traded. Nothing is booked and nothing is cancelled: the
            # position is still OPEN on the venue with its protective orders intact, and
            # the operator has to see that rather than a bare toast.
            return _close_rejected(
                trade_id, asset, direction, float(size),
                error=str(close_result["error"]), source="exchange",
            )
    except Exception:
        return {"ok": False, "pending_close_reconcile": True,
                "error": "Close response unavailable. Check the venue and wait for reconciliation before retrying."}

    receipt = parse_close_receipt(close_result, float(size))
    if receipt.outcome != "filled" or receipt.fill_price is None:
        return {
            "ok": False,
            "pending_close_reconcile": True,
            "error": "Exchange close was not confirmed complete; protective orders were retained.",
            "trade_id": trade_id,
            "asset": asset,
            "direction": direction,
            "filled_size": receipt.filled_size,
            "residual_size": receipt.residual_size,
            "source": "exchange",
        }
    exit_price = receipt.fill_price
    close_order_id = close_result.get("order_id") or close_result.get("orderId") or close_result.get("oid")
    close_note = str(body.reason or "").strip() or None

    cancelled_reduce_only_orders: list[dict] = []
    cancel_error: str | None = None
    try:
        if wallet.is_current():
            cancelled_reduce_only_orders, cancel_error = _cancel_reduce_only_orders_for_asset(
                asset, testnet=testnet, wallet=wallet, exchange_only_book=book, **route,
            )
        else:
            cancel_error = "The selected wallet changed. Check the original wallet for remaining protective orders."
    except Exception:
        cancel_error = "The position closed. Check the wallet for any remaining protective orders."

    pnl_pct, pnl_usd = _calculate_closed_trade_pnl(
        entry_price=entry_price,
        exit_price=exit_price,
        size=size,
        leverage=leverage,
        direction=direction,
    )
    closed_at = _now()
    log_activity(
        "warning",
        "api",
        f"Manual force-close executed for exchange-backed position {trade_id}",
        {
            "trade_id": trade_id,
            "asset": asset,
            "direction": direction,
            "size": float(size),
            "entry_price": entry_price,
            "exit_price": exit_price,
            "reason": close_note or "manual_force_close",
            "testnet": testnet,
            "close_order_id": str(close_order_id) if close_order_id is not None else None,
            "cancelled_reduce_only_orders": [item.get("oid") for item in cancelled_reduce_only_orders],
            "cancel_error": cancel_error,
        },
    )

    return {
        "ok": True,
        "trade_id": trade_id,
        "asset": asset,
        "direction": direction,
        "close_side": close_side,
        "exit_price": round(float(exit_price), 8) if exit_price is not None else None,
        "pnl_pct": round(float(pnl_pct), 6) if pnl_pct is not None else None,
        "pnl_usd": round(float(pnl_usd), 4) if pnl_usd is not None else None,
        "closed_at": closed_at,
        "source": "exchange",
        "cancelled_reduce_only_orders": len(cancelled_reduce_only_orders),
        "cancel_error": cancel_error,
    }


def _force_close_local_paper_trade(trade_id: str, trade: dict, body) -> dict:
    """Close a local-only paper-lane row at the current mark, entirely
    off-exchange (PAPER-CLOSE-1). Mirrors close_open_paper_trades_for_strategy,
    the lifecycle paper-close path: the mark comes from the CONFIGURED
    market-data source via _fresh_mark_price (which refuses stale or
    unavailable prices — a Binance-priced paper book must not book exits
    against Hyperliquid mids), and kernel-managed rows book P&L through the
    kernel's net cost convention so a gross-P&L close cannot inflate the paper
    sandbox equity that sizes subsequent trades. No fresh mark → refuse with
    no state change; the operator can simply retry."""
    from forven.trade_state import _fresh_mark_price

    asset = str(trade.get("asset") or "").strip().upper()
    direction = str(trade.get("direction") or "long").strip().lower()
    mark = _fresh_mark_price(asset)
    if mark is None:
        return {
            "ok": False,
            "error": (
                f"no fresh mark for {asset} from the configured market-data source — "
                "a paper force-close needs a trustworthy price; retry shortly"
            ),
        }

    pnl_override, cost_signal_data = None, None
    try:
        from forven.api_domains.paper_control import _manual_paper_close_pnl_override

        pnl_override, cost_signal_data = _manual_paper_close_pnl_override(trade, mark)
    except Exception:
        pnl_override, cost_signal_data = None, None

    close_note = str(body.reason or "").strip() or None
    closed = close_trade_record(
        trade_id,
        signal_exit_price=mark,
        exit_price=mark,
        close_reason="manual_force_close",
        close_price_source="paper_mark",
        closed_at=_now(),
        extra_signal_data={
            "manual_close_note": close_note,
            **(cost_signal_data or {}),
        },
        pnl_override=pnl_override,
    )
    if not closed or not closed.get("updated"):
        return {"ok": False, "error": "Failed to persist force-close"}
    release(trade_id)
    log_activity(
        "warning",
        "api",
        f"Manual force-close executed for paper trade {trade_id} (local close, no exchange order)",
        {
            "trade_id": trade_id,
            "asset": asset,
            "direction": direction,
            "size": float(trade.get("size") or 0.0),
            "exit_price": closed.get("exit_price"),
            "reason": close_note or "manual_force_close",
            "execution_type": str(trade.get("execution_type") or ""),
        },
    )
    return {
        "ok": True,
        "trade_id": trade_id,
        "asset": asset,
        "direction": direction,
        "close_side": "sell" if direction == "long" else "buy",
        "exit_price": round(float(closed["exit_price"]), 8) if closed.get("exit_price") is not None else None,
        "pnl_pct": round(float(closed["pnl_pct"]), 6) if closed.get("pnl_pct") is not None else None,
        "pnl_usd": round(float(closed["pnl_usd"]), 4) if closed.get("pnl_usd") is not None else None,
        "closed_at": closed.get("closed_at"),
        "source": "paper_local",
    }


def force_close_trade(trade_id: str, body: "ForceCloseTradeBody") -> dict[str, object]:
    trade_id = trade_id.strip()
    if not trade_id:
        return {"ok": False, "error": "trade_id is required"}

    with get_db() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    if not row:
        return _force_close_exchange_backed_trade(trade_id, body)

    trade = dict(row)
    status = str(trade.get("status") or "").upper()
    if status != "OPEN":
        return {"ok": False, "error": "Trade is not OPEN"}
    if "pending_maker_close" in _parse_trade_signal_data(trade):
        return {
            "ok": False, "trade_id": trade_id, "pending_close_reconcile": True,
            "error": "A previous close is unresolved. Check the original order and wallet at the venue, "
                     "then run reconciliation before retrying.",
        }

    asset = str(trade.get("asset") or "").strip().upper()
    direction = str(trade.get("direction") or "long").strip().lower()
    size = _coerce_optional_float(trade.get("size"))
    if not asset:
        return {"ok": False, "error": "Trade asset is missing"}
    if direction not in {"long", "short"}:
        return {"ok": False, "error": "Trade direction is invalid. Refresh positions before closing."}
    if size is None or not math.isfinite(size) or size <= 0:
        return {"ok": False, "error": "Trade size must be > 0"}

    # PAPER-CLOSE-1: a local-only paper row is a DB record, not a venue
    # position — its force-close must never reach the exchange. 2026-08-07:
    # this path sent nine reduce-only close orders to Hyperliquid MAINNET for
    # paper-lane rows during an operator sweep; every one was rejected only
    # because the master wallet happened to hold no reducible position. Trades
    # carrying an exchange correlation id (including paper bot-test fills)
    # stay on the exchange path below — those DID place venue orders and must
    # be closed and reconciled there.
    if is_local_only_paper_trade(trade) or trade.get("execution_type") == "simulation":
        return _force_close_local_paper_trade(trade_id, trade, body)

    close_side = "sell" if direction == "long" else "buy"
    testnet = _resolve_exchange_testnet()

    try:
        from forven import live_netting
        from forven.exchange.hyperliquid import close_position

        from forven.scanner import _resolve_trade_vault_address

        vault = _resolve_trade_vault_address(trade_id, strict=True)
        route = {"vault_address": vault} if vault else {}
        netted = live_netting.active_for(vault)
        account = live_netting._stop_account(testnet) if netted else None
    except Exception:
        return {"ok": False, "error": "Cannot verify the position wallet. Check routing and refresh positions."}

    try:
        if netted:
            close_result = live_netting.close_position(
                asset, size, close_side, testnet=testnet, trade_id=str(trade_id), **route,
            )
        else:
            if trade.get("execution_type") == "live":
                route["close_lot"] = (trade_id, size)
            close_result = close_position(asset, size, close_side, testnet=testnet, **route)
        if isinstance(close_result, dict) and close_result.get("error"):
            if close_result.get("execution_mode") == "maker_unconfirmed":
                return {
                    "ok": False, "trade_id": trade_id, "pending_close_reconcile": True,
                    "error": str(close_result["error"]),
                }
            # HL-CLOSE-1 (see _force_close_exchange_backed_trade): a rejected /
            # zero-fill reduce-only IOC arrives here as an error. The trade row stays
            # OPEN and is NOT marked pending-close — nothing was sent to reconcile
            # against; the operator retries an explicitly failed close.
            return _close_rejected(
                trade_id, asset, direction, size,
                error=str(close_result["error"]), source="sqlite",
            )
    except Exception:
        mark_trade_pending_close_reconcile(
            trade_id, close_reason="manual_force_close", close_price_source="manual_close_requested",
            extra_signal_data={"close_execution_outcome": "unknown", "close_requested_size": size},
        )
        return {"ok": False, "pending_close_reconcile": True,
                "error": "Close response unavailable. Check the venue and wait for reconciliation before retrying."}

    if not isinstance(close_result, dict):
        close_result = {}
    close_order_id = close_result.get("order_id") or close_result.get("orderId") or close_result.get("oid")
    close_note = str(body.reason or "").strip() or None
    receipt = parse_close_receipt(close_result, size)
    actual_exit_price = receipt.fill_price
    pending_close_price = _coerce_optional_float(close_result.get("close_price"))
    if pending_close_price is None:
        pending_close_price = _coerce_optional_float(close_result.get("mid"))

    confirmed = maker_close.manual_fill(close_result)
    if confirmed is not None and confirmed.amount < size:
        from forven.api_domains.paper_control import _confirmed_manual_partial

        return {
            "ok": False, "trade_id": trade_id, "asset": asset, "source": "sqlite",
            "error": "Only part of the position closed. The remainder is still open.",
            **_confirmed_manual_partial(trade, size, confirmed),
        }
    if receipt.outcome == "filled" and actual_exit_price is not None:
        evidence = live_netting.manual_netted_evidence(close_result, account, testnet)
        closed = close_trade_record(
            trade_id,
            fill_exit_price=actual_exit_price if evidence.get("netting_close_mode") in ("reduce", "through_zero")
            and not evidence.get("netting_fill_price_estimated") else None,
            signal_exit_price=actual_exit_price,
            exit_price=actual_exit_price,
            close_reason="manual_force_close",
            close_price_source="manual_close",
            closed_at=_now(),
            close_receipt=confirmed,
            extra_signal_data={
                "manual_close_note": close_note,
                "exit_exchange_order_id": str(close_order_id) if close_order_id is not None else None,
                **evidence,
            },
        )
        if not closed or not closed.get("updated"):
            return {"ok": False, "error": "Failed to persist force-close"}
        release(trade_id)
        log_activity(
            "warning",
            "api",
            f"Manual force-close executed for trade {trade_id}",
            {
                "trade_id": trade_id,
                "asset": asset,
                "direction": direction,
                "size": size,
                "exit_price": closed.get("exit_price"),
                "reason": close_note or "manual_force_close",
                "testnet": testnet,
            },
        )

        return {
            "ok": True,
            "trade_id": trade_id,
            "asset": asset,
            "direction": direction,
            "close_side": close_side,
            "exit_price": round(float(closed["exit_price"]), 8) if closed.get("exit_price") is not None else None,
            "pnl_pct": round(float(closed["pnl_pct"]), 6) if closed.get("pnl_pct") is not None else None,
            "pnl_usd": round(float(closed["pnl_usd"]), 4) if closed.get("pnl_usd") is not None else None,
            "closed_at": closed.get("closed_at"),
            "source": "sqlite",
        }

    pending = mark_trade_pending_close_reconcile(
        trade_id,
        signal_exit_price=pending_close_price,
        close_reason="manual_force_close",
        close_price_source="manual_close_requested",
        requested_at=_now(),
        extra_signal_data={
            "manual_close_note": close_note,
            "exit_exchange_order_id": str(close_order_id) if close_order_id is not None else None,
            "pending_close_requested_execution_price": pending_close_price,
            "close_execution_outcome": receipt.outcome,
            "close_filled_size": receipt.filled_size,
            "close_residual_size": receipt.residual_size,
        },
    )
    if not pending or not pending.get("updated"):
        return {"ok": False, "error": "Failed to mark force-close as pending reconciliation"}

    if receipt.outcome == "partial" and receipt.filled_size and actual_exit_price:
        from forven.api_domains.paper_control import _record_manual_reduction

        _record_manual_reduction(trade, size, receipt.filled_size, actual_exit_price)

    log_activity(
        "warning",
        "api",
        f"Manual force-close requested for trade {trade_id}; awaiting exchange-flat confirmation",
        {
            "trade_id": trade_id,
            "asset": asset,
            "direction": direction,
            "size": size,
            "requested_exit_price": pending_close_price,
            "reason": close_note or "manual_force_close",
            "testnet": testnet,
        },
    )

    return {
        "ok": True,
        "trade_id": trade_id,
        "asset": asset,
        "direction": direction,
        "close_side": close_side,
        "pending_close_reconcile": True,
        "close_execution_outcome": receipt.outcome,
        "filled_size": receipt.filled_size,
        "residual_size": receipt.residual_size,
        "requested_exit_price": round(float(pending_close_price), 8) if pending_close_price is not None else None,
        "closed_at": None,
        "source": "sqlite",
    }


__all__ = [
    "_cleanup_stale_unfilled_open_trades",
    "_close_stale_open_trades",
    "_extract_exchange_open_positions",
    "_pending_execution_trade_ids",
    "_resolve_exchange_testnet",
    "force_close_trade",
    "read_open_trades",
    "read_recent_trades",
]
