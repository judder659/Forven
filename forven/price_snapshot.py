"""Share mark validation across live events and dashboard refreshes."""

import math
import time

# Match the scanner's mark freshness bound. A keepalive cannot refresh a quote.
PRICE_MAX_AGE_SECONDS = 120


def finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def fresh_prices(daemon: dict) -> dict[str, float]:
    stamp = finite_number(daemon.get("last_tick_ts"))
    values = daemon.get("last_prices")
    if not isinstance(values, dict) or stamp is None or not 0 <= time.time() - stamp <= PRICE_MAX_AGE_SECONDS:
        return {}
    return {
        asset: value for asset, raw in values.items()
        if isinstance(asset, str) and (value := finite_number(raw)) is not None and value > 0
    }
