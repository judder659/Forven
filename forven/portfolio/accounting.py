"""Read-only close coverage and independent marked-wallet reconciliation.

All event amounts are signed changes in wallet dollars. No cash flow is inferred
from an equity curve reconstructed from the same trade ledger.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from typing import Any

from forven.portfolio.models import identity
from forven.portfolio.sizing import ZERO, decimal, fmt, positive

COMPONENTS = (
    "realized",
    "fees",
    "rebates",
    "funding",
    "settlement",
    "adjustment",
    "external",
    "transfer",
)


@dataclass(frozen=True)
class Balance:
    network: str
    wallet: str
    at_ms: int
    equity: Decimal
    unrealized: Decimal
    carry: Decimal
    complete: bool


@dataclass(frozen=True)
class CashEvent:
    network: str
    wallet: str
    at_ms: int
    event_id: str
    kind: str
    amount: Decimal
    transfer_id: str = ""
    reference: str = ""


def reconcile(
    opening: Sequence[Balance],
    closing: Sequence[Balance],
    events: Iterable[CashEvent],
    *,
    precision: Decimal,
    history_complete: bool,
) -> dict[str, Any]:
    # Never round away an unmatched flow in a large account.
    with localcontext() as ctx:
        ctx.prec = 120
        return _reconcile(
            opening,
            closing,
            events,
            precision=precision,
            history_complete=history_complete,
        )


def _reconcile(
    opening: Sequence[Balance],
    closing: Sequence[Balance],
    events: Iterable[CashEvent],
    *,
    precision: Decimal,
    history_complete: bool,
) -> dict[str, Any]:
    """Reconcile a half-open UTC interval across a fixed set of wallets.

    Unrealized and carry here are disjoint components of marked equity. When a
    venue mark includes carry the caller must split it or declare the gap.
    """

    def index(rows: Sequence[Balance]) -> dict[str, Balance]:
        result = {row.wallet: row for row in rows}
        if not result or len(result) != len(rows) or not all(result):
            raise ValueError("wallet_scope")
        if len({row.at_ms for row in rows}) != 1:
            raise ValueError("unaligned_marks")
        return result

    start, end = index(opening), index(closing)
    first, last = opening[0].at_ms, closing[0].at_ms
    network = opening[0].network
    if (
        first >= last
        or start.keys() != end.keys()
        or not network
        or any(row.network != network for row in (*opening, *closing))
    ):
        raise ValueError("window_scope")
    tolerance = positive(precision)
    missing = set()
    if history_complete is not True:
        missing.add("history_incomplete")
    if not all(row.complete is True for row in (*opening, *closing)):
        missing.add("mark_incomplete")
    seen: dict[tuple[str, str, str], CashEvent] = {}
    transfers: dict[str, list[CashEvent]] = defaultdict(list)
    totals = dict.fromkeys(COMPONENTS, ZERO)
    by_wallet = {w: dict.fromkeys(COMPONENTS, ZERO) for w in start}
    for event in events:
        if (
            event.network != network
            or event.wallet not in start
            or not first <= event.at_ms < last
        ):
            raise ValueError("event_scope")
        if not event.event_id or event.kind not in totals:
            raise ValueError("invalid_event")
        key = event.wallet, event.kind, event.event_id
        if key in seen:
            if seen[key] != event:
                raise ValueError("conflicting_event")
            continue
        seen[key] = event
        amount = decimal(event.amount)
        if event.kind == "transfer":
            if not event.transfer_id:
                missing.add("transfer_unmatched")
            transfers[event.transfer_id].append(event)
        if event.kind == "adjustment" and not event.reference:
            missing.add("adjustment_unexplained")
        totals[event.kind] += amount
        by_wallet[event.wallet][event.kind] += amount
    for pair in transfers.values():
        if (
            len(pair) != 2
            or pair[0].wallet == pair[1].wallet
            or pair[0].amount != -pair[1].amount
        ):
            missing.add("transfer_unmatched")

    def change(name: str) -> Decimal:
        return sum(
            (
                decimal(getattr(end[w], name)) - decimal(getattr(start[w], name))
                for w in start
            ),
            ZERO,
        )

    wallet = change("equity") - totals["external"]
    observed = (
        change("unrealized")
        + change("carry")
        + sum((v for k, v in totals.items() if k not in {"external", "transfer"}), ZERO)
    )
    residual = wallet - observed
    available = not missing
    individual = []
    for name, flows in by_wallet.items():

        def delta(field: str) -> Decimal:
            return decimal(getattr(end[name], field)) - decimal(
                getattr(start[name], field)
            )

        # The aggregate eliminates internal transfers. Each wallet must also
        # tie independently, even if equal and opposite errors cancel out.
        net = delta("equity") - flows["external"] - flows["transfer"]
        linked = (
            delta("unrealized")
            + delta("carry")
            + sum(
                (v for k, v in flows.items() if k not in {"external", "transfer"}), ZERO
            )
        )
        individual.append(
            {
                "wallet_net_usd": fmt(net) if available else None,
                "explained_usd": fmt(linked) if available else None,
                "residual_usd": fmt(net - linked) if available else None,
                "transfer_usd": fmt(flows["transfer"]),
                "external_usd": fmt(flows["external"]),
            }
        )
        if available and abs(net - linked) > tolerance:
            missing.add("wallet_residual")
    if available and abs(residual) > tolerance:
        missing.add("unexplained_residual")
    return {
        "network": network,
        "wallets": len(start),
        "from_ms": first,
        "to_ms": last,
        "events": len(seen),
        "by_wallet": individual,
        "reconciled": not missing,
        "reasons": sorted(missing),
        "components_usd": {key: fmt(value) for key, value in totals.items()},
        "unrealized_change_usd": fmt(change("unrealized")),
        "carry_change_usd": fmt(change("carry")),
        "precision_usd": fmt(tolerance),
        "wallet_net_usd": fmt(wallet) if available else None,
        "explained_usd": fmt(observed) if available else None,
        "residual_usd": fmt(residual) if available else None,
    }


def _amount(value: object) -> Decimal | None:
    try:
        return decimal(value)
    except ValueError:
        return None


def _coverage(rows: list[dict[str, Any]]) -> dict[str, Any]:
    verified = [row for row in rows if row["evidence"] == "verified"]
    modeled = [row for row in rows if row["evidence"] == "modeled"]

    def total(group: list[dict], key: str) -> str | None:
        values = [_amount(r[key]) for r in group]
        if not values or None in values:
            return None
        return fmt(sum(values, ZERO))

    def winners(group: list[dict]) -> int:
        return sum((_amount(row["desk_usd"]) or ZERO) > 0 for row in group)

    return {
        "closes": len(rows),
        "verified": len(verified),
        "modeled": len(modeled),
        "unknown": len(rows) - len(verified) - len(modeled),
        "positive": winners(rows),
        "positive_verified": winners(verified),
        "desk_usd": total(rows, "desk_usd"),
        "verified_usd": total(verified, "net_usd"),
        "modeled_usd": total(modeled, "net_usd"),
        "matched_desk_usd": total(verified, "desk_usd"),
        "notional_usd": total(rows, "notional_usd"),
        "verified_notional_usd": total(verified, "notional_usd"),
        "risk_usd": total(rows, "risk_usd"),
        "verified_risk_usd": total(verified, "risk_usd"),
        "missing_risk": sum(row["risk_usd"] is None for row in rows),
        "missing_notional": sum(row["notional_usd"] is None for row in rows),
    }


def audit_closes(
    conn: sqlite3.Connection,
    start: datetime,
    end: datetime,
    *,
    wallet: str | None = None,
    network: str | None = None,
    statement_wallets: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Include inactive strategies. Recheck stored receipts, never run a cost sweep.

    The default scope is all live rows of the local profile. Only positive
    historical attribution permits narrowing a report to a network and wallet.
    """
    from forven import probation_costs
    from forven.live_attribution import _attribute_costs, _parse_json_dict, _parse_ts
    from forven.trade_accounting import net_pnl_sql

    if (
        not start.tzinfo
        or not end.tzinfo
        or start >= end
        or bool(wallet or statement_wallets) != bool(network)
        or (wallet is not None and statement_wallets is not None)
        or (statement_wallets is not None and not statement_wallets)
    ):
        raise ValueError("invalid_audit_scope")
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    # Only strict submissions contain an independent wallet binding at order time.
    # A legacy trade without a network cannot be placed in a network-specific report.
    submissions = {
        str(row[0]): row[1]
        for row in conn.execute(
            """SELECT s.trade_id, s.account_tag FROM portfolio_strict_submissions s
               JOIN trades t ON t.id = s.trade_id WHERE t.status='CLOSED'
               AND datetime(t.closed_at) BETWEEN datetime(?) AND datetime(?)""",
            (start.isoformat(), end.isoformat()),
        )
    }
    cursor = conn.execute(
        f"""SELECT *, {net_pnl_sql()} AS desk_usd FROM trades
            WHERE status='CLOSED' AND lower(execution_type)='live'
              AND datetime(closed_at) BETWEEN datetime(?) AND datetime(?)
            ORDER BY closed_at DESC, id DESC""",
        (start.isoformat(), end.isoformat()),
    )
    cursor.row_factory = sqlite3.Row
    by_strategy: dict[str, list[dict]] = defaultdict(list)
    unattributed = 0
    aliases: dict[str, tuple[str | None, str | None]] = {}
    for raw in cursor:
        trade = dict(raw)
        when = _parse_ts(trade["closed_at"])
        if when is None or not start <= when < end:
            continue
        sd = _parse_json_dict(trade["signal_data"])
        owner = sd.get("netting_account")
        strict = submissions.get(str(trade["id"]))
        # This table is used exclusively for mainnet submissions. Preserve a
        # distinct namespace for older evidence where only a book hash exists.
        source_network = "mainnet" if strict else sd.get("portfolio_network")
        if source_network not in ("mainnet", "testnet"):
            source_network = None
        token = strict or (owner if isinstance(owner, str) else None)
        alias = (
            identity("signed" if strict else "historical", source_network, token)[:16]
            if token and source_network
            else None
        )
        aliases[str(trade["id"])] = (source_network, alias)
        if network:
            if source_network and source_network != network:
                continue
            if not alias or (wallet and not owner):
                unattributed += 1
                continue
            if (wallet and owner != wallet) or (
                statement_wallets and alias not in statement_wallets
            ):
                continue
        by_strategy[trade["strategy_id"] or trade["strategy"] or "unknown"].append(
            trade
        )

    trades: list[dict] = []
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    report_costs = probation_costs.report_receipt_reader(conn)
    for sid, members in by_strategy.items():
        probation_costs.attach(conn, sid, members, receipts_only=True)
        stored = probation_costs._stored(conn, sid)
        for trade in members:
            sd = _parse_json_dict(trade["signal_data"])
            # Match the dashboard's archive coverage without changing the
            # receipts used by admission, sizing or probation decisions.
            if sd.get("netting_account") and "verified_costs" not in trade:
                receipt = report_costs(trade["id"], sid, trade["asset"])
                if receipt:
                    trade["verified_costs"] = _parse_json_dict(receipt)
            costs = _attribute_costs(trade, sd, live=True, now=end)
            evidence = {
                "verified_venue_costs": "verified",
                "reconciled_modeled_fees": "modeled",
            }.get(costs.get("cost_basis"), "unknown")
            reason = costs.get("exclusion")
            if reason == "unverified_costs" and sd.get("netting_account"):
                if str(trade["id"]) not in stored:
                    reason = "receipt_missing"
                else:
                    reason = (
                        "receipt_changed"
                        if trade.get("cost_source")
                        else "receipt_unverifiable"
                    )
            entry, units = (
                _amount(trade.get("fill_entry_price")),
                _amount(trade["size"]),
            )
            basis = _amount(sd.get("sizing_stop_price"))
            valid = entry is not None and units is not None and min(entry, units) > 0
            desk, net = _amount(trade["desk_usd"]), _amount(costs.get("pnl_usd"))
            sizing = sd["sizing"] if isinstance(sd.get("sizing"), dict) else {}
            probation = sd.get("probation") or sizing.get("probation")
            stage = (
                "probation"
                if isinstance(probation, dict)
                else sd.get("portfolio_stage") or "unknown"
            )
            family = sd.get("portfolio_family") or "unknown"
            source_network, alias = aliases[str(trade["id"])]
            row = {
                "network": source_network,
                "wallet_alias": alias,
                "trade_id": str(trade["id"]),
                "strategy_id": sid,
                "asset": trade["asset"],
                "closed_at": trade["closed_at"],
                "stage": str(stage),
                "family": str(family),
                "evidence": evidence,
                "reason": reason,
                "desk_usd": fmt(desk) if desk is not None else None,
                "net_usd": fmt(net) if net is not None else None,
                "notional_usd": fmt(entry * units) if valid else None,
                "risk_usd": fmt(abs(entry - basis) * units)
                if valid and basis and basis > 0
                else None,
            }
            trades.append(row)
            for name in ("stage", "family", "asset", "evidence"):
                groups[name, row[name] or "unknown"].append(row)
    trades.sort(key=lambda r: (r["closed_at"], r["trade_id"]), reverse=True)
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "network": network or "all",
        "scope": "statement wallets"
        if statement_wallets
        else "selected wallet"
        if wallet
        else "all live books",
        "unattributed": unattributed,
        **_coverage(trades),
        "groups": [
            {"dimension": k, "name": v, **_coverage(members)}
            for (k, v), members in sorted(groups.items())
        ],
        "trades": trades,
        "attribution_complete": bool(trades)
        and not unattributed
        and all(t["evidence"] == "verified" for t in trades),
    }


def sizing_impact(rows: Iterable[dict]) -> dict[str, Any]:
    """Audit historical requests at identical fill and initial stop prices."""
    matched = increased = exceeded = below = missing = 0
    wanted = actual = ZERO
    for trade in rows:
        try:
            sd = trade["signal_data"]
            stage = sd.get("probation") or sd.get("sizing", {}).get("probation")
            fraction = positive(stage["size_pct"]) / 100
            prior = positive(
                stage.get("authorized_units", stage.get("probation_units"))
            )
            filled = positive(trade["size"])
            price = positive(trade["fill_entry_price"])
            initial = positive(sd["sizing_stop_price"])
            reference = positive(sd["sizing_reference_price"])
            if fraction > 1 or positive(sd["sizing_submitted_units"]) != filled:
                raise ValueError("size_changed")
        except (ValueError, TypeError, AttributeError, KeyError):
            missing += 1
            continue
        matched += 1
        increased += int(filled > prior)
        exceeded += int(filled * fraction > prior)
        below += int(prior * reference < 10)
        wanted += abs(price - initial) * prior
        actual += abs(price - initial) * filled
    return {
        "comparable": matched,
        "missing": missing,
        "increased": increased,
        "above_full": exceeded,
        "below_minimum": below,
        "requested_mean_usd": fmt(wanted / matched) if matched else None,
        "filled_mean_usd": fmt(actual / matched) if matched else None,
    }
