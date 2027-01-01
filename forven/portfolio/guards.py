"""Strict entry preconditions. Exits and verified reductions never call these."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any

from forven.portfolio.models import identity
from forven.portfolio.confirmation import detached, scope_id
from forven.portfolio.sizing import positive
from forven.portfolio.protection import fill_issue, shared_stops, stop_price

# A brokered request must arrive within the existing live RPC timeout.
BOT_TTL_MS = 120_000


def open_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cursor = conn.execute(
        """SELECT t.id, t.opened_at, t.asset, t.direction, t.entry_price, t.fill_entry_price, t.size, t.book, t.leverage,
                  COALESCE(NULLIF(t.strategy_id,''), t.strategy) AS strategy_id, t.signal_data,
                  p.reserved_usd AS claimed_risk, p.upper_price AS claimed_upper,
                  p.units AS claimed_units, p.confirmed_ms AS leverage_confirmed_ms,
                  p.stop AS claimed_stop, p.worst_price AS claimed_worst,
                  s.units AS submitted_units,s.price_limit AS submitted_limit,s.stop AS submitted_stop,
                  s.asset AS submitted_asset,s.side AS submitted_side,e.refused_ms,
                  a.units AS edit_units,a.stop AS edit_stop,a.entry AS edit_entry,a.risk_usd AS edit_risk,
                  a.at_ms AS edit_ms,
                  ack.venue_id AS confirmed_order_id,ack.price AS reported_price,ack.units AS reported_units,
                  ack.received_ms AS acknowledged_ms,ctx.scope_id AS authorized_scope,ctx.netted AS shared_order,
                  ctx.source AS entry_source,p.claimed_ms,s.submitted_ms
           FROM trades t LEFT JOIN portfolio_strict_preflights p ON p.trade_id=t.id
           LEFT JOIN portfolio_strict_submissions s ON s.trade_id=t.id
           LEFT JOIN portfolio_strict_intents e ON e.trade_id=t.id
           LEFT JOIN portfolio_strict_acknowledgements ack ON ack.trade_id=t.id
           LEFT JOIN portfolio_strict_context ctx ON ctx.trade_id=t.id
           LEFT JOIN portfolio_stop_changes a ON a.seq=(
              SELECT seq FROM portfolio_stop_changes WHERE trade_id=t.id ORDER BY seq DESC LIMIT 1)
           WHERE upper(t.status)='OPEN'
             AND lower(COALESCE(t.execution_type,'live'))='live' ORDER BY t.id"""
    )
    cursor.row_factory = sqlite3.Row
    return [dict(row) for row in cursor]


def _stable_json(raw: Any, *, keep: Collection[str] | None = None, drop: Collection[str] = ()) -> Any:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return raw
    if not isinstance(parsed, dict):
        return raw
    if keep is not None:
        return {k: parsed.get(k) for k in keep}
    return {k: v for k, v in parsed.items() if k not in drop}


def generation(conn: sqlite3.Connection, strategy: str) -> str:
    """Changes to committed risk or policy while checking gates require a fresh decision.

    Scope this comparison to order-affecting state. Unrelated database writes
    such as UI heartbeat polling or routine healthy daemon ticks (freshness
    timestamps and live mark-to-market equity jitter) must not invalidate an
    otherwise valid order.
    """
    return _generation(conn, strategy, open_rows(conn))


def sizing_generation(
    conn: sqlite3.Connection, strategy: str, trade_id: str, attempt: str, terms: str,
    *, submitted_client: str | None = None,
) -> str:
    """Compare the registered book after its own leverage acknowledgement.

    At dispatch the only permitted additions are the order's own leverage
    claim and, after a confirmed refusal, this exact unacknowledged submission.
    """
    if not conn.in_transaction or not conn.execute(
        """SELECT 1 FROM portfolio_strict_preflights p
           JOIN portfolio_strict_intents i USING(trade_id)
           JOIN portfolio_strict_context c USING(trade_id)
           JOIN trades t ON t.id=p.trade_id
           LEFT JOIN portfolio_strict_submissions s ON s.trade_id=t.id
           WHERE p.trade_id=? AND p.attempt=? AND p.terms=? AND p.confirmed_ms IS NOT NULL
             AND i.refused_ms IS NULL AND c.strategy_id=? AND c.source='scanner'
             AND t.strategy_id=c.strategy_id AND t.asset=c.asset AND t.direction=c.side AND t.book IS c.book
             AND t.status='OPEN' AND t.execution_type='live' AND t.fill_entry_price IS NULL
             AND s.client_id IS ? AND (s.trade_id IS NULL OR (
                 s.account_tag=c.account_tag AND s.asset=c.asset AND s.side=c.side
                 AND s.units=p.units AND s.stop=p.stop AND s.reserved_usd=p.reserved_usd))
             AND NOT EXISTS(SELECT 1 FROM portfolio_strict_acknowledgements WHERE trade_id=p.trade_id)""",
        (trade_id, attempt, terms, strategy, submitted_client),
    ).fetchone():
        raise ValueError("sizing_preflight_changed")
    rows = open_rows(conn)
    for row in rows:
        if row["id"] == trade_id:
            for key in (
                "claimed_risk", "claimed_upper", "claimed_units", "leverage_confirmed_ms", "claimed_stop",
                "claimed_worst", "authorized_scope", "shared_order", "entry_source", "claimed_ms",
                "submitted_units", "submitted_limit", "submitted_stop", "submitted_asset", "submitted_side",
                "submitted_ms",
            ):
                row[key] = None
    return _generation(conn, strategy, rows)


def _generation(conn: sqlite3.Connection, strategy: str, rows: list[dict[str, Any]]) -> str:
    controls: list[tuple[str, Any]] = []
    for key, value in conn.execute(
        """SELECT key,value FROM kv WHERE key IN
       ('risk_state','daily_risk','forven:settings','forven:live_netting:last_sweep',
        'system_state','system_paused','kill_switch_enabled','forven:live:asset_ceilings',
        'forven:pool:admissions:v1','forven:first_live_trials','forven:normal_size_exceptions','forven:paper_policy')
       OR key LIKE 'forven:live_netting:stop:%' ORDER BY key"""
    ):
        if key == "risk_state":
            value = _stable_json(
                value,
                drop=("updated_at", "last_equity", "drawdown_pct", "high_water_mark"),
            )
        elif key == "daily_risk":
            value = _stable_json(value, keep=("date", "start_equity"))
        elif key == "forven:live_netting:last_sweep":
            # The sweep counts a pending coin before skipping its unfilled
            # reservation. Its loop count can change on our own preflight.
            # Positions, stops, mismatches and all other evidence stay bound.
            value = _stable_json(value, drop=("at", "started_ns", "coins"))
        controls.append((key, value))
    positions = [
        tuple(row)
        for row in conn.execute(
            "SELECT * FROM portfolio_positions WHERE execution_type='live' ORDER BY trade_id"
        )
    ]
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'live_netting_%'"
        )
    }
    netting = {
        name: [
            tuple(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY coin")
        ]
        for name in (
            "live_netting_carry_pending",
            "live_netting_carry",
            "live_netting_stops",
            "live_netting_mismatch",
        )
        if name in tables
    }
    if strategy.startswith("bot:"):
        authorization = conn.execute(
            """SELECT bot_type,execution_mode,live_wallet,capital_allocation,max_position_pct,
                      max_concurrent_positions,stop_loss_pct,take_profit_pct,asset_mode,locked_pairs
               FROM bot_configs WHERE id=?""",
            (strategy.removeprefix("bot:"),),
        ).fetchone()
    else:
        authorization = conn.execute(
            """SELECT s.stage,s.stage_changed_at,p.* FROM strategies s
               LEFT JOIN strategy_probation p ON p.strategy_id=s.id WHERE s.id=?""",
            (strategy,),
        ).fetchone()
    daemon = conn.execute("SELECT value FROM kv WHERE key='daemon_state'").fetchone()
    state = json.loads(daemon[0]) if daemon else {}
    raw_account = state.get("exchange_account")
    stable_account = (
        _stable_json(
            raw_account,
            keep=("source", "network", "degraded", "books", "exposure_verified", "account_scope"),
        )
        if isinstance(raw_account, dict)
        else raw_account
    )
    recovery = {
        "exchange_account": stable_account,
        **{
            k: state.get(k)
            for k in (
                "recovery_network",
                "recovery_status",
                "recovery_requires_operator",
                "recovery_active",
                "recovery_discrepancy_count",
                "recovery_operator_revision",
                "last_reconcile_scope",
                "last_reconcile_status",
                "reconciliation_issues",
            )
        },
        "has_last_reconcile": bool(state.get("last_reconcile")),
    }
    return identity(
        recovery,
        rows,
        detached(conn),
        controls,
        positions,
        netting,
        tuple(authorization or ()),
    )


def row_hold(
    rows: Sequence[Mapping[str, Any]], *, exclude: Collection[str] = ()
) -> str | None:
    """Distinguish an empty book from missing, malformed or unresolved evidence."""
    for row in rows:
        if row.get("id") in exclude:
            continue
        if not all(
            str(row.get(key) or "").strip() for key in ("asset", "id", "strategy_id")
        ):
            return "book_incomplete"
        if row.get("direction") not in {"long", "short"}:
            return "book_incomplete"
        try:
            positive(row.get("size"))
            positive(
                row["fill_entry_price"]
                if row.get("fill_entry_price") is not None
                else row.get("entry_price")
            )
            if row.get("leverage") is not None:
                positive(row["leverage"])
            raw = row.get("signal_data")
            sd = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            if not isinstance(sd, dict):
                return "book_incomplete"
        except (TypeError, ValueError):
            return "book_incomplete"
        if (
            sd.get("pending_close_reconcile")
            or "pending_maker_close" in sd
            or sd.get("pending_open_reconcile")
            or sd.get("fill_persistence_failed")
        ):
            return "reconciliation_pending"
        if sd.get("entry_finalization_state") in {
            "order_pending",
            "pending_reconciliation",
            "reconcile_required",
        }:
            return "submission_unknown"
        try:
            positive(stop_price(sd))
        except ValueError:
            return "protection_unknown"
        if issue := fill_issue(row, sd):
            return issue
    return None


def entry_hold(
    connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
    *,
    exclude: Collection[str] = (),
    netting_account: str | None = None,
) -> str | None:
    """Additional veto before leverage or order I/O, independently of optional budget caps."""
    from forven.portfolio.ownership import incumbent_hold

    if reason := incumbent_hold():
        return reason
    try:
        with connect() as conn:
            conn.execute("BEGIN")
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'live_netting_%'"
                )
            }
            if (
                "live_netting_carry_pending" in tables
                and conn.execute(
                    "SELECT 1 FROM live_netting_carry_pending LIMIT 1"
                ).fetchone()
            ):
                return "carry_pending"
            if (
                "live_netting_carry" in tables
                and conn.execute(
                    "SELECT 1 FROM live_netting_carry WHERE units != 0 LIMIT 1"
                ).fetchone()
            ):
                return "carry_unpriced"
            if (
                "live_netting_mismatch" in tables
                and conn.execute(
                    "SELECT 1 FROM live_netting_mismatch LIMIT 1"
                ).fetchone()
            ):
                return "position_mismatch"
            if detached(conn):
                return "unmatched_claim"
            rows = open_rows(conn)
            problem = row_hold(rows, exclude=exclude)
            if problem:
                return problem
            for row in rows:
                if row["id"] in exclude:
                    continue
                if row.get("fill_entry_price") is None:
                    return "submission_unknown"
            from forven.portfolio.book import MAX_ACCOUNT_AGE_MS, kv, timestamp
            from forven.price_snapshot import PRICE_MAX_AGE_SECONDS

            if any(r["claimed_units"] is not None for r in rows):
                account = kv(conn, "daemon_state").get("exchange_account") or {}
                if (
                    account.get("network") != "mainnet"
                    or not account.get("account_scope")
                    or any(
                        r["claimed_units"] is not None
                        and r["authorized_scope"] != scope_id(account["account_scope"])
                        for r in rows
                    )
                ):
                    return "order_scope_changed"

            # A projected flip may exclude a confirmed leg from the budget.
            # It still needs protection until its exit is actually confirmed.
            if any(
                r["fill_entry_price"]
                and json.loads(r["signal_data"] or "{}").get("netting")
                for r in rows
            ):
                now = time.time_ns() // 1_000_000
                state = kv(conn, "daemon_state")
                checked = timestamp(state.get("last_mark_check_at"))
                if (
                    not checked
                    or not 0 <= now - checked <= PRICE_MAX_AGE_SECONDS * 1000
                ):
                    return "watcher_stale"
                sweep = kv(conn, "forven:live_netting:last_sweep")
                at = timestamp(sweep.get("at"))
                _, issues = shared_stops(
                    conn,
                    rows,
                    network=(state.get("exchange_account") or {}).get("network"),
                    sweep=sweep,
                    fresh=bool(at and 0 <= now - at <= MAX_ACCOUNT_AGE_MS),
                    carry={},
                    expected_account=netting_account,
                )
                if issues:
                    return next(iter(issues.values()))
            return None
    except Exception:
        # A failed read must never look like a successful read of an empty wallet.
        return "book_unavailable"


def _bar_key(value: object) -> str:
    """Canonical UTC bar identity, independent of the scanner or pandas formatting."""
    from datetime import datetime, timezone
    from forven.portfolio.sizing import fmt

    marker = str(value or "").strip()
    if marker.replace(".", "", 1).isdigit():
        stamp = positive(marker)
        # Accept UNIX seconds and the millisecond timestamps used by the replay schema.
        if stamp >= 100_000_000_000:
            stamp /= 1000
        return fmt(stamp)
    try:
        bar = datetime.fromisoformat(marker)
        if bar.tzinfo is None:
            bar = bar.replace(tzinfo=timezone.utc)
        return fmt(positive(bar.timestamp()))
    except (ValueError, TypeError, OverflowError, OSError) as exc:
        raise ValueError("signal_bar_missing") from exc


def entry_identity(
    *, account: str, strategy: str, asset: str, side: str, data: dict, now_ms: int
) -> str:
    """Business event across re-registration, repricing, new policies and restarts.

    This identity is independent of optional observation receipts. Only a real
    source bar or an explicit request authorizes a mainnet preflight.
    """
    if not account or not strategy:
        raise ValueError("entry_identity_missing")
    if data.get("source") == "manual":
        request = data.get("manual_open_idempotency_key")
        owner = "manual"
    elif strategy.startswith("bot:"):
        request = data.get("bot_request_id")
        issued = data.get("bot_requested_ms")
        if type(issued) is not int or not issued <= now_ms < issued + BOT_TTL_MS:
            raise ValueError("bot_request_expired")
        owner = "bot"
    else:
        timeframe = str(data.get("portfolio_timeframe") or "").strip().lower()
        if not timeframe or timeframe == "unknown":
            raise ValueError("timeframe_missing")
        bar = _bar_key(data.get("portfolio_signal_bar"))
        # Both existing engines emit at most one opening leg per bar.
        return identity(
            "mainnet", account, "scanner", strategy, asset, side, timeframe, bar, 0
        )
    if not isinstance(request, str) or not request.strip() or len(request) > 160:
        raise ValueError("request_id_missing")
    return identity("mainnet", account, owner, request.strip())
