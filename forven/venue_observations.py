"""Public asset contexts. Indicated funding is never a settlement receipt."""
from __future__ import annotations

import math
from typing import Any

_cache: dict[str, dict[str, Any]] = {}


def capture(universe: list, contexts: list, received_ms: int) -> list[dict[str, Any]]:
    """Update the observation cache and return the rows for the collector to persist."""
    rows = []
    for meta, ctx in zip(universe, contexts, strict=True):
        if not isinstance(meta, dict) or not isinstance(ctx, dict) or not meta.get("name"):
            continue
        coin = str(meta["name"]).upper()
        row = dict(asset=coin, received_ms=received_ms)
        for key, field in (("markPx", "mark_usd"), ("oraclePx", "oracle_usd"), ("premium", "premium"),
                           ("funding", "indicated_hourly_rate"), ("openInterest", "oi_units")):
            try:
                value = float(ctx[key])
                if math.isfinite(value) and (field in ("premium", "indicated_hourly_rate") or value > 0):
                    row[field] = value
            except (KeyError, ValueError, TypeError):
                continue
        rows.append(row)
    if rows:
        _cache.update({r["asset"]: r for r in rows})
    return rows


def context(network: str, asset: str, known_ms: int) -> dict | None:
    item = _cache.get(asset)
    if network == "mainnet" and item and 0 <= known_ms - item["received_ms"] <= 3600000:
        return {**item, "age_ms": known_ms - item["received_ms"]}
    return None


def depth(item: dict) -> dict:
    quote = item.get("decision_quote") or item.get("first_quote")
    if not quote:
        return {"reason": "missing_quote"}
    bid, ask = float(quote["bid"]), float(quote["ask"])
    available = float(quote["ask_units" if item["side"] == "long" else "bid_units"])
    size = item.get("rounded_units") or item.get("authorized_units")
    return {"spread_bps": 20000 * (ask - bid) / (ask + bid), "top_units": available,
            "covers_size": available >= float(size) if size and float(size) > 0 else None}
