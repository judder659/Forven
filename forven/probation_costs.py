"""Read-only venue evidence for shared capital and the probation ladder.

The order path only records provenance. A protected operator action can match
already closed trades to the account's fills and funding. It never changes the
trade ledger. The ladder and its writer both recheck the local inputs.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from itertools import accumulate
from typing import Any

from forven.execution_results import UNRESOLVED_COST_FLAGS
from forven.netted_costs import exposure_evidence
from forven.transition_evidence import evidence_timestamp, result_object

log = logging.getLogger(__name__)

_KEY = "forven:probation:netted_costs:"
_CURSOR = "forven:probation:cost_sweep_cursor"
_BUFFER = timedelta(seconds=120)
_COST_EVENTS = ("probation_cost_held", "live_cost_held")


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        val = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _shared(sd: dict) -> bool:
    return any(k in sd for k in ("netting_account", "netting_close_account", "netting_close_mode")) or bool(
        sd.get("netting")
    )


def costs_known(trade: dict, sd: dict, binding: dict) -> bool:
    """Unknown costs cannot earn size. Historical approvals keep their recorded losses."""
    if any(sd.get(flag) for flag in UNRESOLVED_COST_FLAGS) or sd.get("funding_complete", True) is not True:
        return False
    # Older engine records predate the new close receipts. They can only
    # contribute to full-period monitoring after an approved engine change.
    engine = binding.get("engine_version")
    if engine is not None and (type(engine) is not int or engine <= 0):
        return False
    if engine is None or engine < 14:
        return True
    if _shared(sd):
        return "verified_costs" in trade
    # A direct close uses the scanner's recorded fee model and the actual
    # funding since entry. No gross dollar or price-only fallback earns size.
    entry, exit_price, size, leverage, fees, net = (
        _number(trade.get(k)) for k in ("fill_entry_price", "fill_exit_price", "size", "leverage",
                                        "fees_pct", "net_pnl_pct")
    )
    paid = _number(sd.get("funding_usd"))
    if (not all(v is not None and v > 0 for v in (entry, exit_price, size, leverage)) or fees is None
            or fees < 0 or net is None or paid is None or sd.get("pnl_is_equity_fraction") or "gross_pnl_usd" in sd):
        return False
    margin = entry * size / leverage
    if not math.isfinite(margin) or margin <= 0:
        return False
    gross = (exit_price - entry) * size * (1 if str(trade.get("direction")).lower() == "long" else -1)
    # Scanner rounds dollar funding to six places and fee/return fractions to eight.
    return math.isclose(gross - fees * margin - paid, net * margin, rel_tol=1e-8, abs_tol=1e-6 + 2e-8 * margin)


def _digest(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _meta(trade: dict) -> dict:
    return result_object(trade.get("signal_data")) or {}


def _account() -> tuple[bool, str | None]:
    from forven import live_netting

    try:
        network = live_netting._testnet()
        return network, live_netting._stop_account(network)
    except Exception:
        return True, None


def _unsent_entry(conn: sqlite3.Connection, row: dict) -> bool:
    """Exclude only documented local refusals before dispatch, never an uncertain fill."""
    if row.get("status") != "FAILED" or row.get("execution_type") != "live":
        return False
    sd = _meta(row)
    tid = row["id"]
    reason = row.get("failure_reason")
    if (not tid or not row.get("closed_at") or sd.get("open_execution_failed") is not True
            or not reason or reason != sd.get("open_execution_failure_reason")):
        return False
    # Older scanner refusals retain the provisional order_pending state and
    # requested units. Neither a FAILED label nor an absent order ID suffices.
    state = sd.get("entry_finalization_state")
    if state == "order_pending":
        if reason not in (
            f"refusing to open {tid}: protection_unknown. Reconcile live positions first.",
            f"refusing to open {tid}: signal_outside_entry_window",
        ):
            return False
    elif state == "refused":
        from forven.portfolio.binding import REGISTRATION_FAILURE

        if reason != REGISTRATION_FAILURE:
            return False
    else:
        return False
    if (row.get("pnl") not in (None, 0)  # Provisional entries default to zero.
            or any(row.get(k) is not None for k in ("fill_entry_price", "fill_exit_price", "exit_price", "pnl_usd"))
            or _shared(sd) or any(sd.get(k) for k in UNRESOLVED_COST_FLAGS)
            or any(k in sd for k in (
                "filled_size", "sizing_filled_units", "fill_price", "entry_exchange_order_id",
                "entry_exchange_order_ids", "exit_exchange_order_id", "exit_exchange_order_ids",
                "exchange_order_id", "order_id", "order_ids", "portfolio_execution", "portfolio_exit_execution",
                "exchange_stop_order_id", "exchange_take_profit_order_id", "recovery_open_order_ids",
                "pending_maker_close",
            ))):
        return False
    return conn.execute(
        """SELECT 1 FROM portfolio_strict_preflights WHERE trade_id=:id
           UNION ALL SELECT 1 FROM portfolio_strict_intents WHERE trade_id=:id
           UNION ALL SELECT 1 FROM portfolio_strict_submissions WHERE trade_id=:id
           UNION ALL SELECT 1 FROM portfolio_strict_acknowledgements WHERE trade_id=:id
           LIMIT 1""", {"id": tid},
    ).fetchone() is None


def _book(conn: sqlite3.Connection, coin: str) -> list[dict]:
    cursor = conn.execute(
        """SELECT * FROM trades WHERE UPPER(asset)=? AND LOWER(COALESCE(execution_type, 'live')) LIKE 'live%'
           ORDER BY id""", (coin.upper(),),
    )
    cursor.row_factory = sqlite3.Row
    # Receipt hashing, funding windows and reconciliation must see the same book.
    return [row for row in map(dict, cursor) if not _unsent_entry(conn, row)]


def _overlap(trade: dict, book: list[dict], account: str) -> list[dict]:
    opened, closed = evidence_timestamp(trade["opened_at"]), evidence_timestamp(trade["closed_at"])
    if not opened or not closed or opened >= closed:
        return []
    others = []
    for row in book:
        start, end = evidence_timestamp(row["opened_at"]), evidence_timestamp(row["closed_at"])
        if (start and start - closed > _BUFFER) or (end and opened - end > _BUFFER):
            continue
        owner = _meta(row).get("netting_account")
        if not owner or owner == account:
            others.append(row)
    return others


def _history_start(trades: list[dict], books: dict[str, list[dict]], account: str) -> datetime:
    """Fetch the earlier orders needed to prove shared and carried exposure."""
    first = min(evidence_timestamp(t["opened_at"]) for t in trades)
    for trade in trades:
        sd = _meta(trade)
        for row in _overlap(trade, books[str(trade["asset"]).upper()], account):
            other = _meta(row)
            shared = (sd.get("netting_close_mode") in ("disaster_stop", "kill_switch_flatten")
                      and other.get("netting_close_mode") == sd["netting_close_mode"]
                      and other.get("exit_exchange_order_id") == sd.get("exit_exchange_order_id")
                      and other.get("exit_exchange_order_ids") == sd.get("exit_exchange_order_ids"))
            if shared or (other.get("netting_close_account") == account and (
                    "netting_account" not in other or other.get("netting_close_mode") == "carried")):
                opened = evidence_timestamp(row["opened_at"])
                if opened and opened < first:
                    first = opened
    return first


def _stored(conn: sqlite3.Connection, sid: str) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (_KEY + sid,)).fetchone()
    return (result_object(row[0]) or {}) if row else {}


def _valid_receipt(receipt: object, snapshot: str) -> bool:
    if not isinstance(receipt, dict) or receipt.get("source") != snapshot:
        return False
    costs = receipt.get("costs")
    return (isinstance(costs, dict) and costs.get("ok") is True
            and all(_number(costs.get(k)) is not None for k in ("net_usd", "funding_usd", "fees_usd"))
            and receipt.get("checksum") == _digest([snapshot, costs]))


class _CostBook:
    """Index closed intervals once per asset. Keep the receipt's original row order."""

    def __init__(self, rows: list[dict]) -> None:
        self.by_id = {row["id"]: row for row in rows}
        self.open_or_unknown: list[int] = []
        self.rows = rows
        dated: list[tuple[datetime, int, datetime]] = []
        for index, row in enumerate(rows):
            start = evidence_timestamp(row["opened_at"])
            end = evidence_timestamp(row["closed_at"])
            if start and end:
                dated.append((start, index, end))
            else:
                # Missing dates must never exclude a possibly overlapping peer.
                self.open_or_unknown.append(index)
        dated.sort()
        self.starts = [start for start, _, _ in dated]
        self.indices = [index for _, index, _ in dated]
        self.latest_end = list(accumulate((end for _, _, end in dated), max))

    def candidates(self, trade: dict) -> list[dict]:
        """Discard only prefixes and suffixes that cannot overlap, even with the lag buffer."""
        opened = evidence_timestamp(trade["opened_at"])
        closed = evidence_timestamp(trade["closed_at"])
        if not opened or not closed or opened >= closed:
            return []
        try:
            first = bisect_left(self.latest_end, opened - _BUFFER)
            stop = bisect_right(self.starts, closed + _BUFFER)
        except OverflowError:
            return self.rows
        return [self.rows[i] for i in sorted(self.indices[first:stop] + self.open_or_unknown)]


def _reviewable(sd: dict, account: str) -> bool:
    retry_ids = sd.get("exit_exchange_order_ids")
    has_retries = (sd.get("netting_close_mode") == "kill_switch_flatten"
                   and isinstance(retry_ids, list) and len(retry_ids) >= 2)
    return bool(
        sd.get("netting") is True and sd.get("netting_account") == account
        and sd.get("netting_close_account") == account and not any(sd.get(flag) for flag in UNRESOLVED_COST_FLAGS)
        and sd.get("entry_exchange_order_id") and (sd.get("exit_exchange_order_id") or has_retries)
    )


def legacy_report_entry(sd: dict, account: str) -> bool:
    """An older entry may be proved by both orders on its recorded closing wallet.

    Only the archive collector can establish that proof. Never relax admission,
    cost sweeps or reconciliation of a missing exit, carry or shared flatten.
    """
    return (
        "netting_account" not in sd and sd.get("netting_close_mode") in ("reduce", "through_zero")
        and "exit_exchange_order_ids" not in sd and "entry_exchange_order_ids" not in sd
        and _reviewable({**sd, "netting_account": account}, account)
    )


def attach(conn: sqlite3.Connection, sid: str, trades: list[dict], *, receipts_only: bool = False) -> None:
    """Annotate the in-memory decision sample. Include dependencies in the writer's hash."""
    shared = [(t, sd) for t in trades if (sd := _meta(t)).get("netting_account")]
    if not shared:
        return
    saved = _stored(conn, sid)
    if receipts_only:
        # A report never initiates verification. Skip reading an asset's entire
        # history when there is no saved receipt to check against it.
        shared = [(t, sd) for t, sd in shared if str(t["id"]) in saved]
        if not shared:
            return
    _, account = _account()
    if not account:
        return
    books: dict[str, _CostBook] = {}
    for trade, sd in shared:
        if not _reviewable(sd, account):
            continue
        asset = trade["asset"]
        if not asset:
            continue
        if asset not in books:
            books[asset] = _CostBook(_book(conn, asset))
        source = _cost_source(trade, books[asset], account)
        if not source:
            continue
        trade["cost_source"] = source
        receipt = saved.get(str(trade["id"]))
        if _valid_receipt(receipt, source):
            trade["verified_costs"] = receipt["costs"]


def _cost_source(trade: dict, book: _CostBook, account: str) -> str | None:
    """Bind the full original trade and the exposure of every overlapping peer."""
    rows = _overlap(trade, book.candidates(trade), account)
    if not any(row["id"] == trade["id"] for row in rows):
        return None
    return _digest([account, [
        row if row["id"] == trade["id"] else exposure_evidence(row) for row in rows
    ]])


def split_source(source: str, peers: list[dict]) -> str:
    """Include the additional client identifiers used to verify a split entry."""
    return _digest(["split_entry_v1", source, [
        (p["id"], _meta(p).get("entry_exchange_client_order_id")) for p in peers
    ]])


def recovered_source(trade: dict, book: _CostBook, account: str, oid: str) -> str | None:
    """Bind archive proof to the original book and recheck exclusive order ownership."""
    from forven.receipt_recovery import eligible

    sd = _meta(trade)
    if not eligible(sd, account) or not isinstance(oid, str) or not oid.isdecimal():
        return None
    ids = {oid, str(sd["entry_exchange_order_id"])}
    for peer in book.rows:
        if peer["id"] == trade["id"]:
            continue
        other = _meta(peer)
        for leg in ("entry", "exit"):
            if str(other.get(f"{leg}_exchange_order_id")) in ids:
                return None
            retries = other.get(f"{leg}_exchange_order_ids")
            if isinstance(retries, list) and ids.intersection(map(str, retries)):
                return None
    source = _cost_source(trade, book, account)
    if not source:
        return None
    peers = _overlap(trade, book.candidates(trade), account)
    return _digest(["wallet_round_trip_v1", oid, split_source(source, peers)])


def report_receipt_reader(conn: sqlite3.Connection) -> Callable[[str, str, str], str | None]:
    """Check receipts lazily inside one report's read snapshot, without a venue request."""
    from forven.receipt_archive import report_receipts

    saved: dict[str, dict] = {}
    archived: dict[str, dict] | None = None
    books: dict[str, _CostBook] = {}
    wallet: tuple[bool, str | None] | None = None

    def read(trade_id: str, sid: str, asset: str) -> str | None:
        nonlocal wallet, archived
        if not sid or not trade_id or not asset:
            return None
        if sid not in saved:
            saved[sid] = _stored(conn, sid)
        receipt = saved[sid].get(str(trade_id))
        if archived is None:
            archived = report_receipts(conn)
        if not isinstance(receipt, dict) and trade_id not in archived:
            return None
        if wallet is None:
            wallet = _account()
        _, account = wallet
        if not account:
            return None
        if asset not in books:
            books[asset] = _CostBook(_book(conn, asset))
        trade = books[asset].by_id.get(trade_id)
        if not trade:
            return None
        sd = _meta(trade)
        source = _cost_source(trade, books[asset], account)
        if not source:
            return None
        if not _reviewable(sd, account):
            if legacy_report_entry(sd, account):
                source = _digest(["archived_entry_orders", source])
            else:
                proof = archived.get(trade_id)
                evidence = proof.get("costs") if isinstance(proof, dict) else None
                if not isinstance(evidence, dict) or evidence.get("proof") != "wallet_round_trip_v1":
                    return None
                source = recovered_source(trade, books[asset], account, evidence.get("exit_oid"))
                if not source:
                    return None
            receipt = None
        # The archive supplements reports only. Never pass these receipts to
        # attach(), the probation ladder or its approval writer.
        if not _valid_receipt(receipt, source):
            receipt = archived.get(trade_id)
            evidence = receipt.get("costs") if isinstance(receipt, dict) else None
            if isinstance(evidence, dict) and evidence.get("proof") == "split_entry_v1" and _reviewable(sd, account):
                source = split_source(source, _overlap(trade, books[asset].candidates(trade), account))
            if not _valid_receipt(receipt, source):
                return None
        return json.dumps({key: float(receipt["costs"][key]) for key in ("net_usd", "funding_usd", "fees_usd")})

    return read


def _history(fetch: Callable[[int, int], Any], start: int, end: int, limit: int) -> list[dict]:
    """Split saturated inclusive windows, never splice or assume a truncated page is complete."""
    pending, result = [(start, end)], []
    for _ in range(15):
        left, right = pending.pop()
        data = fetch(left, right)
        if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
            raise ValueError("Invalid response.")
        if len(data) >= limit:
            if left == right:
                raise ValueError("Ambiguous timestamp.")
            mid = (left + right) // 2
            pending.extend([(mid + 1, right), (left, mid)])
        else:
            result.extend(data)
        if not pending:
            return result
    raise ValueError("Incomplete history.")


def account_reader(network: bool, account: str) -> tuple[Any, str]:
    """Bind read-only history and position requests to the same configured master wallet."""
    from forven.exchange import hyperliquid as hl

    # Derive the network and master wallet locally. The request body cannot
    # specify a destination, address, fill, funding value or API credential.
    info, wallet = hl._get_account_info_client(testnet=network)
    url = hl.constants.TESTNET_API_URL if network else hl.constants.MAINNET_API_URL
    if (str(info.base_url).rstrip("/") != url.rstrip("/")
            or hashlib.sha256(f"{network}:{wallet.strip().lower()}".encode()).hexdigest() != account):
        raise ValueError("Account changed.")
    return info, wallet


def _read_account(network: bool, account: str, first: datetime, last: datetime) -> tuple[list[dict], list[dict]]:
    from forven.exchange import hyperliquid as hl

    info, wallet = account_reader(network, account)
    start = int(first.timestamp() * 1000) - 120_000
    stop = int(last.timestamp() * 1000) + 120_000

    def funding(left: int, right: int) -> Any:
        if isinstance(info, hl._HyperliquidDirectInfoClient):
            return info._post({"type": "userFunding", "user": wallet, "startTime": left, "endTime": right})
        return info.user_funding_history(wallet, left, right)

    fills = _history(lambda a, b: info.user_fills_by_time(wallet, a, b), start, stop, 2000)
    return fills, _history(funding, start, stop, 500)


def _market_funding(network: bool, trade: dict) -> list[dict]:
    """Read the asset's settlement clock only. Market rates cannot replace account payments."""
    from forven.exchange import hyperliquid as hl

    coin = trade["asset"].upper()
    start = int(evidence_timestamp(trade["opened_at"]).timestamp() * 1000) - 120_000
    stop = int(evidence_timestamp(trade["closed_at"]).timestamp() * 1000) + 120_000
    info = hl._get_public_info_client(testnet=network)
    url = hl.constants.TESTNET_API_URL if network else hl.constants.MAINNET_API_URL
    if str(info.base_url).rstrip("/") != url.rstrip("/"):
        raise ValueError("Network changed.")

    def fetch(left: int, right: int) -> Any:
        if isinstance(info, hl._HyperliquidDirectInfoClient):
            return info._post({"type": "fundingHistory", "coin": coin, "startTime": left, "endTime": right})
        return info.funding_history(coin, left, right)

    return _history(fetch, start, stop, 500)


def _review_inputs(conn: sqlite3.Connection, sid: str, version: str) -> tuple[list[dict], str]:
    from forven import probation
    from forven.shared_pool import pool_active

    rec = conn.execute(
        """SELECT p.state, p.entered_at FROM strategy_probation p JOIN strategies s ON s.id=p.strategy_id
           WHERE p.strategy_id=? AND s.stage IN ('live_graduated','live','deployed')""", (sid,),
    ).fetchone()
    if not rec or not (rec["state"] in ("active", "paused") or (rec["state"] == "graduated" and pool_active())):
        raise probation.ProbationError("Cost review requires a current live admission.")
    trades, _, contract, periods, current = probation._live_inputs(sid, rec["entered_at"], conn=conn)
    if not version or current != version or not contract.get("result_id") or periods is None:
        raise probation.ProbationError("The review changed or its approval is missing. Refresh the strategy.")
    pending = [t for t in trades if t.get("cost_source") and "verified_costs" not in t]
    if not pending:
        raise probation.ProbationError("No unverified, account-matched netted orders are available.")
    return pending, rec["entered_at"]


def _reconcile_trades(
    trades: list[dict],
    books: dict[str, list[dict]],
    account: str,
    fills: list[dict],
    funding: list[dict],
    network: bool,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]]]:
    from forven.netted_costs import reconcile

    verified: dict[str, dict[str, Any]] = {}
    held: list[tuple[str, str]] = []
    for trade in trades:
        book = _overlap(trade, books[str(trade["asset"]).upper()], account)
        costs = reconcile(trade, book, fills, funding)
        if costs.get("reason") == "need_funding_time":
            try:
                market = _market_funding(network, trade)
            except Exception as exc:
                log.warning("Market settlement clock unavailable for %s: %s", trade["id"], type(exc).__name__)
                market = []
            costs = reconcile(trade, book, fills, funding, market=market)
        if costs["ok"] is not True:
            held.append((str(trade["id"]), str(costs["reason"])))
            continue
        source = trade["cost_source"]
        verified[str(trade["id"])] = {
            "source": source,
            "costs": costs,
            "checksum": _digest([source, costs]),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    return verified, held


def _notify_held(
    sid: str, held: list[tuple[str, str]], notify: Callable[..., Any] | None, *, pool: bool,
) -> bool:
    if notify is None:
        return False
    reasons = sorted({reason for _, reason in held})
    trade_ids = [trade_id for trade_id, _ in held]
    event = "live_cost_held" if pool else "probation_cost_held"
    dedupe_key = f"{event}:{sid}:{_digest([sorted(trade_ids), reasons])[:16]}"
    summary = f"{len(held)} trade(s) held ({', '.join(reasons)}); review in Probation."
    if pool:
        ids = ", ".join(trade_ids[:3]) + ("…" if len(trade_ids) > 3 else "")
        summary = f"{ids} ({', '.join(reasons)}). Open {sid} and select Check netted costs."
    try:
        result = notify(
            event,
            severity="warn",
            source="live_costs" if pool else "probation_costs",
            title=f"{sid} · Live costs need review" if pool else f"Probation netted-cost verification held for {sid}",
            summary=summary,
            metadata={
                "strategy_id": sid,
                "held_count": len(held),
                "trade_ids": trade_ids,
                "reasons": reasons,
                "execution_type": "live",
            },
            dedupe_key=dedupe_key,
        )
        return isinstance(result, dict) and result.get("status") in {"new", "stored", "delivered"}
    except Exception as exc:  # noqa: BLE001 — best-effort alert never fails the sweep
        log.warning("Cost-held notification failed for %s: %s", sid, exc)
        return False


def _clear_held_notifications(
    resolved: dict[str, set[str]], replaced: dict[str, set[str]] | None = None,
) -> None:
    """Retire only alerts fully covered by verified trades or a delivered pool replacement."""
    if not any(resolved.values()) and not replaced:
        return
    try:
        from forven import db
        from forven.notifications import acknowledge_open_by_dedupe_key

        keys: dict[str, list[str]] = {}
        with db.kv_read_scope() as conn:
            for event, key, metadata in conn.execute(
                """SELECT event_type, dedupe_key, metadata FROM notifications
                   WHERE event_type IN (?, ?) AND status NOT IN ('suppressed','acknowledged')""",
                _COST_EVENTS,
            ):
                details = result_object(metadata) or {}
                sid, ids = details.get("strategy_id"), details.get("trade_ids")
                if not isinstance(sid, str) or not key or not key.startswith(f"{event}:{sid}:"):
                    continue
                covered = resolved.get(sid, set())
                if event == "probation_cost_held" and replaced:
                    covered = covered | replaced.get(sid, set())
                if isinstance(ids, list) and ids and all(str(i) in covered for i in ids):
                    keys.setdefault(event, []).append(key)
        for event, matches in keys.items():
            acknowledge_open_by_dedupe_key(keys=matches, event_type=event)
    except Exception as exc:  # noqa: BLE001 — best-effort cleanup never fails the sweep
        log.warning("Cost-held notification cleanup failed: %s", exc)


def review(sid: str, version: str) -> dict:
    """Check a strategy's closed positions. No venue call is made under a database lock."""
    from forven import db, probation

    network, account = _account()
    if not account:
        raise probation.ProbationError("The netting account could not be verified.")
    with db.kv_read_scope() as conn:
        conn.execute("BEGIN")
        trades, entry = _review_inputs(conn, sid, version)
        books = {coin.upper(): _book(conn, coin) for coin in {str(t["asset"]) for t in trades}}
    first = _history_start(trades, books, account)
    last = max(evidence_timestamp(t["closed_at"]) for t in trades)
    if last > datetime.now(timezone.utc) or any(_meta(t).get("netting_account") != account for t in trades):
        raise probation.ProbationError("Check trade times and the netting account.")
    try:
        fills, funding = _read_account(network, account, first, last)
    except Exception:
        raise probation.ProbationError("Could not verify the account history. No costs were changed.") from None
    verified, held_pairs = _reconcile_trades(trades, books, account, fills, funding, network)
    held = [reason for _, reason in held_pairs]
    if verified:
        with db.kv_write_scope() as conn:
            _, current_entry = _review_inputs(conn, sid, version)
            if current_entry != entry or _account() != (network, account):
                raise probation.ProbationError("The live admission or netting account changed. Refresh the review.")
            db.kv_set(_KEY + sid, {**_stored(conn, sid), **verified})
        _clear_held_notifications({sid: set(verified)})
    return {**probation.status(sid), "cost_review": {"verified": len(verified), "held": held}}


def review_all_pending(
    *, max_strategies: int = 50, notify: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read-only sweep verifying pending netted live closes across current live admissions.

    Fetches venue fills and funding once across the combined pending window outside
    any database lock, rechecks each strategy's evidence version and netting account
    before writing verified receipts to KV, and never modifies the trades table.
    """
    from forven import db, probation
    from forven.shared_pool import pool_active

    summary: dict[str, Any] = {
        "checked_strategies": 0,
        "verified_trades": 0,
        "held_trades": 0,
        "skipped_stale": 0,
        "errors": 0,
    }
    if max_strategies <= 0:
        return summary
    network, account = _account()
    if not account:
        return summary

    candidates: list[tuple[str, str, str, list[dict]]] = []
    resolved_ids: dict[str, set[str]] = {}
    books: dict[str, list[dict]] = {}
    first: datetime | None = None
    last: datetime | None = None
    now = datetime.now(timezone.utc)

    with db.kv_read_scope() as conn:
        conn.execute("BEGIN")
        pool = pool_active()
        cursor = db.kv_get(_CURSOR, "")
        rows = conn.execute(
            """SELECT p.strategy_id, p.entered_at
               FROM strategy_probation p
               JOIN strategies s ON s.id = p.strategy_id
               WHERE (p.state IN ('active', 'paused') OR (? AND p.state='graduated'))
                 AND s.stage IN ('live_graduated', 'live', 'deployed')
               ORDER BY p.strategy_id <= ?, p.strategy_id""", (pool, str(cursor)),
        ).fetchall()
        for rec in rows:
            if len(candidates) >= max_strategies:
                break
            sid = str(rec["strategy_id"])
            entry = rec["entered_at"]
            try:
                trades, _, contract, periods, version = probation._live_inputs(sid, entry, conn=conn)
            except Exception as exc:  # noqa: BLE001
                log.warning("Live cost verification could not load inputs for %s: %s", sid, type(exc).__name__)
                summary["errors"] += 1
                continue
            if not version or not contract.get("result_id") or periods is None:
                continue
            pending = [
                t for t in trades
                if t.get("cost_source")
                and "verified_costs" not in t
                and _meta(t).get("netting_account") == account
            ]
            # One alert can cover multiple trades that settle on different sweeps.
            if notify is not None:
                resolved_ids[sid] = {
                    str(t["id"]) for t in trades if t.get("historical_cost_only") or "verified_costs" in t
                }
            if not pending:
                continue
            if any(
                t.get("cost_source") and "verified_costs" not in t and _meta(t).get("netting_account") != account
                for t in trades
            ):
                summary["skipped_stale"] += 1
                continue
            closed_times: list[datetime] = []
            valid_times = True
            for trade in pending:
                opened = evidence_timestamp(trade["opened_at"])
                closed = evidence_timestamp(trade["closed_at"])
                if not opened or not closed or opened >= closed or closed > now:
                    valid_times = False
                    break
                closed_times.append(closed)
            if not valid_times:
                log.warning("Live cost verification skipped %s due to invalid or future trade timestamps", sid)
                summary["errors"] += 1
                continue
            for trade in pending:
                coin = str(trade["asset"]).upper()
                if coin not in books:
                    books[coin] = _book(conn, coin)
            strat_first = _history_start(pending, books, account)
            strat_last = max(closed_times)
            first = strat_first if first is None or strat_first < first else first
            last = strat_last if last is None or strat_last > last else last
            candidates.append((sid, version, entry, pending))

    _clear_held_notifications(resolved_ids)
    replacements: dict[str, set[str]] = {}

    if not candidates or first is None or last is None:
        return summary

    if len(candidates) == max_strategies and len(rows) > max_strategies:
        # A permanently held or unreadable batch must not monopolize every run.
        db.kv_set(_CURSOR, candidates[-1][0])

    try:
        fills, funding = _read_account(network, account, first, last)
    except Exception as exc:  # noqa: BLE001
        log.warning("Live cost verification could not read account history: %s", type(exc).__name__)
        summary["errors"] += 1
        return summary

    for sid, version, entry, pending in candidates:
        summary["checked_strategies"] += 1
        try:
            verified, held = _reconcile_trades(pending, books, account, fills, funding, network)
        except Exception as exc:  # noqa: BLE001
            log.warning("Live cost verification failed reconciling %s: %s", sid, type(exc).__name__)
            summary["errors"] += 1
            continue

        if verified or held:
            try:
                with db.kv_write_scope() as conn:
                    _, current_entry = _review_inputs(conn, sid, version)
                    if current_entry != entry or _account() != (network, account) or pool_active() != pool:
                        summary["skipped_stale"] += 1
                        continue
                    if verified:
                        db.kv_set(_KEY + sid, {**_stored(conn, sid), **verified})
            except probation.ProbationError:
                summary["skipped_stale"] += 1
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("Live cost verification could not persist %s: %s", sid, type(exc).__name__)
                summary["errors"] += 1
                continue
            summary["verified_trades"] += len(verified)

        if held:
            summary["held_trades"] += len(held)
            if _notify_held(sid, held, notify, pool=pool) and pool:
                replacements[sid] = {tid for tid, _ in held}
        if notify is not None:
            resolved_ids[sid].update(verified)

    if summary["verified_trades"] or replacements:
        _clear_held_notifications(resolved_ids, replacements)
    return summary
