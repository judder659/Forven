"""Shared-capital live execution pool: sizing, fit, limits and deterministic ordering.

Single source of truth for Revision 8's shared-capital execution mode inside
Forven's built-in single-writer engine. Pure exact-Decimal math functions have
no database or network I/O; thin settings helpers read ``forven:settings``.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping, Sequence

from forven.portfolio.shared_stress import measure
from forven.portfolio.sizing import ZERO, decimal, positive

VALID_ALLOCATORS = ("slots", "compare", "pool")

POOL_DEFAULTS: dict[str, Any] = {
    "live_allocator": "slots",
    "live_pool_sizing_share_pct": 20.0,
    "live_pool_sizing_anchor_usd": 125.0,
    "live_pool_sizing_max_share_pct": 90.0,
    "live_pool_min_order_usd": 12.0,
    "live_pool_exit_min_usd": 10.20,
    "live_pool_max_trade_risk_pct": 1.0,
    "live_pool_max_coin_risk_pct": 1.5,
    "live_pool_max_outage_coin_risk_pct": 3.5,
    "live_pool_max_total_risk_pct": 5.0,
    "live_pool_max_emergency_risk_pct": 10.0,
    "live_pool_disaster_gap_pct": 0.5,
    "live_pool_stop_slip_pct": 10.0,
    "live_pool_remaining_cost_bps": 10.0,
    "live_pool_max_adverse_funding_bps": 2.0,
}


def _read_settings(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(settings, Mapping):
        raw = dict(settings)
    else:
        try:
            from forven.db import kv_get

            loaded = kv_get("forven:settings", {})
            raw = dict(loaded) if isinstance(loaded, dict) else {}
        except Exception as exc:
            raise ValueError("allocator_settings_unavailable") from exc
    out = dict(POOL_DEFAULTS)
    mode = (
        str(raw.get("live_allocator") or POOL_DEFAULTS["live_allocator"])
        .strip()
        .lower()
    )
    if mode not in VALID_ALLOCATORS:
        raise ValueError("invalid_live_allocator")
    out["live_allocator"] = mode
    for key, default in POOL_DEFAULTS.items():
        if key == "live_allocator":
            continue
        val = raw.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                f = float(val)
                if math.isfinite(f) and (
                    f > 0 or (key in ("live_pool_sizing_anchor_usd", "live_pool_max_adverse_funding_bps") and f >= 0)
                ):
                    out[key] = f
            except (TypeError, ValueError):
                pass
    for k in (
        "live_pool_max_trade_risk_pct",
        "live_pool_max_coin_risk_pct",
        "live_pool_max_outage_coin_risk_pct",
        "live_pool_max_total_risk_pct",
        "live_pool_max_emergency_risk_pct",
    ):
        out[k] = min(out[k], POOL_DEFAULTS[k])
    for k in (
        "live_pool_min_order_usd",
        "live_pool_exit_min_usd",
        "live_pool_disaster_gap_pct",
        "live_pool_stop_slip_pct",
        "live_pool_remaining_cost_bps",
    ):
        out[k] = max(out[k], POOL_DEFAULTS[k])
    out["live_pool_disaster_gap_pct"] = max(
        out["live_pool_disaster_gap_pct"],
        float(raw.get("live_netting_disaster_gap_pct") or 0),
    )
    out["live_pool_remaining_cost_bps"] = max(
        out["live_pool_remaining_cost_bps"], 2 * float(raw.get("risk_fee_bps") or 0)
    )
    if mode == "pool":
        from forven.db import kv_get

        pol = kv_get("forven:paper_policy", {}) or {}
        out["live_pool_stop_slip_pct"] = max(
            out["live_pool_stop_slip_pct"], float(pol.get("adverse_stop_slip_pct") or 0)
        )
    # Respect tighter explicit operator total open risk cap if configured.
    explicit_total = raw.get("live_max_total_open_risk_pct")
    if explicit_total is not None and not isinstance(explicit_total, bool):
        try:
            f = float(explicit_total)
            if math.isfinite(f) and 0 < f < out["live_pool_max_total_risk_pct"]:
                out["live_pool_max_total_risk_pct"] = f
        except (TypeError, ValueError):
            pass
    return out


def allocator_mode(settings: Mapping[str, Any] | None = None) -> str:
    """Return configured built-in live allocator: 'slots', 'compare', or 'pool'."""
    return str(_read_settings(settings)["live_allocator"])


def pool_active(settings: Mapping[str, Any] | None = None) -> bool:
    """True when the built-in single-writer shared-capital pool owns live sizing/admission."""
    return allocator_mode(settings) == "pool"


def sizing_amount(
    equity_usd: object, settings: Mapping[str, Any] | None = None
) -> Decimal:
    """Sizing basis = min(90% equity, max($125, 20% equity)).

    Capping at 90% leaves headroom for the 10%-of-stop entry slippage collar
    so 1%-risk strategies clear the strict 1.00% adverse per-trade cap on
    small balances without any rounding fudge.
    """
    eq = positive(equity_usd)
    cfg = _read_settings(settings)
    share = decimal(cfg["live_pool_sizing_share_pct"]) / Decimal(100)
    anchor = decimal(cfg["live_pool_sizing_anchor_usd"])
    cap = decimal(cfg["live_pool_sizing_max_share_pct"]) / Decimal(100)
    return min(eq * cap, max(anchor, eq * share))


def dynamic_sizing_amount(
    equity_usd: object,
    strategy_id: str,
    open_strategy_ids: Sequence[str],
    *,
    cohort_ids: Sequence[str] | None = None,
    settings: Mapping[str, Any] | None = None,
    read_conn: sqlite3.Connection | None = None,
) -> tuple[Decimal, dict[str, Any]]:
    """Open-book correlation-adjusted sizing basis within [0.75x, 1.25x] of base share.

    Uncorrelated entries on an empty or orthogonal book scale up toward 1.25x (25% around
    20% base); entries correlated with ALREADY-OPEN live positions taper down toward 0.75x
    (15%). Partial history preserves measured reductions and never raises the base share.
    """
    from forven.gauntlet.portfolio_fit import open_book_correlation_multiplier

    eq = positive(equity_usd)
    cfg = _read_settings(settings)
    base_share_pct = float(cfg["live_pool_sizing_share_pct"])
    anchor = decimal(cfg["live_pool_sizing_anchor_usd"])
    cap = decimal(cfg["live_pool_sizing_max_share_pct"]) / Decimal(100)

    info = open_book_correlation_multiplier(
        strategy_id,
        open_strategy_ids,
        cohort_ids=cohort_ids,
        read_conn=read_conn,
    )
    mult = decimal(info["multiplier"])
    eff_share = (decimal(base_share_pct) / Decimal(100)) * mult
    basis = min(eq * cap, max(anchor, eq * eff_share))
    eff_share_pct = round(float(basis / eq * Decimal(100)), 2) if eq > ZERO else base_share_pct
    meta = {
        **info,
        "base_share_pct": base_share_pct,
        "base_basis_usd": float(min(eq * cap, max(anchor, eq * decimal(base_share_pct) / 100))),
        "effective_share_pct": eff_share_pct,
        "basis_usd": float(basis.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
    }
    return basis, meta


def reviewed_inventory(
    conn: sqlite3.Connection, account: Mapping[str, Any], *,
    strategy_id: str | None = None, exclude_trade_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Reconcile live fills and reservations before sizing or renewing pool grants."""
    from forven.portfolio.confirmation import detached
    from forven.portfolio.guards import open_rows, row_hold

    if not conn.in_transaction:
        raise ValueError("inventory_transaction_required")
    if detached(conn) or account.get("exposure_verified", True) is not True:
        raise ValueError("inventory_unverified")
    rows = open_rows(conn)
    if exclude_trade_id:
        own = next((r for r in rows if r["id"] == exclude_trade_id), None)
        if not own or own["strategy_id"] != strategy_id or own["fill_entry_price"] is not None:
            raise ValueError("reservation_changed")
        rows = [r for r in rows if r["id"] != exclude_trade_id]
    if reason := row_hold(rows):
        raise ValueError(reason)
    # The display reader permits a label fallback. Such a name cannot bind
    # execution evidence, and a detached reservation is not an empty book.
    missing = conn.execute(
        """SELECT 1 FROM trades t LEFT JOIN portfolio_positions p ON p.trade_id=t.id
           WHERE upper(t.status)='OPEN' AND lower(COALESCE(t.execution_type,'live'))='live'
             AND (NULLIF(trim(t.strategy_id),'') IS NULL OR (t.fill_entry_price IS NULL AND t.id IS NOT ?)
                  OR p.strategy_id IS NOT t.strategy_id OR p.execution_type IS NOT 'live'
                  OR p.asset IS NOT t.asset OR p.direction IS NOT t.direction
                  OR p.risk_pct IS NOT t.risk_pct OR p.risk_pct IS NULL OR p.risk_pct <= 0
                  OR p.entry_price IS NOT COALESCE(t.fill_entry_price,t.entry_price)
                  OR COALESCE(p.book,'') != COALESCE(t.book,''))
             LIMIT 1""", (exclude_trade_id,),
    ).fetchone()
    reservations = sorted(r[0] for r in conn.execute(
        "SELECT trade_id FROM portfolio_positions WHERE execution_type='live' AND trade_id IS NOT ?",
        (exclude_trade_id,),
    ))
    if (missing or reservations != sorted(r["id"] for r in rows)
            or (not rows and decimal(account.get("totalNtlPos")) != ZERO)):
        raise ValueError("inventory_incomplete")
    return rows, reservations


def _check_peer_route(row: dict, account: Mapping[str, Any], netted: bool) -> None:
    """Review the same wallet and routing evidence for sizing and engine renewal."""
    from forven.portfolio.book import scope_view
    from forven.portfolio.confirmation import scope_id

    network = account.get("network")
    scope = account.get("account_scope")
    if network not in ("mainnet", "testnet") or not isinstance(scope, str) or not scope.strip():
        raise ValueError("peer_wallet_changed")
    book = row["book"] or "main"
    if row.get("claimed_units") is not None and (
        network != "mainnet" or row.get("authorized_scope") != scope_id(scope)
        or row.get("shared_order") != int(netted)
    ):
        raise ValueError("peer_wallet_changed")
    signal = json.loads(row["signal_data"] or "{}")
    if not isinstance(signal, dict):
        raise ValueError("invalid_peer")
    owner = signal.get("netting_account")
    if owner is not None:
        from forven.live_netting import _stop_account

        if not netted or book != "main" or not owner or owner != _stop_account(network == "testnet"):
            raise ValueError("peer_wallet_changed")
    recorded = signal.get("pool_open_corr_sizing")
    wallet = scope_view(network, scope)["wallet"]
    if (signal.get("portfolio_network", network) != network or signal.get("recovery_network", network) != network
            or recorded is not None and (
                not isinstance(recorded, dict) or recorded.get("network", network) != network
                or recorded.get("wallet", wallet) != wallet or recorded.get("book", book) != book
            )):
        raise ValueError("peer_wallet_changed")


def checked_positions(
    state: Mapping[str, Any], rows: list[dict[str, Any]], *, netted: bool,
) -> tuple[dict[str, str], bool]:
    """Compare quantities by instrument and direction, including unowned venue positions."""
    from forven.portfolio.sizing import fmt

    expected: dict[tuple[str, str], Decimal] = {}
    entries: dict[str, list[Decimal]] = {}
    for row in rows:
        _check_peer_route(row, state["exchange_account"], netted)
        key = (row["asset"], row["book"] or "main")
        signed = positive(row["size"]) * (1 if row["direction"] == "long" else -1)
        entries.setdefault(f"{row['asset']}:{row['direction']}", []).append(positive(row["fill_entry_price"]))
        if key in expected and not netted and expected[key] * signed < ZERO:
            raise ValueError("ambiguous_inventory")
        expected[key] = expected.get(key, ZERO) + signed
    amounts: dict[str, str] = {}
    for (asset, _book), quantity in expected.items():
        if quantity:
            key = f"{asset}:{'long' if quantity > ZERO else 'short'}"
            if key in amounts:
                raise ValueError("ambiguous_inventory")
            amounts[key] = fmt(abs(quantity))
    verified_value = True
    if "exchange_positions" in state:
        observed = state["exchange_positions"]
        if not isinstance(observed, dict) or set(observed) != set(amounts):
            raise ValueError("unmatched_venue_position")
        total = ZERO
        for key, position in observed.items():
            if (not isinstance(position, dict) or key != f"{position.get('asset')}:{position.get('direction')}"
                    or positive(position.get("size")) != positive(amounts[key])):
                raise ValueError("unmatched_venue_position")
            total += positive(position.get("size")) * positive(position.get("mark_price"))
            if not netted and len(entries[key]) == 1 and not math.isclose(
                entries[key][0], positive(position.get("entry_price")), rel_tol=1e-6,
            ):
                raise ValueError("unmatched_entry_price")
        # The daemon can sample marks and wallet totals on different ticks.
        # Such a snapshot can support a measured reduction, never a bonus.
        verified_value = math.isclose(
            total, decimal(state["exchange_account"].get("totalNtlPos")), rel_tol=1e-6, abs_tol=1e-6,
        )
    elif state["exchange_account"].get("network") == "mainnet" and rows:
        # Earlier snapshots carried aggregate exposure with a verified mark
        # per instrument. Do not accept extra unowned notional in those either.
        marks = state.get("last_prices") or {}
        expected_total = sum(
            positive(marks.get(key.rpartition(":")[0])) * positive(amount)
            for key, amount in amounts.items()
        )
        if expected_total != decimal(state["exchange_account"].get("totalNtlPos")):
            raise ValueError("unmatched_venue_position")
    elif rows:
        # Testnet's legacy snapshot may omit both marks and instrument
        # details. The local rows still support cuts, never a size increase.
        verified_value = False
    return amounts, verified_value


def reviewed_sizing(
    conn: sqlite3.Connection, strategy_id: str, *, network: str, account_scope: str | None,
    book: str, routed_equity: float | None, authorized_slice: float, netted: bool,
    candidate_asset: str | None = None, candidate_result_id: str | None = None, candidate_timeframe: str | None = None,
    exclude_trade_id: str | None = None, preflight: tuple[str, str] | None = None,
    submitted_client: str | None = None,
) -> tuple[Decimal, dict[str, Any]]:
    """Bind the account, policy, reservations and scored evidence to one read transaction.

    Also used at reservation and dispatch. The only permitted inventory change
    at dispatch is the just-registered, still unfilled intent itself.
    """
    from forven.portfolio.book import current_equity, kv, scope_view
    from forven.portfolio.guards import generation, sizing_generation
    from forven.portfolio.models import identity

    if not conn.in_transaction:
        raise ValueError("sizing_transaction_required")
    settings = kv(conn, "forven:settings")
    if not pool_active(settings):
        raise ValueError("allocator_changed")
    equity = current_equity(
        conn, network=network, account_scope=account_scope,
        now_ms=time.time_ns() // 1_000_000, netted=netted,
    )
    state = kv(conn, "daemon_state")
    account = state["exchange_account"]
    if routed_equity is not None:
        if book not in (account.get("books") or {}):
            raise ValueError("routed_wallet_unverified")
        # The earlier routing step has already honored combined-vs-single
        # book policy. Never substitute master equity for a direction book.
        positive(account["books"][book])
        equity = min(equity, positive(routed_equity))

    rows, reservations = reviewed_inventory(
        conn, account, strategy_id=strategy_id, exclude_trade_id=exclude_trade_id,
    )
    positions, verified_value = checked_positions(state, rows, netted=netted)
    basis, info = dynamic_sizing_amount(
        equity, strategy_id, [r["strategy_id"] for r in rows], settings=settings, read_conn=conn,
    )
    candidate = info.get("candidate_binding")
    if candidate and (
        (candidate_asset and candidate["asset"] != candidate_asset)
        or (candidate_result_id and candidate["result_id"] != candidate_result_id)
        or (candidate_timeframe and candidate["timeframe"] != candidate_timeframe)
    ):
        raise ValueError("candidate_evidence_mismatch")
    if exclude_trade_id:
        intent = conn.execute(
            "SELECT asset, book, timeframe, signal_data FROM trades WHERE id=?", (exclude_trade_id,),
        ).fetchone()
        data = json.loads(intent["signal_data"])
        if (intent["asset"] != candidate_asset or (intent["book"] or "main") != book
                or intent["timeframe"] != candidate_timeframe or data.get("validation_result_id") != candidate_result_id
                or data.get("validation_timeframe") != candidate_timeframe):
            raise ValueError("candidate_reservation_mismatch")
    if info["multiplier"] > 1 and not (
        verified_value and candidate and candidate_asset and candidate_result_id and candidate_timeframe
    ):
        info.update(multiplier=1.0, reason="unverified_exposure" if not verified_value else "unbound_candidate")
        basis = min(basis, sizing_amount(equity, settings))
    for row in rows:
        evidence = info.get("peer_bindings", {}).get(row["strategy_id"])
        signal = json.loads(row["signal_data"] or "{}")
        accepted = signal.get("validation_result_id")
        timeframe = signal.get("validation_timeframe")
        if evidence and (evidence["asset"] != row["asset"]
                         or (timeframe and evidence["timeframe"] != timeframe)):
            raise ValueError("peer_evidence_mismatch")
        if evidence and accepted and evidence["result_id"] != accepted:
            from forven.strategies.live_revalidation import reviewed_peer_upgrade

            if not timeframe or not reviewed_peer_upgrade(conn, row, accepted, evidence):
                raise ValueError("peer_evidence_mismatch")
            # Keep measured cuts, but never award a diversification bonus for
            # a lot opened on a different engine. Bind both IDs at dispatch.
            info.setdefault("prior_peer_results", {})[row["id"]] = accepted
            if info["multiplier"] > 1:
                info.update(multiplier=1.0, reason="reviewed_peer_upgrade")
                basis = min(basis, sizing_amount(equity, settings))
        # A legacy lot without a bound result may justify a reduction, never a bonus.
        if not (accepted and timeframe and evidence) and info["multiplier"] > 1:
            info.update(multiplier=1.0, reason="partial_peer_coverage")
            basis = min(basis, sizing_amount(equity, settings))
    # An independently tighter slice remains a ceiling even on a verified empty book.
    if positive(authorized_slice) < sizing_amount(equity, settings):
        basis = min(basis, positive(authorized_slice))
    revision = (sizing_generation(conn, strategy_id, exclude_trade_id, *preflight, submitted_client=submitted_client)
                if exclude_trade_id and preflight else generation(conn, strategy_id))
    def _structural_account(acc: Mapping[str, Any]) -> dict[str, Any]:
        wallets = acc.get("entry_wallets")
        clean_wallets = (
            {
                k: {wk: wv for wk, wv in v.items() if wk not in ("accountValue", "totalNtlPos", "totalMarginUsed", "equity", "withdrawable")}
                if isinstance(v, Mapping) else v
                for k, v in wallets.items()
            }
            if isinstance(wallets, Mapping) else wallets
        )
        books_val = acc.get("books")
        clean_books = sorted(books_val.keys()) if isinstance(books_val, Mapping) else books_val
        return {"entry_wallets": clean_wallets, "books": clean_books, "source": acc.get("source")}

    return basis, {
        **info, "network": network, "book": book, "wallet": scope_view(network, account_scope)["wallet"],
        "generation": revision, "reservation_ids": reservations,
        "position_units": positions, "routed_equity_usd": routed_equity,
        "account_revision": identity(_structural_account(account)),
        "account_mtm": {
            "accountValue": float(account.get("accountValue") or 0.0),
            "totalNtlPos": float(account.get("totalNtlPos") or 0.0),
            "totalMarginUsed": float(account.get("totalMarginUsed") or 0.0),
        },
        "policy_revision": identity(_read_settings(settings)), "equity_usd": float(equity),
        "authorized_slice_usd": float(authorized_slice), "basis_usd": float(basis),
        "effective_share_pct": round(float(basis / equity * Decimal(100)), 2),
    }


POOL_MTM_DRIFT_KEYS = frozenset({
    # The reported percentage is rounded from basis / equity. A fixed slice
    # can have an unchanged dollar basis and a different percentage on a tick.
    # The authorized ceiling, configured share and multiplier remain exact.
    "equity_usd", "basis_usd", "base_basis_usd", "effective_share_pct", "account_mtm",
})
POOL_MTM_MAX_REL_DRIFT = 0.005  # 0.5% routine mark-to-market tolerance during preflight/submission


def structural_plan_revision(plan: Mapping[str, Any], *, generation: str | None = None) -> str:
    """Hash only structural sizing fields so sub-cent live mark-to-market ticks do not break revision matching."""
    from forven.portfolio.models import identity

    structural = {k: v for k, v in plan.items() if k not in POOL_MTM_DRIFT_KEYS}
    if generation is not None:
        structural["generation"] = generation
    return identity(structural)


def _within_mtm_drift(actual_val: object, expected_val: object, max_rel_drift: float) -> bool:
    if isinstance(expected_val, Mapping) and isinstance(actual_val, Mapping):
        if set(expected_val.keys()) != set(actual_val.keys()):
            return False
        return all(_within_mtm_drift(actual_val[k], expected_val[k], max_rel_drift) for k in expected_val)
    try:
        a = float(actual_val)  # type: ignore[arg-type]
        e = float(expected_val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return actual_val == expected_val
    if e == 0.0:
        return a == 0.0
    return abs(a - e) / abs(e) <= max_rel_drift


def sizing_plan_matches(
    actual: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    max_rel_drift: float = POOL_MTM_MAX_REL_DRIFT,
) -> tuple[bool, list[str]]:
    """Require exact equality on all structural fields and bounded MTM drift on live valuation fields."""
    changed = [
        k for k in sorted(set(actual.keys()) | set(expected.keys()))
        if (
            not _within_mtm_drift(actual.get(k), expected.get(k), max_rel_drift)
            if k in POOL_MTM_DRIFT_KEYS
            else actual.get(k) != expected.get(k)
        )
    ]
    return not changed, changed


def slippage_collar(stop_dist_pct: object) -> Decimal:
    """Unified entry slippage collar: min(2.0%, max(0.10%, 0.10 * stop_distance))."""
    dist = positive(stop_dist_pct)
    return min(Decimal("0.02"), max(Decimal("0.001"), dist * Decimal("0.10")))


def check_order_floors(
    *,
    units: object,
    price: object,
    worst_price: object,
    stop_price: object | None,
    side: str,
    take_profit: object | None = None,
    settings: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Verify $12 entry floor and $10.20 furthest-planned-exit floor."""
    cfg = _read_settings(settings)
    min_entry = decimal(cfg["live_pool_min_order_usd"])
    min_exit = decimal(cfg["live_pool_exit_min_usd"])
    qty = decimal(units)
    if qty <= ZERO:
        return False, "zero_after_rounding: no whole lot fits the authorized bounds"
    px = positive(price)
    worst = positive(worst_price)
    entry_notional = qty * min(px, worst)
    if entry_notional < min_entry:
        return (
            False,
            f"below_minimum: planned order ${entry_notional:.2f} is below the "
            f"${min_entry:.2f} shared-pool planning floor",
        )
    direction = str(side or "").strip().lower()
    if direction not in ("long", "short") or stop_price is None:
        return False, "invalid_stop"
    if direction == "long":
        stop = positive(stop_price)
        # Test the planned adverse emergency route, not only the trigger.
        gap = decimal(cfg["live_pool_disaster_gap_pct"]) / 100
        slip = decimal(cfg["live_pool_stop_slip_pct"]) / 100
        exit_notional = qty * stop * (1 - gap) * (1 - slip)
        if exit_notional < min_exit:
            return (
                False,
                f"exit_below_minimum: long value at stop ${exit_notional:.2f} is below the "
                f"${min_exit:.2f} exit floor",
            )
    elif direction == "short":
        if take_profit is not None:
            tp = positive(take_profit)
            exit_notional = qty * tp
            if exit_notional < min_exit:
                return (
                    False,
                    f"exit_below_minimum: short value at target ${exit_notional:.2f} is below the "
                    f"${min_exit:.2f} exit floor",
                )
        else:
            # Conservative 20% favorable move floor for shorts without a fixed TP.
            exit_notional = qty * px * Decimal("0.80")
            if exit_notional < min_exit:
                return (
                    False,
                    f"exit_below_minimum: short exit buffer ${exit_notional:.2f} is below the "
                    f"${min_exit:.2f} exit floor",
                )
    return True, None


def check_pool_limits(
    *,
    asset: str,
    direction: str,
    add_risk_usd: object,
    add_notional_usd: object,
    candidate: Mapping[str, Any] | None = None,
    equity_usd: object,
    open_positions: Sequence[Mapping[str, Any]],
    daily_loss_used_usd: object = 0,
    daily_loss_limit_usd: object | None = None,
    drawdown_used_usd: object = 0,
    drawdown_limit_usd: object | None = None,
    settings: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Enforce separated normal and emergency shared-capital pool risk limits without hedge credit.

    Checks:
      1. Adverse per-trade risk <= 1.0% of equity
      2. Per-coin normal forward stop risk + costs <= 1.5% of equity
      3. Total normal forward stop risk + costs <= 5.0% of equity
      4. Daily room & Drawdown room against normal forward stop risk + costs
      5. Independent total emergency crash exposure (0.5% gap + 10% slip) <= 10.0% of equity
      6. Independent per-coin emergency crash exposure <= 3.5% of equity
    """
    cfg = _read_settings(settings)
    eq = positive(equity_usd)
    add_risk = decimal(add_risk_usd)
    add_notional = decimal(add_notional_usd)
    asset_u = str(asset or "").strip().upper()
    side = str(direction or "").strip().lower()
    if (
        not asset_u
        or side not in ("long", "short")
        or add_risk <= ZERO
        or add_notional <= ZERO
    ):
        return False, "shared pool: invalid proposed exposure"

    trade_cap = eq * decimal(cfg["live_pool_max_trade_risk_pct"]) / Decimal(100)
    if add_risk > trade_cap:
        return (
            False,
            f"shared pool: trade adverse risk ${add_risk:.2f} exceeds "
            f"{cfg['live_pool_max_trade_risk_pct']:g}% of equity (${trade_cap:.2f})",
        )

    proposed = {
        **(candidate or {}),
        "asset": asset_u,
        "direction": side,
        "risk_usd": add_risk,
        "notional_usd": add_notional,
    }
    try:
        book = measure(
            [*open_positions, proposed],
            gap_pct=cfg["live_pool_disaster_gap_pct"],
            slip_pct=cfg["live_pool_stop_slip_pct"],
            cost_bps=cfg["live_pool_remaining_cost_bps"],
        )
    except (ValueError, KeyError, ArithmeticError) as exc:
        return False, f"shared pool: cannot verify stress ({exc})"
    total_cap = eq * decimal(cfg["live_pool_max_total_risk_pct"]) / 100
    emergency_cap = eq * decimal(cfg["live_pool_max_emergency_risk_pct"]) / 100
    coin_cap = eq * decimal(cfg["live_pool_max_coin_risk_pct"]) / 100
    outage_cap = eq * decimal(cfg["live_pool_max_outage_coin_risk_pct"]) / 100
    normal_total = sum((item["forward"] for item in book.values()), ZERO)
    emergency_total = sum((item["adverse"] for item in book.values()), ZERO)
    new_coin = book[asset_u]["forward"]
    for coin, item in book.items():
        if item["forward"] > coin_cap:
            return (
                False,
                f"shared pool: {coin} per-coin limit exceeded (${item['forward']:.2f} / ${coin_cap:.2f})",
            )
    if normal_total > total_cap:
        return (
            False,
            f"shared pool: normal stop risk ${normal_total:.2f} exceeds "
            f"{cfg['live_pool_max_total_risk_pct']:g}% budget (${total_cap:.2f})",
        )
    if daily_loss_limit_usd is not None:
        day_lim = decimal(daily_loss_limit_usd)
        day_used = max(ZERO, decimal(daily_loss_used_usd))
        if day_used + normal_total > day_lim:
            return (
                False,
                f"shared pool: today's loss (${day_used:.2f}) plus normal stop risk "
                f"(${normal_total:.2f}) would exceed the daily loss limit (${day_lim:.2f})",
            )

    if drawdown_limit_usd is not None:
        dd_lim = decimal(drawdown_limit_usd)
        dd_used = max(ZERO, decimal(drawdown_used_usd))
        if dd_lim > ZERO and dd_used + normal_total > dd_lim:
            return (
                False,
                f"shared pool: current drawdown (${dd_used:.2f}) plus normal stop risk "
                f"(${normal_total:.2f}) would exceed the drawdown halt (${dd_lim:.2f})",
            )
        if dd_lim <= ZERO:
            return (
                False,
                f"shared pool: drawdown room exhausted (${dd_lim:.2f}); blocking new risk",
            )

    if emergency_total > emergency_cap:
        return (
            False,
            f"shared pool: emergency crash exposure ${emergency_total:.2f} exceeds "
            f"{cfg['live_pool_max_emergency_risk_pct']:g}% emergency ceiling (${emergency_cap:.2f})",
        )
    for coin, item in book.items():
        if item["adverse"] > outage_cap:
            return (
                False,
                f"shared pool: {coin} emergency crash stress ${item['adverse']:.2f} exceeds "
                f"per-coin emergency limit (${outage_cap:.2f})",
            )

    return (
        True,
        f"shared pool OK: normal ${normal_total:.2f}/${total_cap:.2f}, "
        f"emergency ${emergency_total:.2f}/${emergency_cap:.2f}, "
        f"{asset_u} ${new_coin:.2f}/${coin_cap:.2f}",
    )


def load_strategy_quality_scores(
    strategy_ids: Sequence[str] | set[str],
    *,
    force_refresh: bool = False,
) -> dict[str, float]:
    """Only current admitted Sharpe can affect order. Missing evidence retains a neutral tie."""
    from forven.db import get_db
    from forven.gauntlet.portfolio_fit import verified_quality_scores

    # Preserve the force_refresh API. Eligibility is always read afresh.
    ids = sorted({str(s).strip() for s in strategy_ids if str(s).strip()})
    scores = dict.fromkeys(ids, 0.0)
    if ids:
        try:
            with get_db() as conn:
                scores.update(verified_quality_scores(conn, ids))
        except Exception:
            # An unavailable ordering hint must never drop a candidate or reuse an old score.
            return scores
    return scores


def check_adverse_funding(
    asset: str,
    direction: str,
    *,
    funding_rate: float | None = None,
    settings: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Skip new entries that immediately bleed above the hourly adverse funding cap.

    Fails open when funding telemetry is unavailable or when the cap is set to 0,
    so missing telemetry never blocks a valid live entry.
    """
    cfg = _read_settings(settings)
    cap_bps = float(cfg.get("live_pool_max_adverse_funding_bps", 2.0) or 0.0)
    if cap_bps <= 0.0:
        return True, None
    side = str(direction or "").strip().lower()
    if side not in ("long", "short"):
        return True, None
    rate = funding_rate
    if rate is None:
        try:
            from forven.market_data import fetch_hyperliquid_funding_rate

            rate = fetch_hyperliquid_funding_rate(asset)
        except Exception:
            rate = None
    if rate is None:
        return True, None
    try:
        rate_f = float(rate)
    except (TypeError, ValueError):
        return True, None
    if not math.isfinite(rate_f):
        return True, None
    adverse_bps = (1.0 if side == "long" else -1.0) * rate_f * 10000.0
    if adverse_bps > cap_bps:
        return (
            False,
            f"adverse_funding: {str(asset).upper()} {side} pays {adverse_bps:.2f} bps/hr "
            f"(limit {cap_bps:g} bps/hr)",
        )
    return True, None


def entry_sort_key(
    row: Mapping[str, Any],
    open_ids: set[str],
    quality_scores: Mapping[str, float] | None = None,
) -> tuple:
    """Deterministic ordering: exits first, earlier bar close first, highest verified edge first, sha256 tie-break."""
    sid = str(row.get("strategy_id") or "")
    is_exit = 0 if sid in open_ids else 1
    sig = row.get("signal") if isinstance(row.get("signal"), Mapping) else {}
    bar_ts = str(
        sig.get("bar_time")
        or sig.get("timestamp")
        or row.get("bar_time")
        or row.get("entry_time")
        or ""
    )
    tie = hashlib.sha256(f"{bar_ts}|{sid}".encode("utf-8")).hexdigest()
    if quality_scores is not None:
        raw_q = quality_scores.get(sid, 0.0)
        try:
            q_val = float(raw_q)
            if not math.isfinite(q_val):
                q_val = 0.0
        except (TypeError, ValueError):
            q_val = 0.0
        return (is_exit, bar_ts, -round(q_val, 6), tie)
    return (is_exit, bar_ts, tie)


def adverse_stop_stress_usd(
    positions: Sequence[Mapping[str, Any]],
    *,
    gap_pct: float = 0.5,
    slip_pct: float = 10.0,
    cost_bps: float = 0.0,
) -> dict[str, Any]:
    """Compute Sec 4 & Sec 4c per-coin normal, outage, and 10% market-stop adverse fill stress."""
    metrics = measure(positions, gap_pct=gap_pct, slip_pct=slip_pct, cost_bps=cost_bps)
    total_forward = sum((x["forward"] for x in metrics.values()), ZERO)
    total_outage = sum((x["outage"] for x in metrics.values()), ZERO)
    total_adverse = sum((x["adverse"] for x in metrics.values()), ZERO)

    def money(x: Decimal) -> float:
        return float(x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    per_coin = {
        coin: {
            "legs": int(row["legs"]),
            "long_notional_usd": money(row["long"]),
            "short_notional_usd": money(row["short"]),
            "has_opposing_legs": row["long"] > 0 and row["short"] > 0,
            "forward_risk_usd": money(row["forward"]),
            "outage_stress_usd": money(row["outage"]),
            "adverse_stop_stress_usd": money(row["adverse"]),
        }
        for coin, row in sorted(metrics.items())
    }
    return {
        "gap_pct": float(gap_pct),
        "slip_pct": float(slip_pct),
        "per_coin": per_coin,
        "total_forward_risk_usd": money(total_forward),
        "total_outage_stress_usd": money(total_outage),
        "total_adverse_stop_stress_usd": money(total_adverse),
    }


def pool_snapshot(
    equity_usd: float | None,
    exposure: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Operator-facing summary of the shared-capital pool for /api/risk and Live Trades."""
    cfg = _read_settings(settings)
    mode = cfg["live_allocator"]
    basis = None
    total_cap = None
    emergency_cap = None
    coin_cap = None
    outage_cap = None
    typical_risk = None
    room_trades = None
    risk_used = None
    positions_list = (
        (exposure.get("positions") or []) if isinstance(exposure, Mapping) else []
    )
    stress_error = (exposure or {}).get("stress_error")
    try:
        if stress_error:
            raise ValueError(stress_error)
        stress = adverse_stop_stress_usd(
            positions_list,
            gap_pct=float(cfg["live_pool_disaster_gap_pct"]),
            slip_pct=float(cfg["live_pool_stop_slip_pct"]),
            cost_bps=float(cfg["live_pool_remaining_cost_bps"]),
        )
    except (ValueError, KeyError, ArithmeticError):
        stress_error = stress_error or "exposure_unverified"
        stress = {
            "per_coin": {},
            "total_forward_risk_usd": None,
            "total_outage_stress_usd": None,
            "total_adverse_stop_stress_usd": None,
            "slip_pct": cfg["live_pool_stop_slip_pct"],
        }
    if exposure and exposure.get("available") is not False:
        raw_used = exposure.get("total_risk_usd")
        if raw_used is not None:
            risk_used = round(float(raw_used), 2)
    normal_used = (
        stress["total_forward_risk_usd"]
        if not stress_error and stress["total_forward_risk_usd"] is not None
        else risk_used
    )
    if (
        equity_usd is not None
        and math.isfinite(float(equity_usd))
        and float(equity_usd) > 0
    ):
        eq = decimal(equity_usd)
        b = sizing_amount(eq, cfg)
        basis = float(b.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        total_cap = float(
            (eq * decimal(cfg["live_pool_max_total_risk_pct"]) / Decimal(100)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        )
        emergency_cap = float(
            (eq * decimal(cfg["live_pool_max_emergency_risk_pct"]) / Decimal(100)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        )
        coin_cap = float(
            (eq * decimal(cfg["live_pool_max_coin_risk_pct"]) / Decimal(100)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        )
        outage_cap = float(
            (
                eq * decimal(cfg["live_pool_max_outage_coin_risk_pct"]) / Decimal(100)
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        )
        # Typical 1%-risk strategy with 0.1x slippage collar (~1.1% of sizing basis).
        typical_risk = float(
            (b * Decimal("0.011")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        )
        if (
            not stress_error
            and normal_used is not None
            and typical_risk
            and typical_risk > 0
        ):
            normal_rem = max(0.0, total_cap - normal_used)
            room_trades = max(0, int(normal_rem // typical_risk))

    normal_room = (
        round(total_cap - normal_used, 2)
        if total_cap is not None and normal_used is not None and not stress_error
        else None
    )
    emergency_room = (
        round(emergency_cap - stress["total_adverse_stop_stress_usd"], 2)
        if emergency_cap is not None and not stress_error and stress["total_adverse_stop_stress_usd"] is not None
        else None
    )

    return {
        "allocator": mode,
        "active": mode == "pool",
        "sizing_share_pct": cfg["live_pool_sizing_share_pct"],
        "sizing_anchor_usd": cfg["live_pool_sizing_anchor_usd"],
        "sizing_max_share_pct": cfg["live_pool_sizing_max_share_pct"],
        "sizing_basis_usd": basis,
        "min_order_usd": cfg["live_pool_min_order_usd"],
        "exit_min_usd": cfg["live_pool_exit_min_usd"],
        "max_trade_risk_pct": cfg["live_pool_max_trade_risk_pct"],
        "max_coin_risk_pct": cfg["live_pool_max_coin_risk_pct"],
        "max_outage_coin_risk_pct": cfg["live_pool_max_outage_coin_risk_pct"],
        "max_total_risk_pct": cfg["live_pool_max_total_risk_pct"],
        "max_emergency_risk_pct": cfg["live_pool_max_emergency_risk_pct"],
        "total_risk_limit_usd": total_cap,
        "emergency_risk_limit_usd": emergency_cap,
        "coin_risk_limit_usd": coin_cap,
        "outage_coin_risk_limit_usd": outage_cap,
        "total_risk_used_usd": risk_used,
        "normal_risk_used_usd": normal_used,
        "normal_room_usd": normal_room,
        "emergency_risk_used_usd": stress["total_adverse_stop_stress_usd"],
        "emergency_room_usd": emergency_room,
        "typical_trade_risk_usd": typical_risk,
        "estimated_room_trades": room_trades,
        "stress_error": stress_error,
        "gap_pct": cfg["live_pool_disaster_gap_pct"],
        "remaining_cost_bps": cfg["live_pool_remaining_cost_bps"],
        "stress_room_usd": emergency_room,
        "outage_stress_usd": stress["total_outage_stress_usd"],
        "adverse_stop_stress_usd": stress["total_adverse_stop_stress_usd"],
        "adverse_stop_slip_pct": stress["slip_pct"],
        "per_coin_stress": stress["per_coin"],
    }
