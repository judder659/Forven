"""Canonical market regime labels shared by simulation, configuration and detection."""

# Regime classifications
TREND_UP = "TREND_UP"
TREND_DOWN = "TREND_DOWN"
RANGE_BOUND = "RANGE_BOUND"
HIGH_VOL = "HIGH_VOL"
_CANONICAL_REGIMES = {TREND_UP, TREND_DOWN, RANGE_BOUND, HIGH_VOL}

_REGIME_ALIASES = {
    "RANGE": RANGE_BOUND,
    "RANGE_BOUND": RANGE_BOUND,
    "SIDEWAYS": RANGE_BOUND,
    "MEAN_REVERSION": RANGE_BOUND,
    "TRANSITIONAL": HIGH_VOL,
    "VOLATILE": HIGH_VOL,
    "HIGH_VOL": HIGH_VOL,
    "HIGH_VOLATILITY": HIGH_VOL,
    "TREND_UP": TREND_UP,
    "TRENDING_UP": TREND_UP,
    "UPTREND": TREND_UP,
    "BULL": TREND_UP,
    "BULLISH": TREND_UP,
    "TREND_DOWN": TREND_DOWN,
    "TRENDING_DOWN": TREND_DOWN,
    "DOWNTREND": TREND_DOWN,
    "BEAR": TREND_DOWN,
    "BEARISH": TREND_DOWN,
}

_REGIME_GROUP_ALIASES = {
    "TREND": {TREND_UP, TREND_DOWN},
    "TRENDING": {TREND_UP, TREND_DOWN},
}


def normalize_regime_label(value: object) -> str | None:
    """Normalize regime aliases to the canonical regime constants."""
    raw = str(value or "").strip().upper()
    if not raw:
        return None
    if raw in _CANONICAL_REGIMES:
        return raw
    return _REGIME_ALIASES.get(raw)


def coerce_compatible_regimes(raw: object) -> set[str]:
    """Normalize a compatible-regime payload into canonical regime labels."""
    if raw is None:
        return set()
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, (list, tuple, set)):
        values = list(raw)
    else:
        return set()

    compatible: set[str] = set()
    for value in values:
        raw_value = str(value or "").strip().upper()
        if not raw_value:
            continue
        grouped = _REGIME_GROUP_ALIASES.get(raw_value)
        if grouped:
            compatible.update(grouped)
            continue
        normalized = normalize_regime_label(value)
        if normalized:
            compatible.add(normalized)
    return compatible
