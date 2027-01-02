"""Account-bound live approvals. No strategy is authorized by an absent trial."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

from forven.paper_integrity import increase_hold
from forven.portfolio.models import identity
from forven.portfolio.pool_receipts import (
    APPROVALS,
    TRIALS,
    account,
    kv,
    reporting_stages as reporting_stages,
)

EXCEPTIONS = "forven:normal_size_exceptions"
POLICY = "forven:paper_policy"


def write(conn: sqlite3.Connection, key: str, value: dict) -> None:
    if not conn.in_transaction:
        raise ValueError("admission_transaction_required")
    conn.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (
            key,
            json.dumps(value, allow_nan=False),
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def version(row: dict[str, Any]) -> str:
    return identity(
        "pool-strategy-v1",
        {
            k: row.get(k)
            for k in (
                "id",
                "symbol",
                "timeframe",
                "params",
                "type",
                "source",
                "source_ref",
                "runtime_type",
                "compatible_regimes",
                "base_id",
                "pinned_backtest_id",
            )
        },
    )


def admission_record(conn: sqlite3.Connection, sid: str) -> tuple[dict, dict, dict]:
    """Read the account-bound admission for review. Only checked() verifies execution authority."""
    grant = kv(conn, APPROVALS).get(sid)
    if not grant or grant.get("scope") != account(conn):
        raise ValueError("approval_missing_or_account_changed")
    r = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
    if (
        not r
        or r["stage"] not in ("live_graduated", "deployed", "live")
        or not grant.get("proof")
        or version(dict(r)) != grant["version"]
        or r["stage_changed_at"] != grant["stage_at"]
    ):
        raise ValueError("approved_version_changed")
    p = conn.execute(
        "SELECT * FROM strategy_probation WHERE strategy_id=?", (sid,)
    ).fetchone()
    if (
        not p
        or p["state"] not in ("active", "graduated")
        or json.loads(p["bypassed_json"]) != []
    ):
        raise ValueError("approval_inactive")
    event = conn.execute(
        """SELECT id FROM strategy_events WHERE strategy_id=? AND from_state IS NOT to_state
        ORDER BY id DESC LIMIT 1""",
        (sid,),
    ).fetchone()
    if not event or event[0] != grant.get("event"):
        raise ValueError("approval_event_changed")
    return grant, dict(r), dict(p)


def _checked_contract(conn: sqlite3.Connection, sid: str) -> tuple[dict, dict]:
    """Verify deployed scope, contract, stage instance and original event at use."""
    from forven.strategies.execution_contract import execution_binding

    grant, r, _ = admission_record(conn, sid)

    binding, error = execution_binding(dict(r), read_conn=conn)
    if error or not binding or identity(binding) != grant["contract"]:
        raise ValueError("approved_contract_changed")
    return grant, binding


def checked(conn: sqlite3.Connection, sid: str) -> dict[str, Any]:
    return _checked_contract(conn, sid)[0]


def policy(conn: sqlite3.Connection) -> dict:
    from forven.paper_policy import normalize_policy

    return normalize_policy(kv(conn, POLICY))


def equity(conn: sqlite3.Connection) -> Any:
    from forven.portfolio.book import current_equity

    data = kv(conn, "daemon_state")["exchange_account"]
    return current_equity(
        conn,
        network=data["network"],
        account_scope=data["account_scope"],
        now_ms=time.time_ns() // 1_000_000,
        netted=True,
    )


class LotUnavailable(ValueError):
    """A read-only check has no fresh local market precision."""


def _venue_url(conn: sqlite3.Connection) -> str:
    from forven.exchange import hyperliquid as hl

    network = kv(conn, "daemon_state")["exchange_account"]["network"]
    return {"testnet": hl.constants.TESTNET_API_URL, "mainnet": hl.constants.MAINNET_API_URL}[network]


def lot(sid: str) -> str:
    """Use only previously observed precision on status, fleet and watchdog reads."""
    from forven.db import kv_read_scope
    from forven.exchange import hyperliquid as hl

    with kv_read_scope() as conn:
        row = conn.execute(
            "SELECT symbol FROM strategies WHERE id=?", (sid,)
        ).fetchone()
        key = _venue_url(conn).rstrip("/")
    if not row:
        raise ValueError("Strategy unavailable")
    age = time.monotonic() - hl._SZ_DECIMALS_AT.get(key, float("-inf"))
    coin = str(row[0]).strip().upper().split("/")[0].split("-")[0]
    places = hl._SZ_DECIMALS_CACHE.get(key, {}).get(coin)
    if (type(places) is not int or not 0 <= places <= 6
            or not 0 <= age < hl._SZ_DECIMALS_MAX_AGE_SECONDS):
        raise LotUnavailable("Refresh the market lot size on the strategy page.")
    return str(10.0 ** -places)


def offer(
    conn: sqlite3.Connection, sid: str, step: str | None = None, *, refresh: bool = False,
) -> dict:
    """Structural preview only. A fresh signal still needs all portfolio gates."""
    from forven import paper_policy, shared_pool
    from forven.db import kv_read_scope
    from forven.execution_results import kernel_terms_match, paper_costs_complete
    from forven.portfolio.sizing import positive
    from forven.strategies.execution_contract import execution_binding

    settings = kv(conn, "forven:settings")
    row = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
    if (
        not shared_pool.pool_active(settings)
        or not row
        or row["stage"] not in ("paper", "paper_trading")
    ):
        raise ValueError("Shared-capital paper strategy required")
    scope = account(conn)
    eq = equity(conn)
    contract, error = execution_binding(dict(row), read_conn=conn)
    if error or not contract or not contract.get("result_id"):
        raise ValueError("Verified execution contract unavailable")
    coin = str(row["symbol"]).split("/")[0].upper()
    trade = conn.execute(
        """SELECT * FROM trades WHERE (strategy_id=? OR strategy=?)
      AND COALESCE(NULLIF(strategy_id,''),strategy)=? AND execution_type='paper'
      AND status='CLOSED' AND opened_at>=? AND asset=? AND timeframe=?
      ORDER BY closed_at DESC,id DESC LIMIT 1""",
        (sid, sid, sid, row["stage_changed_at"], coin, row["timeframe"]),
    ).fetchone()
    if not trade:
        raise ValueError("No settled paper signal on this market")
    trade = dict(trade)
    sd = json.loads(trade["signal_data"])
    if (
        not isinstance(sd, dict)
        or sd.get("kernel_managed") != 1 or sd.get("pnl_is_equity_fraction") != 1
        or sd.get("validation_result_id") != contract["result_id"]
        or sd.get("validation_timeframe", row["timeframe"]) != row["timeframe"]
        or not kernel_terms_match(trade, sd, contract)
        or not paper_costs_complete(sd, trade=trade)
        or sd.get("entry_finalization_state") != "finalized_direct"
        or trade["pnl_usd"] is None
    ):
        raise ValueError("Unverified paper signal or execution version")
    side = trade["direction"].lower()
    ref = positive(sd.get("price") or trade["entry_price"])
    if not sd.get("stop_loss_price"):
        raise ValueError("Missing stop price on the latest paper signal.")
    stop = positive(sd["stop_loss_price"])
    target = positive(sd["take_profit_price"]) if sd.get("take_profit_price") else None
    sign = {"long": 1, "short": -1}[side]
    distance = positive(sign * (ref - stop) / ref)
    fraction = positive(sd["kernel_requested_size_fraction"])
    leverage = positive(trade["leverage"])
    if fraction > 1 or (target and sign * (target - ref) <= 0):
        raise ValueError("Invalid kernel allocation or target")
    effective = shared_pool._read_settings(settings)
    # Rounding down cannot rescue an order below the minimum. Still return
    # a "neither fits" preview without requesting unnecessary market data.
    ceiling = shared_pool.sizing_amount(eq, effective) * leverage * fraction
    if step is None and ceiling >= positive(effective["live_pool_min_order_usd"]):
        with kv_read_scope(connection=conn):
            try:
                step = lot(sid)
            except LotUnavailable:
                if not refresh or conn.in_transaction:
                    raise
                from forven.scanner import _live_size_step

                # Warm the exact network's cache outside the writer. Neither
                # a network failure nor a static fallback confirms precision.
                _live_size_step(coin, _venue_url(conn))
                return offer(conn, sid)
        if not step:
            raise LotUnavailable("Market lot size unavailable")
        # Nothing from before the potentially slow precision lookup may
        # replace the account or policy used for the executable quote.
        return offer(conn, sid, step)
    if step is not None:
        positive(step)
    pol = policy(conn)
    quote = paper_policy.structural_trial_fit(
        equity_usd=eq,
        stop_dist_pct=distance,
        requested_fraction=fraction,
        reference=ref,
        size_step=step,
        leverage=leverage,
        side=side,
        take_profit_dist_pct=abs(target - ref) / ref if target else None,
        policy=pol,
        pool_settings=settings,
    )
    if step is None and quote["fit"] != "neither_fits":
        raise LotUnavailable("Market lot size unavailable")
    quote.update(
        strategy_id=sid,
        strategy_version=identity(
            version(dict(row)), row["stage_changed_at"], contract
        ),
        account_scope=scope,
        policy_version=pol["version_id"],
        paper_since=row["stage_changed_at"],
        result_id=contract["result_id"],
        signal_id=trade["id"],
        step=step,
        side=side,
        asset=coin,
        equity_usd=float(eq),
        contract=identity(contract),
    )
    # Bind every displayed amount, the exact sizing inputs and the current
    # limits, even when two settings revisions produce the same tier.
    quote["terms"] = identity("trial-offer-v2", quote, effective, trade)
    if quote["fit"] == "normal_only":
        # A one-cycle exception is confirmed separately, before eligibility
        # can be positive. Corrections to older evidence invalidate it too.
        from forven import probation

        evidence = probation._evidence_version(
            row, contract, coin, probation._paper_rows(conn, sid, coin),
            probation._admission_sources(conn, sid, contract),
        )
        quote["normal_terms"] = quote["terms"] = identity(quote["terms"], evidence)
        try:
            exc = exception(conn, sid, quote)
        except ValueError:
            pass
        else:
            quote["exception_id"] = exc["exception_id"]
            quote["terms"] = identity(quote["normal_terms"], exc["exception_id"])
    return quote


def exception(conn: sqlite3.Connection, sid: str, terms: dict) -> dict:
    from forven.portfolio.book import timestamp
    from forven.portfolio.sizing import positive

    rec = kv(conn, EXCEPTIONS).get(sid) or {}
    now = time.time_ns() // 1_000_000
    if (
        not rec
        or rec.get("revoked_at")
        or rec.get("consumed_at")
        or not terms.get("normal_terms")
        or rec.get("terms") != terms["normal_terms"]
        or rec.get("strategy_id") != sid
        or not (timestamp(rec["granted_at"]) <= now < timestamp(rec["expires_at"]))
        or any(
            rec.get(k) != terms[k]
            for k in ("strategy_version", "account_scope", "policy_version")
        )
        or positive(rec["max_loss_usd"]) != positive(terms["normal_stress_risk_usd"])
    ):
        raise ValueError(
            "Choose normal size explicitly for the current account, version and loss estimate"
        )
    return rec


def authorize(
    conn: sqlite3.Connection, sid: str, quote: dict
) -> tuple[float, dict | None]:
    if quote["fit"] == "normal_only":
        return 100.0, exception(conn, sid, quote)
    if quote["fit"] != "trial_fits":
        raise ValueError(quote.get("reason") or "No safe trial size. Remain in paper.")
    tier = quote["recommended_tier_pct"]
    if type(tier) not in (int, float) or not 0 < tier < 100:
        raise ValueError("A trial requires a reduced size or a normal-size exception.")
    return float(tier), None


def _pending_evidence(conn: sqlite3.Connection, sid: str, quote: dict, at: str, proof: str) -> str:
    """Recheck the original paper period and its selection evidence until independent settlement."""
    from forven import probation

    start, end = probation._parse_ts(quote["paper_since"]), probation._parse_ts(at)
    if not start or not end or start > end:
        raise ValueError("Invalid paper admission period")
    rows = []
    for raw in probation._paper_rows(conn, sid, quote["asset"]):
        row = dict(raw)
        sd = probation._json(row["signal_data"], {})
        opened, closed = probation._parse_ts(row["opened_at"]), probation._parse_ts(row["closed_at"])
        if (opened and opened >= start and closed and closed <= end and probation._paper_candidate(row, sd)
                and sd.get("validation_result_id") == quote["result_id"]):
            rows.append(row)
    sources = probation._admission_sources(conn, sid, quote, pending_trial=True)
    return identity("pending-trial-v1", sid, quote, at, proof, rows, sources)


def register(
    conn: sqlite3.Connection, sid: str, quote: dict, at: str, actor: str, proof: str
) -> None:
    """Called only inside the admission writer, after the transition event."""
    size, exc = authorize(conn, sid, quote)
    row = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
    event = conn.execute(
        "SELECT max(id) FROM strategy_events WHERE strategy_id=?", (sid,)
    ).fetchone()[0]
    grants = kv(conn, APPROVALS)
    trials = kv(conn, TRIALS)
    grants[sid] = {
        "scope": quote["account_scope"],
        "version": version(dict(row)),
        "event": event,
        "proof": proof,
        "paper_evidence": _pending_evidence(conn, sid, quote, at, proof),
        "stage_at": at,
        "contract": quote["contract"],
        "kind": "trial",
        "size_pct": size,
        "terms": quote["terms"],
    }
    trials[sid] = {
        "strategy_id": sid,
        "tier_pct": size,
        "entered_at": at,
        "actor": actor,
        "state": "pending_trial",
        "completed_cycles": 0,
        "required_cycles": 1 if exc else policy(conn)["first_live_cycles"],
        "policy_version": quote["policy_version"],
        "normal_exception_id": exc["exception_id"] if exc else None,
        "offer": quote,
    }
    write(conn, TRIALS, trials)
    write(conn, APPROVALS, grants)
    checked(conn, sid)


def _validate_trial(conn: sqlite3.Connection, sid: str, grant: dict, rec: dict) -> None:
    """Apply the same admission and receipt checks at settlement and at use."""
    if not isinstance(rec, dict) or rec.get("strategy_id") != sid or grant["kind"] != "trial":
        raise ValueError("Missing first-live authorization")
    quote = rec["offer"]
    if (
        grant["terms"] != quote["terms"]
        or grant["scope"] != quote["account_scope"]
        or grant["stage_at"] != rec["entered_at"]
        or grant["size_pct"] != rec["tier_pct"]
        or rec["tier_pct"] != quote["recommended_tier_pct"]
        or rec["policy_version"] != quote["policy_version"]
        or quote["contract"] != grant["contract"]
    ):
        raise ValueError("Trial authorization changed")
    required, completed = rec["required_cycles"], rec["completed_cycles"]
    receipts = rec.get("receipts", [])
    if (type(required) is not int or type(completed) is not int or not 0 <= completed <= required <= 5
            or not required or not isinstance(receipts, list) or len(receipts) != completed
            or (completed and identity(receipts) != rec.get("settlement"))
            or (not completed and rec.get("settlement"))):
        raise ValueError("Invalid trial cycle count")
    if rec["state"] == "pending_trial":
        if grant.get("paper_evidence") != _pending_evidence(conn, sid, quote, rec["entered_at"], grant["proof"]):
            raise ValueError("Trial admission evidence changed. Review the original paper record.")
        pol = policy(conn)
        if rec["policy_version"] != pol["version_id"]:
            raise ValueError("Trial policy changed")
        if rec["normal_exception_id"] != quote.get("exception_id") or required != (
            1 if rec["normal_exception_id"] else pol["first_live_cycles"]
        ):
            raise ValueError("Trial exception or required cycles changed")


def permission(conn: sqlite3.Connection, sid: str) -> tuple:
    grant, contract = _checked_contract(conn, sid)
    # Also runs during the final order-size recheck. A retained 100% grant
    # can supersede a smaller historical probation tier.
    if hold := increase_hold(conn, sid):
        raise ValueError(hold)
    rec = kv(conn, TRIALS).get(sid)
    if grant.get("kind") == "retained" and grant["size_pct"] == 100 and not rec:
        return None, 1.0, None
    _validate_trial(conn, sid, grant, rec)
    quote = rec["offer"]
    required, completed = rec["required_cycles"], rec["completed_cycles"]
    # Use settlement's population even for the first cycle. An ambiguous
    # opening time cannot hide an outstanding close. Later full-size trades
    # must not replace earlier trials after graduation.
    pending = rec["state"] == "pending_trial"
    trades = cycles(conn, sid, rec["entered_at"], limit=completed + int(pending))
    if len(trades) != completed or (pending and completed == required):
        raise ValueError("Waiting for verified settlement of the prior cycle")
    if completed:
        # A stored hash proves only what was seen at settlement. Rebuild
        # those cycles from the current local book and exact IOC receipts.
        receipts = _cycle_receipts(conn, trades, contract, rec)
        if receipts != rec["receipts"]:
            raise ValueError("Trial settlement changed. Review the original receipts.")
    if rec["state"] == "verified" and rec.get("verified_at") and completed == required:
        return None, 1.0, None
    if rec["state"] != "pending_trial":
        raise ValueError("Trial needs review")
    size, exc = authorize(conn, sid, quote)
    if size != grant["size_pct"] or (
        exc and exc["exception_id"] != rec["normal_exception_id"]
    ):
        raise ValueError("Trial amount or exception changed")
    return (
        None,
        size / 100,
        {
            "first_live_trial": True,
            "state": "pending_trial",
            "size_pct": size,
            "required_cycles": rec["required_cycles"],
            "completed_cycles": completed,
            "max_loss_usd": exc["max_loss_usd"] if exc else None,
        },
    )


def cycles(
    conn: sqlite3.Connection, sid: str, since: str | None = None, *, limit: int | None = None,
) -> list[dict]:
    from forven import probation, probation_costs
    from forven.portfolio.sizing import decimal, positive

    trades = probation.live_trades(sid, since, conn=conn)[:limit]
    probation_costs.attach(conn, sid, trades, receipts_only=True)
    for trade in trades:
        try:
            sd = json.loads(trade["signal_data"])
            if not isinstance(sd, dict):
                continue
            receipt = trade.get("verified_costs")
            if receipt:
                trade["net_pnl_usd"] = float(decimal(receipt["net_usd"]))
                trade["actual_cost_usd"] = float(
                    decimal(receipt["fees_usd"]) + decimal(receipt["funding_usd"])
                )
            fee = sd.get("fee_bps")
            if fee is None and isinstance(sd.get("execution_assumptions"), dict):
                fee = sd["execution_assumptions"].get("fee_bps")
            if fee is not None:
                trade["modeled_cost_usd"] = float(
                    positive(fee)
                    * (
                        positive(trade["fill_entry_price"])
                        + positive(trade["fill_exit_price"])
                    )
                    * positive(trade["size"])
                    / 10000
                )
        except (TypeError, ValueError, KeyError, ArithmeticError):
            continue
    return trades


def _check_trial_order(ack: dict, trade: dict, sd: dict, after: int) -> None:
    """Match the committed IOC to its own leverage claim, wire terms and fill."""
    import math

    from forven.portfolio.book import timestamp
    from forven.portfolio.execution import clean_receipt, price_hold
    from forven.portfolio.guards import entry_identity
    from forven.portfolio.models import Quote
    from forven.portfolio.sizing import positive

    receipt = json.loads(ack["receipt"])
    if not isinstance(receipt, dict) or clean_receipt(receipt) != receipt:
        raise ValueError("Unreadable IOC receipt")
    ack["receipt"] = receipt  # Preserve the full parsed evidence in the settlement digest.
    # The writer reserves the order before acquiring the signer. Its wire
    # timestamp can be later, including after a wait or confirmed rate limit.
    wire = receipt.get("submitted_ms")
    reply = receipt.get("ack_ms", ack["received_ms"])
    times = (ack["claimed_ms"], ack["confirmed_ms"], ack["submitted_ms"],
             wire, reply, ack["received_ms"], ack["observed_ms"])
    if (
        any(type(at) is not int for at in (*times, ack["context_ms"]))
        or times[0] < after or times != tuple(sorted(times))
        or not ack["claimed_ms"] <= ack["context_ms"] <= ack["submitted_ms"]
        or ack["observed_ms"] > ack["submitted_ms"] + 10_000
        or not ack["observed_ms"] <= timestamp(trade["closed_at"]) <= time.time_ns() // 1_000_000
        or ("opened_at" in trade and timestamp(trade["opened_at"]) > ack["received_ms"])
    ):
        raise ValueError("Trial order timestamps disagree")

    units, price = positive(ack["units"]), positive(ack["price"])
    limit, stop = positive(ack["price_limit"]), positive(ack["stop"])
    worst, upper = positive(ack["worst_price"]), positive(ack["upper_price"])
    mark, reserved = positive(receipt.get("order_mid", price)), positive(ack["reserved_usd"])
    sign = {"long": 1, "short": -1}[ack["side"]]
    # A shared coin may already have higher margin leverage than the
    # strategy. Compare the recorded venue setting when it is available.
    minimum = max(1, math.ceil(float(positive(trade.get("leverage", 1))) - 1e-9))
    if (
        type(ack["leverage"]) is not int or ack["leverage"] < minimum
        or positive(sd.get("exchange_leverage", minimum)) != ack["leverage"]
        or ack["is_cross"] not in (0, 1)
        or not ack["attempt"] or not ack["terms"] or not ack["event_key"]
        or not units == positive(ack["filled"]) == positive(trade["size"]) == positive(receipt.get("filled_units"))
        or not price == positive(trade["fill_entry_price"]) == positive(receipt.get("fill_price"))
        or positive(receipt.get("submitted_units", units)) != units
        or positive(receipt.get("limit", limit)) != limit
        or any(positive(sd[key]) != units for key in ("sizing_submitted_units", "sizing_filled_units", "filled_size")
               if key in sd)
        or ("portfolio_execution" in sd and sd["portfolio_execution"] != receipt)
        or max(price, limit, worst, mark) > upper or units * limit < 10
        or sign * (price - limit) > 0 or sign * (limit - worst) > 0
        or sign * (mark - stop) <= 0 or sign * (price - stop) <= 0
        or positive(sd.get("sizing_stop_price", stop)) != stop
        or reserved != units * sign * (worst - stop)
    ):
        raise ValueError("Trial order terms or fill changed")
    # A direct fill updates the loss denominator from the filled price.
    # Recovery may retain the original conservative reservation instead.
    loss = positive(sd["sizing_loss_at_stop_usd"])
    if not math.isclose(loss, units * sign * (price - stop), rel_tol=1e-9) and not (
        sd.get("entry_finalization_state") in ("finalized_reconciled", "finalized_recovered")
        and math.isclose(loss, reserved, rel_tol=1e-9)
    ):
        raise ValueError("Trial loss at the initial stop disagrees with the order")
    if "portfolio_signal_bar" in sd or "portfolio_timeframe" in sd or "portfolio_execution" in sd:
        if (not {"ack_ms", "order_mid", "submitted_units", "limit"} <= receipt.keys()
                or not sd.get("entry_exchange_client_order_id") or not sd.get("exchange_leverage")):
            raise ValueError("Incomplete scanner IOC receipt")
        if ack["event_key"] != entry_identity(
            account=ack["account_tag"], strategy=ack["strategy_id"], asset=ack["asset"],
            side=ack["side"], data=sd, now_ms=wire,
        ):
            raise ValueError("Trial entry belongs to a different signal")
    if "arrival_quote" in receipt:
        quote = Quote.model_validate(receipt["arrival_quote"])
        if (not quote.at_ms <= quote.received_ms <= wire or receipt.get("quote_age_ms") != wire - quote.at_ms
                or price_hold(quote, buy=sign == 1, limit=limit, stop=stop, upper=upper, target=None)):
            raise ValueError("Trial order conflicts with the arrival quote")


def proof(conn: sqlite3.Connection, t: dict, contract: dict, after: int) -> str:
    from forven.execution_results import kernel_terms_match
    from forven.portfolio.confirmation import scope_id
    from forven.portfolio.sizing import positive, decimal

    sd = json.loads(t["signal_data"])
    if not isinstance(sd, dict):
        raise ValueError("Unverified trade signal")
    oid = sd.get("entry_exchange_order_id")
    account_data = kv(conn, "daemon_state")["exchange_account"]
    if (not oid or type(oid) not in (str, int) or not str(oid).isascii() or not str(oid).isdecimal()
            or str(oid).startswith("0")
            or not 0 < int(oid) < 2**64 or account_data["network"] != "mainnet"):
        raise ValueError("Unverified entry order or network")
    ack = conn.execute(
        """SELECT s.*,a.venue_id,a.units AS filled,a.price,a.received_ms,p.observed_ms,c.strategy_id,
         c.netted,c.account_tag AS context_account,c.decision_id AS decision,a.evidence AS receipt,
         c.scope_id,c.book,c.at_ms AS context_ms,i.event_key,f.attempt,f.terms,f.leverage,f.is_cross,
         f.claimed_ms,f.confirmed_ms,f.worst_price,f.upper_price
         FROM portfolio_strict_submissions s JOIN portfolio_strict_acknowledgements a USING(trade_id)
         JOIN portfolio_first_protection p USING(trade_id) JOIN portfolio_strict_context c USING(trade_id)
         JOIN portfolio_strict_intents i USING(trade_id)
         JOIN portfolio_strict_preflights f USING(trade_id)
         WHERE p.kind='disaster_stop' AND s.trade_id=? AND a.venue_id=?
           AND c.scope_id=? AND c.asset=s.asset AND c.side=s.side AND COALESCE(c.book,'main')=?
           AND c.source='scanner' AND a.stop_id IS NULL AND a.target_id IS NULL
           AND i.refused_ms IS NULL AND f.confirmed_ms IS NOT NULL
           AND f.units=s.units AND f.stop=s.stop AND f.reserved_usd=s.reserved_usd
           AND NOT EXISTS (
               SELECT 1 FROM portfolio_strict_acknowledgements other
               JOIN portfolio_strict_submissions os USING(trade_id)
               WHERE os.account_tag=s.account_tag AND other.venue_id=a.venue_id AND os.trade_id!=s.trade_id
           )""",
        (t["id"], str(oid), scope_id(account_data["account_scope"]), t.get("book") or "main"),
    ).fetchone()
    if not ack:
        raise ValueError("Missing matching IOC acknowledgement")
    ack = dict(ack)
    _check_trial_order(ack, t, sd, after)
    if (
        ack["netted"] != 1 or (ack["book"] or "main") != "main"
        or ack["strategy_id"] != t["strategy_id"]
        or ack["asset"] != t["asset"]
        or ack["side"] != t["direction"]
        or not ack["account_tag"]
        or not ack["client_id"]
        or sd.get("entry_exchange_client_order_id", ack["client_id"]) != ack["client_id"]
        or ack["context_account"] != ack["account_tag"]
        or not ack["decision"]
        or ack["decision_id"] != ack["decision"]
        or sd.get("kernel_managed") != 1
        or not kernel_terms_match(t, sd, contract)
        or any(source == "manual" or source.startswith("bot:") for source in
               (str(sd.get("source") or "").strip().lower(), str(t.get("source") or "").strip().lower()))
        or any(tf != contract["timeframe"] for tf in (t.get("timeframe"), sd.get("validation_timeframe"),
               sd.get("portfolio_timeframe")) if tf and contract.get("timeframe"))
        or sd.get("validation_result_id") != contract.get("result_id")
        or sd.get("portfolio_decision_id") != ack["decision"]
        or sd.get("close_reason")
        not in {"signal", "stop_loss", "take_profit", "trailing_stop", "time_stop"}
        or sd.get("netting_close_mode")
        in {"carried", "kill_switch_flatten", "disaster_stop"}
        or any(
            sd.get(k)
            for k in (
                "close_incomplete",
                "pending_open_reconcile",
                "pending_close_reconcile",
                "emergency_ledger_adjustment",
                "forced_test_signal",
                "paper_test_simulation",
                "fill_persistence_failed",
                "partial_fill",
                "partial_of",
            )
        )
        or not t.get("verified_costs")
        or not t.get("cost_source")
    ):
        raise ValueError(
            "Independent execution, protection or settlement proof missing"
        )
    positive(t["fill_exit_price"])
    positive(t["modeled_cost_usd"])
    decimal(t["actual_cost_usd"])
    for key in ("fees_usd", "funding_usd", "net_usd"):
        decimal(t["verified_costs"][key])
    return identity(t["id"], ack, t["cost_source"], t["verified_costs"])


def _cycle_receipts(conn: sqlite3.Connection, trades: list[dict], contract: dict, rec: dict) -> list[str]:
    from forven.portfolio.book import timestamp

    start = timestamp(rec["entered_at"])
    if not start or any(
        t["asset"] != rec["offer"]["asset"] or not t.get("opened_at")
        or not start <= timestamp(t["opened_at"]) <= timestamp(t["closed_at"]) for t in trades
    ):
        raise ValueError("Trial period or market changed")
    return [proof(conn, t, contract, start) for t in trades]


def settle(sid: str, *, operator: str | None = None) -> bool:
    """The only path from a new execution trial to normal size. Never called by a GET."""
    from forven import probation, paper_policy, live_netting
    from forven.db import get_db, get_db_immediate
    from forven.portfolio.book import timestamp
    from forven.portfolio.ownership import incumbent_hold

    with get_db() as conn:
        rec = kv(conn, TRIALS).get(sid)
        if not isinstance(rec, dict) or rec.get("state") != "pending_trial":
            return False
    try:
        with get_db_immediate(timeout_seconds=1) as conn:
            trials = kv(conn, TRIALS)
            g, contract = _checked_contract(conn, sid)
            _validate_trial(conn, sid, g, rec)
            if (
                rec != trials.get(sid)
                or incumbent_hold()
                or kv(conn, "system_state").get("paused")
            ):
                return False
            p = conn.execute(
                "SELECT state,size_locked FROM strategy_probation WHERE strategy_id=?",
                (sid,),
            ).fetchone()
            if (
                p[0] != "active"
                or p[1]
                or conn.execute(
                    "SELECT 1 FROM trades WHERE strategy_id=? AND status='OPEN' AND execution_type='live'",
                    (sid,),
                ).fetchone()
            ):
                return False
            trades = cycles(conn, sid, rec["entered_at"])
            if not trades or len(trades) > rec["required_cycles"]:
                return False
            coin = rec["offer"]["asset"]
            equity(conn)
            sweep = kv(conn, "forven:live_netting:last_sweep")
            observed = timestamp(sweep["at"])
            state = kv(conn, "daemon_state")
            if (
                not 0 <= time.time_ns() // 1_000_000 - observed <= 60_000
                or observed < timestamp(trades[-1]["closed_at"])
                or timestamp(state["exchange_account"]["synced_at"])
                < timestamp(trades[-1]["closed_at"])
                or not sweep.get("account")
                or sweep["account"] != live_netting._stop_account(False)
                or sweep["network"] != "mainnet"
                or sweep["mismatched"]
                or sweep["confirmed"]
                or sweep["disaster_fired"]
                or conn.execute(
                    "SELECT 1 FROM live_netting_carry_pending WHERE coin=?", (coin,)
                ).fetchone()
                or conn.execute(
                    "SELECT 1 FROM live_netting_carry WHERE coin=? AND units!=0",
                    (coin,),
                ).fetchone()
                or conn.execute(
                    "SELECT 1 FROM live_netting_mismatch WHERE coin=?", (coin,)
                ).fetchone()
            ):
                return False
            from forven.portfolio.guards import open_rows
            from forven.portfolio.protection import shared_stops
            from forven.portfolio.sizing import decimal

            rows = open_rows(conn)
            if shared_stops(
                conn,
                rows,
                sweep=sweep,
                network="mainnet",
                fresh=True,
                carry={},
                expected_account=sweep["account"],
            )[1]:
                return False
            remaining = live_netting.open_rows(coin, connection=conn)
            if live_netting._has_unconfirmed_order(remaining) or decimal(
                sweep["positions"].get(coin, 0)
            ) != sum(decimal(r["size"]) * r["side"] for r in remaining):
                return False
            receipts = _cycle_receipts(conn, trades, contract, rec)
            if len(set(receipts)) != len(receipts) or receipts[
                : rec["completed_cycles"]
            ] != rec.get("receipts", []):
                return False
            rec.update(
                receipts=receipts,
                completed_cycles=len(receipts),
                settlement=identity(receipts),
            )
            trials[sid] = rec
            if len(receipts) < rec["required_cycles"] or not (
                operator or probation.automation_enabled("auto_graduate", conn=conn)
            ):
                write(conn, TRIALS, trials)
                return False
            if paper_policy.evaluate_r_cycle_metrics(trades, policy=policy(conn))[
                "holds"
            ]:
                return False
            if increase_hold(conn, sid) or probation._allocation_block(sid, 100.0, conn=conn):
                return False
            if rec["normal_exception_id"]:
                excs = kv(conn, EXCEPTIONS)
                exc = exception(conn, sid, rec["offer"])
                if rec["normal_exception_id"] != exc["exception_id"]:
                    return False
                exc["consumed_at"] = paper_policy._iso()
                excs[sid] = exc
                write(conn, EXCEPTIONS, excs)
            rec.update(
                state="verified",
                verified_at=paper_policy._iso(),
                verified_by=operator or probation.ACTOR,
            )
            write(conn, TRIALS, trials)
            probation._save(
                sid,
                conn=conn,
                state="graduated",
                size_pct=100.0,
                history_event={
                    "event": "verified_settlement",
                    "proof": rec["settlement"],
                    "actor": rec["verified_by"],
                },
            )
            return True
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return False
