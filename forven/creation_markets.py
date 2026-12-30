"""Which market each autonomous strategy-creation task builds on.

Left to choose, the creation agents built nearly every strategy on BTC (289 of
323 on 2026-10-19/20), the most-searched and hardest market, and some on
symbols that are not markets at all ("CRYPTO", "PERP"). Each autonomous
creation task is now assigned one coin from the liquid universe: the liquid
majors in ``CANDIDATE_BASES`` that this install stores with at least
``MIN_HISTORY_DAYS`` of current 1h or 4h history, least-used first by agent
registrations and outstanding or fruitless assignments over ``BALANCE_DAYS``
days. An install with none stored leaves the choice to the agent.

``non_market_reason`` names symbols that are not a tradable market, which
intake archives as untestable and the create tools refuse.

First-party reads go through importlib so this module adds no edge into the
first-party import cycle.
"""

from __future__ import annotations

import importlib
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

log = logging.getLogger("forven.creation_markets")

# Liquid majors with deep exchange history, in tie-break order.
CANDIDATE_BASES = (
    "BTC", "ETH", "SOL", "ZEC", "XRP", "NEAR", "UNI", "BNB",
    "ADA", "AAVE", "LINK", "LTC", "AVAX", "DOGE", "SUI",
    "BCH", "TRX", "DOT",
)
# Top-liquidity venues with tight enough spreads for 1h intraday strategies.
TOP_INTRADAY_BASES = frozenset({"BTC", "ETH", "SOL", "ZEC", "XRP", "NEAR"})
QUOTE = "USDT"
MIN_HISTORY_DAYS = 365
BALANCE_DAYS = 7
_TIMEFRAMES = ("4h", "1h")

# Words agents have used as a "symbol" that name no market.
_GENERIC_WORDS = frozenset({
    "", "ALL", "ALT", "ALTCOIN", "ALTCOINS", "ALTS", "ANY", "BASKET", "COIN", "COINS",
    "CRYPTO", "CRYPTOS", "FUTURE", "FUTURES", "INDEX", "MARKET", "MARKETS", "MULTI", "NA",
    "NONE", "PERP", "PERPS", "PERPETUAL", "PERPETUALS", "SPOT", "SWAP", "SYMBOL", "TOKEN",
    "TOKENS", "UNIVERSE", "USD", "USDC", "USDT",
})
# Exchange / ccxt venue ids agents have passed as the base ("BINANCEUSDM/USDT",
# "BINANCE:AVAXUSDT/USDT"): a venue, not a coin.
_VENUE_WORDS = frozenset({
    "BINANCE", "BINANCEUS", "BINANCEUSDM", "BINANCECOINM", "BYBIT", "OKX", "HYPERLIQUID",
    "COINBASE", "KRAKEN", "KUCOIN", "BITGET", "MEXC", "BITMEX", "DERIBIT", "HUOBI", "CCXT",
})


def _base(symbol: object) -> str:
    parts = [p for p in re.split(r"[/\-_:]", str(symbol or "").strip().upper()) if p]
    return parts[0] if parts else ""


def non_market_reason(symbol: object) -> str | None:
    """Readable reason when ``symbol`` names no tradable market, else None."""
    raw = str(symbol or "").strip()
    if _base(raw) in _GENERIC_WORDS:
        return f'"{raw}" is not a market symbol; use a coin such as ETH/USDT'
    if _base(raw) in _VENUE_WORDS:
        return f'"{raw}" names an exchange, not a market; use a coin such as ETH/USDT'
    return None


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _meets_live_volume_floor(base: str) -> bool:
    """True unless Hyperliquid 24h volume is measured below the live floor.

    Fails open when volume telemetry is unavailable (offline/tests/guard off)
    so unit tests and offline installs keep their dataset-based universe.
    """
    try:
        info = importlib.import_module("forven.live_liquidity").volume_floor(base)
    except Exception:
        return True
    if isinstance(info, Mapping) and info.get("ok") is False:
        return False
    return True


def liquid_universe(datasets: Iterable[Mapping[str, Any]] | None = None) -> list[str]:
    """``BASE/USDT`` markets from ``CANDIDATE_BASES`` this install can test.

    A market qualifies with a stored 1h or 4h series of ``MIN_HISTORY_DAYS``+
    days that is not a dead market (``forven.dataeng.dead_markets``). When
    scanning live datasets (``datasets is None``), coins measured below the
    live Hyperliquid 24h volume floor are also excluded so creation compute is
    not spent on markets that cannot graduate to live.
    """
    live_scan = datasets is None
    try:
        if datasets is None:
            datasets = importlib.import_module("forven.data").scan_datasets()
        rows = [dict(row) for row in datasets if isinstance(row, Mapping)]
        dead = importlib.import_module("forven.dataeng.dead_markets").dead_market_index(rows)
    except Exception as exc:
        log.warning("creation markets: dataset scan failed: %s", exc)
        return []
    min_span = timedelta(days=MIN_HISTORY_DAYS)
    deep: set[str] = set()
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().upper().replace("/", "-")
        timeframe = str(row.get("timeframe") or "").strip()
        if timeframe not in _TIMEFRAMES or (symbol, timeframe) in dead:
            continue
        start, end = _parse_ts(row.get("start_ts")), _parse_ts(row.get("end_ts"))
        if start is None or end is None or end - start < min_span:
            continue
        base, _, quote = symbol.partition("-")
        if quote == QUOTE:
            deep.add(base)
    candidates = [f"{base}/{QUOTE}" for base in CANDIDATE_BASES if base in deep]
    if live_scan and candidates:
        liquid = [m for m in candidates if _meets_live_volume_floor(_base(m))]
        if liquid:
            return liquid
    return candidates


def pick_creation_timeframe(market: str, ordinal: int) -> str:
    """Diversify explore creation timeframes (~70% 4h, ~20% 1h on top-liquid coins, ~10% 1d)."""
    slot = int(ordinal) % 10
    if slot == 9:
        return "1d"
    if _base(market) in TOP_INTRADAY_BASES and slot in (2, 7):
        return "1h"
    return "4h"


def recent_agent_counts(days: int = BALANCE_DAYS) -> dict[str, int]:
    """Count registrations and give each internal task without one a single turn.

    Otherwise a string of abstentions sends every free slot back to the same
    first market. A registered strategy already counts, including its variants.
    """
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    get_db = importlib.import_module("forven.db").get_db
    creation = importlib.import_module("forven.strategy_creation")
    counts: dict[str, int] = {}
    with get_db() as conn:
        rows = conn.execute(
            """WITH registered AS (
                   SELECT symbol, TRIM(origin_task_id) AS ref FROM strategies
                   WHERE TRIM(origin_task_id) <> '' AND datetime(created_at) >= datetime(:since)
               ), turns AS (
                   SELECT symbol FROM registered
                   UNION ALL
                   SELECT json_extract(input_data, '$.target_symbol') FROM agent_tasks
                   WHERE type=:type AND agent_id=:agent AND source='system'
                     AND datetime(created_at) >= datetime(:since)
                     AND COALESCE(display_id, '') NOT IN (SELECT ref FROM registered)
                     AND CAST(id AS TEXT) NOT IN (SELECT ref FROM registered)
                     AND CASE WHEN json_valid(input_data) THEN
                         json_extract(input_data, '$.origin_mode')=:origin
                         AND COALESCE(json_extract(input_data, '$.outside_idea'), 0)=0
                         AND json_type(input_data, '$.target_symbol')='text' END
               )
               SELECT symbol, COUNT(*) AS n FROM turns GROUP BY symbol""",
            {"since": since, "type": creation.CREATION_TASK_TYPE, "agent": creation.CREATION_AGENT_ID,
             "origin": creation.AUTONOMOUS_ORIGIN},
        ).fetchall()
    for row in rows:
        base = _base(row["symbol"])
        counts[base] = counts.get(base, 0) + int(row["n"] or 0)
    return counts


def pick_creation_markets(count: int, *, universe: list[str] | None = None) -> list[str | None]:
    """One market per new creation task, least-used coin first.

    Each pick counts as used, so tasks queued together get different coins.
    Returns ``None`` entries when the install has no liquid universe.
    """
    count = max(0, int(count))
    if universe is None:
        universe = liquid_universe()
    if not universe:
        return [None] * count
    try:
        used = recent_agent_counts()
    except Exception as exc:
        log.warning("creation markets: recent counts unavailable: %s", exc)
        used = {}
    # Also weight existing live/paper cohort coin counts so autonomous discovery
    # prioritizes under-represented markets instead of piling onto crowded coins.
    try:
        pf = importlib.import_module("forven.gauntlet.portfolio_fit")
        for coin, n_active in (pf.active_portfolio_coin_counts(include_paper=True) or {}).items():
            used[coin] = used.get(coin, 0) + int(n_active)
    except Exception:
        pass
    order = {market: index for index, market in enumerate(universe)}
    picks: list[str | None] = []
    for _ in range(count):
        market = min(universe, key=lambda m: (used.get(_base(m), 0), order[m]))
        used[_base(market)] = used.get(_base(market), 0) + 1
        picks.append(market)
    return picks


def market_assignment_text(
    market: str,
    universe: list[str],
    *,
    comparison: str | None = None,
    assigned_only: bool = False,
    timeframe: str | None = None,
    preview_only: bool = False,
) -> str:
    """Task-description paragraph assigning ``market`` to a creation task."""
    if preview_only:
        return (
            f"Use {market} as the primary market and {comparison} for comparison only. "
            "BTC is a reference input only. Report the paired results and stop."
        )
    tf_note = (
        f' Target timeframe: build and register on {timeframe} (set `_timeframe` to "{timeframe}").'
        if timeframe
        else ""
    )
    if comparison or assigned_only:
        peer = f"Treat {comparison} as a comparison only. " if comparison else ""
        return (
            f"Market: build this strategy on {market} (set its asset to {market}). "
            f"{peer}Register only the predeclared implementation on {market}. "
            f"If the primary result is weak or unavailable, report it and keep the original assignment.{tf_note}"
        )
    others = ", ".join(m for m in universe if m != market)
    return (
        f"Market: build this strategy on {market} (set its asset to {market}). Markets are "
        "assigned so ideas spread across liquid coins instead of piling onto BTC, the "
        "most-searched market. If the idea cannot work on it, use another liquid market"
        + (f" ({others})" if others else "")
        + f" and say why.{tf_note}"
    )
