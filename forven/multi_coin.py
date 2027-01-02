"""Multi-coin paper containers: one rule, several coins, one record (2026-10 gate plan, phase 5).

A paper strategy whose breadth test (``forven.breadth``) reads ``general`` trades
the same code and parameters on its home coin and on the other coins where the
rule made money in that test, up to ``multi_coin_max_coins``. The list is chosen
by the breadth test, never by hand, and is frozen the first time it is chosen
while the strategy is in paper: later breadth runs do not change it.

Every leg records its trades under the strategy's own id, so the paper record,
retirement and the live gate already see one pooled record. Coins move
together, so pooled trades are not independent: before any gate reads them,
trades closed on the same UTC day are combined into that day's return on the
whole strategy (``pool_by_day``). Ten correlated coins closing on one day count as one day of
evidence, not ten trades.

Capital is split equally: each leg sizes against ``1 / len(coins)`` of the
strategy's paper equity, so the container never risks more than the same
strategy on one coin, and per-leg margin is reserved per coin.

Paper only. The live order path is single-coin; going live with a container
needs that path reviewed for several coins per strategy (it touches
forven/exchange), so the live gate holds containers with ``multi_coin_live_review``.
See docs/multi-coin-live-followup.md.

A LEAF (no first-party imports): callers read and write the KV state.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

KV_PREFIX = "forven:multi_coin:"

DEFAULTS: dict[str, Any] = {
    "multi_coin_enabled": True,
    "multi_coin_max_coins": 6,
}

# Only a general breadth verdict (most other coins positive, median Sharpe above
# zero) is evidence the rule is not fitted to one coin.
ELIGIBLE_VERDICTS = frozenset({"general"})


def kv_key(strategy_id: str) -> str:
    return f"{KV_PREFIX}{strategy_id}"


def settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """The multi-coin knobs from ``config['paper_trading']`` with defaults and bounds."""
    block = config.get("paper_trading") if isinstance(config, Mapping) else None
    block = block if isinstance(block, Mapping) else {}
    out = dict(DEFAULTS)
    enabled = block.get("multi_coin_enabled", DEFAULTS["multi_coin_enabled"])
    out["multi_coin_enabled"] = (
        enabled if isinstance(enabled, bool) else str(enabled).strip().lower() not in {"0", "false", "off", "no"}
    )
    door = config.get("paper_door") if isinstance(config, Mapping) else None
    if isinstance(door, Mapping) and str(door.get("mode") or "").strip().lower() == "strict":
        out["multi_coin_enabled"] = False  # the Strict paper preset is the pre-plan paper stage
    try:
        out["multi_coin_max_coins"] = max(2, min(15, int(block.get("multi_coin_max_coins", DEFAULTS["multi_coin_max_coins"]))))
    except (TypeError, ValueError):
        out["multi_coin_max_coins"] = DEFAULTS["multi_coin_max_coins"]
    return out


def choose_coins(breadth_state: Mapping[str, Any] | None, max_coins: int) -> list[str] | None:
    """The coin list a breadth result supports, home coin first, or None.

    Needs a finished, current result with a ``general`` verdict. The home coin
    always trades; the other coins are those that made money in the test (traded,
    positive return), best Sharpe first, up to ``max_coins`` in all. Fewer than two
    coins is no container.
    """
    state = breadth_state if isinstance(breadth_state, Mapping) else {}
    if state.get("status") != "done" or state.get("stale"):
        return None
    summary = state.get("summary") if isinstance(state.get("summary"), Mapping) else {}
    if str(summary.get("verdict") or "") not in ELIGIBLE_VERDICTS:
        return None
    home = str(state.get("home") or summary.get("home") or "").strip().upper()
    if not home:
        return None
    winners: list[tuple[float, str]] = []
    for row in state.get("rows") or []:
        if not isinstance(row, Mapping) or row.get("error"):
            continue
        asset = str(row.get("asset") or "").strip().upper()
        if not asset or asset == home:
            continue
        try:
            trades = int(row.get("trades") or 0)
            ret = float(row.get("return_pct"))
        except (TypeError, ValueError):
            continue
        if trades <= 0 or not math.isfinite(ret) or ret <= 0:
            continue
        try:
            sharpe = float(row.get("sharpe"))
            sharpe = sharpe if math.isfinite(sharpe) else -math.inf
        except (TypeError, ValueError):
            sharpe = -math.inf
        winners.append((sharpe, asset))
    winners.sort(key=lambda item: (-item[0], item[1]))
    coins = [home, *[asset for _sharpe, asset in winners]][: max(int(max_coins), 1)]
    return coins if len(coins) >= 2 else None


def frozen_record(coins: list[str], breadth_state: Mapping[str, Any], frozen_at: str) -> dict[str, Any]:
    summary = breadth_state.get("summary") if isinstance(breadth_state.get("summary"), Mapping) else {}
    return {
        "coins": list(coins),
        "home": coins[0],
        "frozen_at": frozen_at,
        "source": "breadth",
        "breadth_verdict": summary.get("verdict"),
        "breadth_finished_at": breadth_state.get("finished_at"),
    }


def coins_from_record(record: Mapping[str, Any] | None, home: str | None) -> list[str] | None:
    """The frozen coin list, or None when there is none or it no longer fits the home coin."""
    if not isinstance(record, Mapping):
        return None
    coins = [str(c).strip().upper() for c in record.get("coins") or [] if str(c).strip()]
    if len(coins) < 2:
        return None
    if home and coins[0] != str(home).strip().upper():
        return None  # the strategy moved to another coin since the list was frozen
    return coins


def recorded_weight(signal_data: Mapping[str, Any] | None, asset: object = None) -> float | None:
    """Use the allocation at entry, independent of later coin-list edits.

    Untagged single-coin trades used all the equity. Older fractional receipts
    may contain just the weight. If a basket was recorded, the scanner split
    it equally and both fields must agree.
    """
    if not isinstance(signal_data, Mapping):
        return 1.0
    if "container_weight" not in signal_data:
        return None if "container_coins" in signal_data else 1.0
    raw = signal_data["container_weight"]
    if isinstance(raw, bool):
        return None
    try:
        weight = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 0 < weight <= 1:
        return None
    if "container_coins" in signal_data:
        coins = signal_data["container_coins"]
        if (not isinstance(coins, list) or len(coins) < 2
                or not all(isinstance(c, str) and c.strip() for c in coins)):
            return None
        unique = {c.strip().upper() for c in coins}
        if (len(unique) != len(coins) or (asset is not None and str(asset).strip().upper() not in unique)
                or not math.isclose(weight, 1.0 / len(coins), rel_tol=1e-9)):
            return None
    return weight


def leg_weight(signal_data: Mapping[str, Any] | None) -> float:
    """Legacy display fallback. Evidence decisions use recorded_weight directly."""
    return recorded_weight(signal_data) or 1.0


def pool_by_day(rows: Iterable[tuple[object, object, object]]) -> list[float]:
    """Container return per UTC day from ``(closed_at, pnl, weight)`` rows, oldest first.

    ``pnl`` is the trade's return on the equity it was sized on and ``weight`` that
    equity's share of the strategy (``leg_weight``), so a day's return on the whole
    strategy is the weighted sum of its trades. Convert offset timestamps to
    UTC before assigning the day. Native SQLite timestamps are already UTC.
    """
    days: dict[str, float] = {}
    for closed_at, pnl, weight in rows:
        try:
            value = float(pnl) * float(weight)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        try:
            stamp = datetime.fromisoformat(str(closed_at).replace("Z", "+00:00"))
            day = (stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp).date().isoformat()
        except (ValueError, OverflowError):
            continue
        days[day] = days.get(day, 0.0) + value
    return [days[day] for day in sorted(days)]


# --- What the UI shows (read side) ---------------------------------------------------
# The strategy row keeps its home symbol, so the UI reads the frozen list and each
# coin's share of the record from these helpers. Callers read the KV record.


def coin_key(value: object) -> str:
    """``UNI``, ``UNI/USDT``, ``UNI-USDT``, ``UNIUSDT`` and ``UNI/USDT:USDT`` all read as ``UNI``."""
    raw = str(value or "").strip().upper()
    if not raw:
        return ""
    for sep in ("/", "-", "_", ":"):
        if sep in raw:
            raw = raw.split(sep, 1)[0]
            break
    for suffix in ("PERP", "USDT", "USDC", "USD"):
        if raw.endswith(suffix) and len(raw) > len(suffix):
            raw = raw[: -len(suffix)]
            break
    return raw.strip()


def leg_symbol(coin: str, home_symbol: str) -> str:
    """The pair a leg trades: the coin against the home symbol's quote (``UNI/USDT``)."""
    home = str(home_symbol or "").strip().upper()
    quote = "USDT"
    for sep in ("/", "-"):
        if sep in home:
            quote = home.split(sep, 1)[1].split(":")[0] or quote
            break
    return f"{coin}/{quote}"


def trade_coin(trade: Mapping[str, Any], home_symbol: str) -> str:
    """The coin a trade row traded: its ``asset``, else the strategy's home coin."""
    return coin_key(trade.get("asset")) or coin_key(trade.get("symbol")) or coin_key(home_symbol)


def container_view(
    record: Mapping[str, Any] | None,
    symbol: str | None,
    config: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """What the UI shows of a strategy's frozen record (``kv_key``), or None for single-coin.

    ``trading`` is False when the record exists but multi-coin paper is switched
    off (Settings, or the Strict paper preset): the list is kept, only the home
    coin trades.
    """
    coins = coins_from_record(record, coin_key(symbol) or None)
    if not coins or not isinstance(record, Mapping):
        return None
    home_symbol = str(symbol or "").strip().upper()
    return {
        "coins": coins,
        "symbols": [leg_symbol(coin, home_symbol) for coin in coins],
        "home": coins[0],
        "frozen_at": str(record.get("frozen_at") or "") or None,
        "source": str(record.get("source") or "") or None,
        "breadth_verdict": record.get("breadth_verdict"),
        "breadth_finished_at": record.get("breadth_finished_at"),
        "weight": round(1.0 / len(coins), 6),
        "trading": bool(settings(config)["multi_coin_enabled"]),
        "tested_coins": [coin_key(c) for c in record.get("tested_coins") or [] if coin_key(c)]
        if "tested_coins" in record
        else (list(coins) if str(record.get("source") or "") == "breadth" else []),
        "hand_edited": bool(record.get("edited_at")),
        "edited_at": str(record.get("edited_at") or "") or None,
    }


def _finite(value: object) -> float | None:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def coin_breakdown(
    closed: Iterable[Mapping[str, Any]],
    open_positions: Iterable[Mapping[str, Any]],
    coins: list[str] | None,
    home: str,
) -> list[dict[str, Any]]:
    """Each coin's forward record: container coins first (in list order), then any other coin traded.

    ``closed`` rows carry ``coin``, ``pnl`` (USD, may be None) and ``closed_at``;
    ``open_positions`` rows carry ``coin``, ``side`` and ``unrealized_pnl``.
    """
    order = [c for c in (coins or [home]) if c]
    rows: dict[str, dict[str, Any]] = {}

    def row(coin: str) -> dict[str, Any]:
        if coin not in rows:
            rows[coin] = {
                "coin": coin,
                "home": coin == home,
                "in_container": coin in order,
                "closed_count": 0,
                "measured_count": 0,
                "wins": 0,
                "win_rate_pct": None,
                "realized_pnl_usd": 0.0,
                "open_count": 0,
                "open_sides": [],
                "unrealized_pnl_usd": 0.0,
                "last_closed_at": None,
            }
        return rows[coin]

    for coin in order:
        row(coin)
    for trade in closed:
        coin = str(trade.get("coin") or home)
        entry = row(coin)
        entry["closed_count"] += 1
        pnl = _finite(trade.get("pnl"))
        if pnl is not None:
            entry["measured_count"] += 1
            entry["realized_pnl_usd"] += pnl
            if pnl > 0:
                entry["wins"] += 1
        closed_at = str(trade.get("closed_at") or "") or None
        if closed_at and (entry["last_closed_at"] is None or closed_at > entry["last_closed_at"]):
            entry["last_closed_at"] = closed_at
    for position in open_positions:
        coin = str(position.get("coin") or home)
        entry = row(coin)
        entry["open_count"] += 1
        side = str(position.get("side") or "").strip().lower()
        if side and side not in entry["open_sides"]:
            entry["open_sides"].append(side)
        entry["unrealized_pnl_usd"] += _finite(position.get("unrealized_pnl")) or 0.0

    from forven.trade_measurement import report_totals

    for entry in rows.values():
        measured = entry["measured_count"]
        if measured:
            entry["win_rate_pct"] = round(entry["wins"] / measured * 100.0, 4)
        entry.update(report_totals(entry["closed_count"], measured, entry["realized_pnl_usd"], digits=4))
        entry["realized_pnl_usd"] = entry["net_pnl_usd"]
        entry["unrealized_pnl_usd"] = round(entry["unrealized_pnl_usd"], 4)

    rank = {coin: index for index, coin in enumerate(order)}
    return sorted(rows.values(), key=lambda e: (rank.get(e["coin"], len(rank)), e["coin"]))


# --- Editing the list by hand ------------------------------------------------------
# The operator may change a strategy's coins at any time. The breadth test's own
# choice is kept as ``tested_coins`` and every coin it did not pick is marked as
# added by hand: a hand-picked coin carries no breadth evidence, and the live gate
# holds containers regardless (``multi_coin_live_review``).

MAX_EDITED_COINS = 15
_COIN_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")


def edited_record(
    previous: Mapping[str, Any] | None,
    home: str,
    coins: Iterable[object],
    now: str,
    *,
    actor: str = "ui",
) -> dict[str, Any]:
    """The record after the operator sets the coin list, home coin first.

    ``coins`` may omit the home coin (it always trades) and may name pairs
    (``UNI/USDT``). A list of only the home coin is kept as a record so the
    breadth test does not choose again. Raises ValueError for a bad list.
    """
    home_coin = coin_key(home)
    if not home_coin:
        raise ValueError("the strategy has no home coin")
    out: list[str] = [home_coin]
    for raw in coins:
        coin = coin_key(raw)
        if not coin:
            continue
        if not set(coin) <= _COIN_CHARS or len(coin) > 15:
            raise ValueError(f"{str(raw).strip()!r} is not a coin symbol")
        if coin not in out:
            out.append(coin)
    if len(out) > MAX_EDITED_COINS:
        raise ValueError(f"at most {MAX_EDITED_COINS} coins, home coin included")

    prev = previous if isinstance(previous, Mapping) else {}
    prev_coins = [coin_key(c) for c in prev.get("coins") or [] if coin_key(c)]
    if prev_coins and prev_coins[0] != home_coin:
        prev, prev_coins = {}, []  # the strategy moved to another coin: start over
    if "tested_coins" in prev:
        tested = [coin_key(c) for c in prev.get("tested_coins") or [] if coin_key(c)]
    elif str(prev.get("source") or "") == "breadth":
        tested = list(prev_coins)
    else:
        tested = []
    prev_added = prev.get("added_at") if isinstance(prev.get("added_at"), Mapping) else {}
    frozen_at = str(prev.get("frozen_at") or "") or now
    added_at: dict[str, str] = {}
    for coin in out[1:]:
        if coin in prev_coins:
            if prev_added.get(coin):
                added_at[coin] = str(prev_added[coin])
        else:
            added_at[coin] = now  # records forward from now, never replays its history
    return {
        "coins": out,
        "home": home_coin,
        "frozen_at": frozen_at,
        "source": "breadth" if tested and out == tested else "manual",
        "tested_coins": tested,
        "added_at": added_at,
        "edited_at": now,
        "edited_by": actor,
        "breadth_verdict": prev.get("breadth_verdict"),
        "breadth_finished_at": prev.get("breadth_finished_at"),
    }


def coin_since(record: Mapping[str, Any] | None, coin: str) -> str | None:
    """When ``coin`` started recording in its container: its own add time, else the freeze."""
    if not isinstance(record, Mapping):
        return None
    added = record.get("added_at") if isinstance(record.get("added_at"), Mapping) else {}
    return str(added.get(coin) or record.get("frozen_at") or "") or None
