"""Read a consistent local projection. No schema creation, refreshes or venue requests."""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from forven.portfolio.guards import open_rows, row_hold
from forven.portfolio.confirmation import detached, unresolved
from forven.portfolio.models import identity
from forven.portfolio.limits import mainnet_limits, verified_wallets
from forven.portfolio.pool_receipts import kv, reporting_stages
from forven.portfolio.protection import (
    FILL_ALERTS,
    fill_issue,
    is_main,
    pending_charge,
    shared_stops,
    stop_price,
)
from forven.portfolio.sizing import ZERO, decimal, fmt, positive
from forven.price_snapshot import PRICE_MAX_AGE_SECONDS


def timestamp(value: object) -> int | None:
    try:
        if isinstance(value, str) and "-" in value:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return int(
                (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
                * 1000
            )
        return int(positive(value) * 1000)
    except (ValueError, OverflowError, OSError):
        return None


def _optional(value: object) -> Decimal | None:
    try:
        return positive(value)
    except ValueError:
        return None


# Same maximum age for the operator projection and the incumbent's final
# authorization. Do not fall back to a daily baseline for an actual entry.
MAX_ACCOUNT_AGE_MS = 20 * 60_000


def reconciliation_hold(state: dict, account: dict, now_ms: int) -> str | None:
    """Only the complete position and order check can establish mainnet alignment."""
    checked = timestamp(state.get("last_reconcile"))
    if checked is None or not 0 <= now_ms - checked <= MAX_ACCOUNT_AGE_MS:
        return "reconciliation_stale"
    if (
        not account.get("account_scope")
        or state.get("last_reconcile_scope") != account.get("account_scope")
        or state.get("recovery_network") != "mainnet"
        or state.get("last_reconcile_status") not in ("ok", "resolved")
        or state.get("recovery_status") not in ("ok", "resolved")
        or state.get("last_reconcile_error")
        or type(state.get("reconciliation_issues")) is not int
        or state["reconciliation_issues"] != 0
    ):
        return "reconciliation_pending"
    return None


def current_equity(
    conn: sqlite3.Connection,
    *,
    network: str,
    account_scope: str | None,
    now_ms: int,
    netted: bool,
) -> Decimal:
    state = kv(conn, "daemon_state")
    account = state.get("exchange_account") or {}
    if (
        not account_scope
        or account.get("account_scope") != account_scope
        or account.get("network") != network
        or account.get("degraded", False) is not False
        or account.get("source") not in {"exchange", "books_only", "books_aggregate"}
    ):
        raise ValueError("account_unverified")
    if (
        state.get("running") is not True
        or state.get("recovery_active")
        or state.get("recovery_requires_operator")
        or state.get("recovery_discrepancy_count")
    ):
        raise ValueError("reconciliation_pending")
    for at in (account.get("synced_at"), state.get("exchange_positions_synced_at")):
        observed = timestamp(at)
        if observed is None or not 0 <= now_ms - observed <= MAX_ACCOUNT_AGE_MS:
            raise ValueError("account_stale")
    if netted:
        checked = timestamp(state.get("last_mark_check_at"))
        if checked is None or not 0 <= now_ms - checked <= PRICE_MAX_AGE_SECONDS * 1000:
            raise ValueError("watcher_stale")
    if network == "mainnet":
        tick = timestamp(state.get("last_tick_ts"))
        if tick is None or not 0 <= now_ms - tick <= PRICE_MAX_AGE_SECONDS * 1000:
            raise ValueError("stale_mark")
        if reason := reconciliation_hold(state, account, now_ms):
            raise ValueError(reason)
        mainnet_limits(kv(conn, "forven:settings"))
        verified_wallets(account)
    equity = positive(account.get("accountValue"))
    if equity != positive(state.get("account_equity")):
        raise ValueError("equity_unavailable")
    return equity


def scope_view(network: str, account_scope: str | None) -> dict[str, str]:
    alias = identity(network, account_scope)[:16] if account_scope else "profile"
    return {"network": network, "wallet": alias, "book": "all", "profile": "local"}


def account_scope(state: dict) -> dict[str, str]:
    """Scope historical reads without requiring an operational order book."""
    account = state.get("exchange_account") or {}
    network = account.get("network") or state.get("recovery_network")
    if network not in {"mainnet", "testnet"}:
        network = "unknown"
    return scope_view(network, account.get("account_scope"))


def read(conn: sqlite3.Connection, *, now_ms: int | None = None) -> dict[str, Any]:
    """A marked USD view of the strict incumbent. No shadow proposal is committed here."""
    from forven.portfolio.limits import (
        ASSET_GROUP,
        _budget_pct_setting,
        exchange_margin_leverage,
    )
    from forven.trade_payload import parse_trade_signal_data

    now = now_ms if now_ms is not None else time.time_ns() // 1_000_000
    state = kv(conn, "daemon_state")
    settings = kv(conn, "forven:settings")
    sweep = kv(conn, "forven:live_netting:last_sweep")
    account = state.get("exchange_account") or {}
    risk = {**(state.get("risk") or {}), **kv(conn, "risk_state")}
    daily = kv(conn, "daily_risk")
    scope = account_scope(state)
    network = scope["network"]
    equity = _optional(state.get("account_equity"))
    marks = state.get("last_prices") or {}
    mark_ms = timestamp(state.get("last_tick_ts"))
    synced_ms = timestamp(state.get("exchange_positions_synced_at"))
    sweep_ms = timestamp(sweep.get("at"))
    equity_ms = timestamp(
        account.get("synced_at") or state.get("account_equity_synced_at")
    )
    watcher_ms = timestamp(state.get("last_mark_check_at"))
    reasons = set()
    wallets = {}
    reconciled_ms = None
    if network == "mainnet":
        if reason := reconciliation_hold(state, account, now):
            reasons.add(reason)
        else:
            reconciled_ms = timestamp(state["last_reconcile"])
        try:
            settings = mainnet_limits(settings)
            wallets = verified_wallets(account)
        except ValueError as exc:
            reasons.add(str(exc))
    if (
        not state.get("running")
        or not mark_ms
        or not 0 <= now - mark_ms <= PRICE_MAX_AGE_SECONDS * 1000
    ):
        reasons.add("stale_mark")
    if not equity_ms or not 0 <= now - equity_ms <= MAX_ACCOUNT_AGE_MS:
        reasons.add("stale_equity")
    if (
        not equity
        or account.get("degraded")
        or _optional(account.get("accountValue")) != equity
    ):
        reasons.add("equity_unavailable")
    if network == "unknown" or not account.get("account_scope"):
        reasons.add("account_unknown")
    if account.get("source") not in {"exchange", "books_only", "books_aggregate"}:
        reasons.add("equity_unavailable")
    if not synced_ms or not 0 <= now - synced_ms <= MAX_ACCOUNT_AGE_MS:
        reasons.add("reconciliation_stale")
    if (
        state.get("recovery_active")
        or state.get("recovery_requires_operator")
        or state.get("recovery_discrepancy_count")
    ):
        reasons.add("reconciliation_pending")
    if any(
        risk.get(k)
        for k in (
            "kill_switch",
            "daily_halt",
            "kill_switch_active",
            "daily_loss_halt",
            "system_paused",
        )
    ):
        reasons.add("trading_halted")
    if not settings.get("live_portfolio_budget_enabled", True):
        reasons.add("budget_disabled")

    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'live_netting_%'"
        )
    }
    carry = (
        dict(conn.execute("SELECT coin,units FROM live_netting_carry"))
        if "live_netting_carry" in tables
        else {}
    )
    mismatches = (
        {row[0] for row in conn.execute("SELECT coin FROM live_netting_mismatch")}
        if "live_netting_mismatch" in tables
        else set()
    )
    unsettled = (
        dict(conn.execute("SELECT coin,started_at FROM live_netting_carry_pending"))
        if ("live_netting_carry_pending" in tables)
        else {}
    )
    if unsettled:
        reasons.add("carry_pending")
    if detached(conn):
        reasons.add("unmatched_claim")
    rows = open_rows(conn)
    problem = row_hold(rows)
    if problem:
        reasons.add(problem)
    protection, issues = (
        shared_stops(
            conn,
            rows,
            network=network,
            sweep=sweep,
            carry=carry,
            fresh=bool(sweep_ms and 0 <= now - sweep_ms <= MAX_ACCOUNT_AGE_MS),
        )
        if problem != "book_incomplete"
        else ({}, {})
    )
    reasons.update(issues.values())
    if mismatches:
        reasons.add("position_mismatch")
    if any(decimal(v) for v in carry.values()):
        reasons.add("carry_unpriced")
    stages = reporting_stages(conn, {r["strategy_id"] for r in rows})
    open_risk = reserved = probation = margin = gross = forward = ZERO
    legs = []
    local_margin: dict[str, Decimal] = defaultdict(Decimal)
    by_asset: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    groups: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    unknown = "unmatched_claim" in reasons
    netted = False
    for row in rows:
        sd = parse_trade_signal_data(row["signal_data"])
        asset, side = row["asset"], row["direction"]
        entry = _optional(
            row["fill_entry_price"]
            if row["fill_entry_price"] is not None
            else row["entry_price"]
        )
        qty, mark = _optional(row["size"]), _optional(marks.get(asset))
        stop = _optional(stop_price(sd))
        sign = 1 if side == "long" else -1
        if not entry or not qty or side not in {"long", "short"} or not asset:
            reasons.add("book_incomplete")
            unknown = True
            continue
        issue = fill_issue(row, sd)
        if row.get("claimed_units") is not None and row["authorized_scope"] != identity(
            scope
        ):
            issue = "order_scope_changed"
        if issue is None and is_main(row):
            issue = issues.get(asset)
        if issue:
            reasons.add(issue)
        if not mark:
            reasons.add("mark_missing")
        if not stop or sd.get("manual_pause"):
            reasons.add("protection_unknown")
            unknown = True
        pending = unresolved(row)
        if pending:
            reasons.add("submission_unknown")
        netted |= bool(sd.get("netting"))
        strategy = row["strategy_id"]
        sizing = sd.get("sizing") if isinstance(sd.get("sizing"), dict) else {}
        stage = (
            "probation"
            if sd.get("probation") or sizing.get("probation")
            else sd.get("portfolio_stage", "unknown")
        )
        if stages is not None and (stage == "probation" or strategy in stages):
            stage = stages.get(strategy, ("unknown", None))[0]
        family = sd.get("portfolio_family") or "unknown"
        cluster = ASSET_GROUP.get(asset, asset)
        at_stop = max(ZERO, sign * (entry - stop)) * qty if stop else None
        from_mark = max(ZERO, sign * (mark - stop)) * qty if stop and mark else None
        if from_mark == ZERO and not pending:
            reasons.add("stop_crossed")
        notional = qty * entry
        if pending and row["claimed_risk"] is not None:
            try:
                pending_risk, pending_gross = pending_charge(row)
                if at_stop is not None:
                    at_stop = max(at_stop, pending_risk)
                notional = max(notional, pending_gross)
            except ValueError:
                reasons.add("book_incomplete")
                unknown = True
        charge = notional / positive(exchange_margin_leverage(row.get("leverage"), sd))
        local_margin[str(row.get("book") or "main").strip().lower() or "main"] += charge
        margin += charge
        gross += notional
        if not pending:
            by_asset[asset]["signed_units"] += sign * qty
            if is_main(row):
                by_asset[asset]["main_units"] += sign * qty
        if at_stop is not None:
            if pending:
                reserved += at_stop
                forward += at_stop
            else:
                open_risk += at_stop
                forward += from_mark or ZERO
            if stage == "probation":
                probation += at_stop
            for group in (
                ("asset", asset),
                ("side", side),
                ("stage", stage),
                ("cluster", cluster),
                ("family", family),
            ):
                groups[group][side] += at_stop
        legs.append(
            {
                "trade_id": row["id"],
                "strategy_id": strategy,
                "asset": asset,
                "side": side,
                "stage": stage,
                "cluster": cluster,
                "family": family,
                "book": row["book"] or "main",
                "units": fmt(qty),
                "mark": fmt(mark) if mark else None,
                "entry": fmt(entry),
                "stop": fmt(stop) if stop else None,
                "risk_usd": fmt(at_stop) if at_stop is not None else None,
                "pending": pending,
                "issue": issue,
                "source": row.get("entry_source"),
                "claimed_ms": row.get("claimed_ms"),
                "submitted_ms": row.get("submitted_ms"),
                "ack_ms": row.get("acknowledged_ms"),
                "submitted_units": row.get("submitted_units"),
                "reported_units": row.get("reported_units"),
                "limit_price": row.get("submitted_limit"),
                "approved_stop": row.get("claimed_stop"),
                "decision_id": sd.get("portfolio_decision_id"),
            }
        )
    if netted and (
        not watcher_ms or not 0 <= now - watcher_ms <= PRICE_MAX_AGE_SECONDS * 1000
    ):
        reasons.add("watcher_stale")
    if netted and sweep.get("read_failed"):
        reasons.add("netting_read_failed")
    elif netted and (not sweep_ms or not 0 <= now - sweep_ms <= MAX_ACCOUNT_AGE_MS):
        reasons.add("reconciliation_stale")
    held = sweep.get("positions") if isinstance(sweep.get("positions"), dict) else None
    assets = []
    for asset in sorted(
        set(by_asset) | set(carry) | mismatches | set(held or {}) | set(unsettled)
    ):
        carried = decimal(carry.get(asset, 0))
        venue = decimal(held.get(asset, 0)) if held is not None and sweep_ms else None
        signed = by_asset[asset]["signed_units"]
        disaster = _optional(protection.get(asset))
        assets.append(
            {
                "asset": asset,
                "signed_units": fmt(signed),
                "main_units": fmt(by_asset[asset]["main_units"]),
                "issue": "position_mismatch"
                if asset in mismatches
                else issues.get(asset),
                "carry_units": fmt(carried),
                "venue_units": fmt(venue) if venue is not None else None,
                "disaster_stop": fmt(disaster) if disaster else None,
                "carry_pending_ms": timestamp(unsettled.get(asset)),
            }
        )
    cap = (
        equity
        * decimal(_budget_pct_setting(settings, "live_max_total_open_risk_pct"))
        / 100
        if equity and "risk_settings_invalid" not in reasons
        else None
    )
    if wallets and local_margin.keys() - (wallets.keys() - {"master"}):
        reasons.add("wallet_margin_unknown")
    if cap is not None and open_risk + reserved > cap:
        reasons.add("book_over_limit")
    available = not reasons
    # Separate changed account scopes without retaining an address or credential.
    start = _optional(daily.get("start_equity", risk.get("daily_start_equity")))
    peak = _optional(risk.get("high_water_mark"))
    limits = risk.get("limits") or {}
    daily_fraction = _optional(limits.get("daily_loss_limit"))
    dd_fraction = _optional(limits.get("max_drawdown"))
    daily_floor = (
        start * (1 - daily_fraction)
        if start and daily_fraction and daily_fraction <= 1
        else None
    )
    dd_floor = (
        peak * (1 - dd_fraction) if peak and dd_fraction and dd_fraction <= 1 else None
    )
    routed = []
    for name, wallet in sorted(wallets.items()):
        value = decimal(wallet["accountValue"])
        ceiling = value * decimal(settings["live_max_book_margin_pct"]) / 100
        used = decimal(wallet["totalMarginUsed"])
        charged = max(used, local_margin[name])
        routed.append(
            {
                "book": name,
                "equity_usd": fmt(value),
                "reported_margin_usd": fmt(used),
                "local_margin_usd": None if unknown else fmt(local_margin[name]),
                "charged_usd": None if unknown else fmt(charged),
                "limit_usd": fmt(ceiling),
                "remaining_usd": fmt(max(ZERO, ceiling - charged))
                if available and not unknown and name != "master"
                else None,
            }
        )
    summary = {
        "wallets": routed,
        "scope": scope,
        "equity_usd": fmt(equity) if equity else None,
        "mode": "observe",
        "mark_ms": mark_ms,
        "synced_ms": synced_ms,
        "reconciled_ms": reconciled_ms,
        "sweep_ms": sweep_ms,
        "equity_ms": equity_ms,
        "watcher_ms": watcher_ms,
        "floors": {
            k: fmt(v) if v is not None else None
            for k, v in {
                "start_usd": start,
                "peak_usd": peak,
                "daily_floor_usd": daily_floor,
                "drawdown_floor_usd": dd_floor,
                "daily_room_usd": equity - daily_floor - forward
                if available and daily_floor is not None
                else None,
                "drawdown_room_usd": equity - dd_floor - forward
                if available and dd_floor is not None
                else None,
            }.items()
        },
        "available": available,
        "reasons": sorted(reasons),
        "owner": "strict" if network != "unknown" else "unknown",
        "entry_permission": "held"
        if reasons.intersection(
            {
                *FILL_ALERTS,
                "position_mismatch",
                "netting_scope_unknown",
                "carry_unpriced",
                "watcher_stale",
                "trading_halted",
                "book_incomplete",
                "protection_unknown",
                "submission_unknown",
                "unmatched_claim",
                "order_scope_changed",
                "book_over_limit",
                "risk_settings_invalid",
                "wallet_margin_unknown",
                "wallet_totals_changed",
                "reconciliation_pending",
                "reconciliation_stale",
                "netting_read_failed",
                "stale_equity",
                "account_unknown",
                "equity_unavailable",
                "stale_mark",
                "carry_pending",
            }
        )
        else "unverified",
        "exit_health": "review"
        if reasons.intersection(
            {
                *FILL_ALERTS,
                "netting_scope_unknown",
                "position_mismatch",
                "protection_unknown",
                "stop_crossed",
                "watcher_stale",
                "netting_read_failed",
            }
        )
        else "unknown"
        if not available
        else "monitored",
        "budget": {
            "open_usd": None if unknown else fmt(open_risk),
            "reserved_usd": None if unknown else fmt(reserved),
            "forward_usd": None
            if unknown or {"stale_mark", "mark_missing"} & reasons
            else fmt(forward),
            "probation_usd": None if unknown else fmt(probation),
            "limit_usd": fmt(cap) if cap is not None else None,
            "remaining_usd": fmt(max(ZERO, cap - open_risk - reserved))
            if available and cap is not None
            else None,
            "margin_usd": None if unknown else fmt(margin),
            "gross_usd": None if unknown else fmt(gross),
            "utilization": fmt((open_risk + reserved) / cap)
            if cap and not unknown
            else None,
        },
        "legs": legs,
        "assets": assets,
        "groups": [
            {
                "dimension": key,
                "name": name,
                "long_usd": fmt(values["long"]),
                "short_usd": fmt(values["short"]),
                "risk_usd": fmt(values["long"] + values["short"]),
            }
            for (key, name), values in sorted(groups.items())
        ],
    }
    return {**summary, "snapshot_id": identity(summary), "as_of_ms": now}
