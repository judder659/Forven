"""Read-only venue evidence for the probation ladder.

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
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from forven.execution_results import UNRESOLVED_COST_FLAGS
from forven.netted_costs import exposure_evidence
from forven.transition_evidence import evidence_timestamp, result_object

log = logging.getLogger(__name__)

_KEY = "forven:probation:netted_costs:"
_CURSOR = "forven:probation:cost_sweep_cursor"
_BUFFER = timedelta(seconds=120)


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


def _book(conn: sqlite3.Connection, coin: str) -> list[dict]:
    cursor = conn.execute(
        """SELECT * FROM trades WHERE UPPER(asset)=? AND LOWER(COALESCE(execution_type, 'live')) LIKE 'live%'
           ORDER BY id""", (coin.upper(),),
    )
    cursor.row_factory = sqlite3.Row
    return [dict(r) for r in cursor]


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
    books: dict[str, list[dict]] = {}
    for trade, sd in shared:
        retry_ids = sd.get("exit_exchange_order_ids")
        has_retries = (sd.get("netting_close_mode") == "kill_switch_flatten"
                       and isinstance(retry_ids, list) and len(retry_ids) >= 2)
        if (sd.get("netting") is not True or sd.get("netting_account") != account
                or sd.get("netting_close_account") != account or any(sd.get(flag) for flag in UNRESOLVED_COST_FLAGS)
                or not sd.get("entry_exchange_order_id") or not (sd.get("exit_exchange_order_id") or has_retries)):
            continue
        asset = trade["asset"]
        if not asset:
            continue
        if asset not in books:
            books[asset] = _book(conn, asset)
        rows = _overlap(trade, books[asset], account)
        if not any(row["id"] == trade["id"] for row in rows):
            continue
        # Retain the entire closed row being reviewed, including its original
        # fees. A peer's contribution is its account and execution history.
        source = _digest([account, [
            row if row["id"] == trade["id"] else exposure_evidence(row) for row in rows
        ]])
        trade["cost_source"] = source
        receipt = saved.get(str(trade["id"]))
        if _valid_receipt(receipt, source):
            trade["verified_costs"] = receipt["costs"]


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


def _read_account(network: bool, account: str, first: datetime, last: datetime) -> tuple[list[dict], list[dict]]:
    from forven.exchange import hyperliquid as hl

    # Derive the network and master wallet locally. The request body cannot
    # specify a destination, address, fill, funding value or API credential.
    info, wallet = hl._get_account_info_client(testnet=network)
    url = hl.constants.TESTNET_API_URL if network else hl.constants.MAINNET_API_URL
    if (str(info.base_url).rstrip("/") != url.rstrip("/")
            or hashlib.sha256(f"{network}:{wallet.strip().lower()}".encode()).hexdigest() != account):
        raise ValueError("Account changed.")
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

    rec = conn.execute(
        """SELECT p.state, p.entered_at FROM strategy_probation p JOIN strategies s ON s.id=p.strategy_id
           WHERE p.strategy_id=? AND s.stage IN ('live_graduated','live','deployed')""", (sid,),
    ).fetchone()
    if not rec or rec["state"] not in ("active", "paused"):
        raise probation.ProbationError("Only an active or paused probation strategy can review costs.")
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


def _notify_held(sid: str, held: list[tuple[str, str]], notify: Callable[..., Any] | None) -> None:
    if notify is None:
        return
    reasons = sorted({reason for _, reason in held})
    trade_ids = [trade_id for trade_id, _ in held]
    dedupe_key = f"probation_cost_held:{sid}:{_digest([sorted(trade_ids), reasons])[:16]}"
    try:
        notify(
            "probation_cost_held",
            severity="warn",
            source="probation_costs",
            title=f"Probation netted-cost verification held for {sid}",
            summary=f"{len(held)} trade(s) held ({', '.join(reasons)}); review in Probation.",
            metadata={
                "strategy_id": sid,
                "held_count": len(held),
                "trade_ids": trade_ids,
                "reasons": reasons,
                "execution_type": "live",
            },
            dedupe_key=dedupe_key,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort alert never fails the sweep
        log.warning("Probation cost-held notification failed for %s: %s", sid, exc)


def _clear_held_notifications(sid: str) -> None:
    try:
        from forven.notifications import acknowledge_open_by_dedupe_key

        acknowledge_open_by_dedupe_key(like=f"probation_cost_held:{sid}:%", event_type="probation_cost_held")
    except Exception as exc:  # noqa: BLE001 — best-effort cleanup never fails the sweep
        log.warning("Probation cost-held notification cleanup failed for %s: %s", sid, exc)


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
                raise probation.ProbationError("The probation period or netting account changed. Refresh the review.")
            db.kv_set(_KEY + sid, {**_stored(conn, sid), **verified})
        if not held_pairs:
            _clear_held_notifications(sid)
    return {**probation.status(sid), "cost_review": {"verified": len(verified), "held": held}}


def review_all_pending(
    *, max_strategies: int = 50, notify: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read-only sweep verifying pending netted live closes across probation strategies.

    Fetches venue fills and funding once across the combined pending window outside
    any database lock, rechecks each strategy's evidence version and netting account
    before writing verified receipts to KV, and never modifies the trades table.
    """
    from forven import db, probation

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
    historical_keys: list[str] = []
    books: dict[str, list[dict]] = {}
    first: datetime | None = None
    last: datetime | None = None
    now = datetime.now(timezone.utc)

    with db.kv_read_scope() as conn:
        conn.execute("BEGIN")
        cursor = db.kv_get(_CURSOR, "")
        rows = conn.execute(
            """SELECT p.strategy_id, p.entered_at
               FROM strategy_probation p
               JOIN strategies s ON s.id = p.strategy_id
               WHERE p.state IN ('active', 'paused')
                 AND s.stage IN ('live_graduated', 'live', 'deployed')
               ORDER BY p.strategy_id <= ?, p.strategy_id""", (str(cursor),),
        ).fetchall()
        for rec in rows:
            if len(candidates) >= max_strategies:
                break
            sid = str(rec["strategy_id"])
            entry = rec["entered_at"]
            try:
                trades, _, contract, periods, version = probation._live_inputs(sid, entry, conn=conn)
            except Exception as exc:  # noqa: BLE001
                log.warning("Probation cost verify could not load inputs for %s: %s", sid, type(exc).__name__)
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
            if not pending:
                historical = {str(t["id"]) for t in trades if t.get("historical_cost_only")}
                if historical and notify is not None:
                    for key, metadata in conn.execute(
                        """SELECT dedupe_key, metadata FROM notifications WHERE event_type='probation_cost_held'
                           AND status NOT IN ('suppressed','acknowledged') AND dedupe_key LIKE ?""",
                        (f"probation_cost_held:{sid}:%",),
                    ):
                        details = result_object(metadata) or {}
                        ids = details.get("trade_ids")
                        if (details.get("strategy_id") == sid and isinstance(ids, list) and ids
                                and all(str(i) in historical for i in ids)):
                            historical_keys.append(key)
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
                log.warning("Probation cost verify skipped %s due to invalid or future trade timestamps", sid)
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

    if historical_keys:
        try:
            from forven.notifications import acknowledge_open_by_dedupe_key

            acknowledge_open_by_dedupe_key(keys=historical_keys, event_type="probation_cost_held")
        except Exception:
            log.warning("Could not clear historical cost alerts", exc_info=True)

    if not candidates or first is None or last is None:
        return summary

    if len(candidates) == max_strategies and len(rows) > max_strategies:
        # A permanently held or unreadable batch must not monopolize every run.
        db.kv_set(_CURSOR, candidates[-1][0])

    try:
        fills, funding = _read_account(network, account, first, last)
    except Exception as exc:  # noqa: BLE001
        log.warning("Probation cost verify could not read account history: %s", type(exc).__name__)
        summary["errors"] += 1
        return summary

    for sid, version, entry, pending in candidates:
        summary["checked_strategies"] += 1
        try:
            verified, held = _reconcile_trades(pending, books, account, fills, funding, network)
        except Exception as exc:  # noqa: BLE001
            log.warning("Probation cost verify failed reconciling %s: %s", sid, type(exc).__name__)
            summary["errors"] += 1
            continue

        if verified:
            try:
                with db.kv_write_scope() as conn:
                    _, current_entry = _review_inputs(conn, sid, version)
                    if current_entry != entry or _account() != (network, account):
                        summary["skipped_stale"] += 1
                        continue
                    db.kv_set(_KEY + sid, {**_stored(conn, sid), **verified})
            except probation.ProbationError:
                summary["skipped_stale"] += 1
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("Probation cost verify could not persist %s: %s", sid, type(exc).__name__)
                summary["errors"] += 1
                continue
            summary["verified_trades"] += len(verified)

        if held:
            summary["held_trades"] += len(held)
            _notify_held(sid, held, notify)
        elif verified and notify is not None:
            _clear_held_notifications(sid)

    return summary
