"""Shared portfolio limit definitions and leverage arithmetic. No database or venue I/O."""

import math
import re


def _coerce_non_negative_float(value: object) -> float | None:
    try:
        parsed = float(value)
    except Exception:
        return None
    if isinstance(value, bool) or not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed


# Correlation groups — assets in same group are treated as one correlated pool
CORRELATION_GROUPS = {
    "crypto_major": ["BTC", "ETH", "SOL", "BNB", "AVAX", "LINK", "MATIC"],
}

# Reverse lookup
ASSET_GROUP = {}
for group, assets in CORRELATION_GROUPS.items():
    for asset in assets:
        ASSET_GROUP[asset] = group


_PORTFOLIO_BUDGET_DEFAULTS = {
    "live_max_total_open_risk_pct": 5.0,
    "live_max_asset_exposure_pct": 150.0,
    "live_max_group_exposure_pct": 200.0,
    # CORR-1: cap on the MEASURED correlation-weighted (effective) exposure —
    # catches what the static group cap can't: drifting correlations, cross-
    # group pairs, and direction offsets (see forven.portfolio_correlation).
    "live_max_effective_exposure_pct": 200.0,
    "live_hard_max_per_trade_risk_pct": 2.0,
    "live_hard_max_order_notional_pct": 100.0,
    "live_max_book_margin_pct": 80.0,
}


def _budget_pct_setting(settings: dict, key: str) -> float:
    try:
        raw = settings.get(key)
        value = (
            float(raw) if raw is not None else float(_PORTFOLIO_BUDGET_DEFAULTS[key])
        )
    except (TypeError, ValueError):
        value = float(_PORTFOLIO_BUDGET_DEFAULTS[key])
    if not math.isfinite(value):
        value = float(_PORTFOLIO_BUDGET_DEFAULTS[key])
    return max(value, 0.0)


def exchange_margin_leverage(
    leverage: object, signal_data: dict | None = None
) -> float:
    """The whole-number leverage the venue holds a position at (BOOK-MARGIN-1).

    Prefers the recorded ``exchange_leverage`` (LEV-EXACT-1 rows). Otherwise floors
    the given leverage: a floor never understates margin, and older fractional rows
    were held at round-to-nearest, which is never below the floor."""
    recorded = _coerce_non_negative_float((signal_data or {}).get("exchange_leverage"))
    if recorded and recorded >= 1:
        return float(recorded)
    lev = _coerce_non_negative_float(leverage) or 1.0
    return max(1.0, float(math.floor(lev)))


def mainnet_limits(settings: dict, *, strict: bool = True) -> dict:
    """Apply the same non-relaxable ceilings to admission and the operator view."""
    effective = {**settings, "live_portfolio_budget_enabled": True}
    for name, maximum in _PORTFOLIO_BUDGET_DEFAULTS.items():
        value = settings.get(name)
        number = _coerce_non_negative_float(value) if value is not None else maximum
        if number is None:
            if strict:
                raise ValueError("risk_settings_invalid")
            # Preserve diagnostic behavior outside the strict entry path.
            number = _budget_pct_setting(settings, name)
        effective[name] = min(maximum, number)
    return effective


def wallet_evidence(account: dict) -> dict[str, str] | None:
    """Preserve actual wallet inputs separately from rounded or fallback display values."""
    from forven.portfolio.sizing import decimal, fmt

    if (
        account.get("exposure_verified", True) is not True
        or account.get("degraded", False) is not False
    ):
        return None
    try:
        values = {
            k: decimal(account.get(k))
            for k in ("accountValue", "totalMarginUsed", "totalNtlPos")
        }
    except ValueError:
        return None
    if min(values.values()) < 0:
        return None
    return {k: fmt(v) for k, v in values.items()}


def verified_wallets(account: dict) -> dict[str, dict[str, str]]:
    """Refuse a missing book or a margin borrowed from an aggregate account."""
    from forven.portfolio.sizing import decimal

    values = account.get("entry_wallets")
    if (
        not isinstance(values, dict)
        or not values
        or account.get("network") != "mainnet"
    ):
        raise ValueError("wallet_margin_unknown")
    source = account.get("source")
    books = account.get("books") or {}
    expected = (
        {"main"}
        if source == "exchange"
        else set(books)
        if isinstance(books, dict) and source in ("books_aggregate", "books_only")
        else set()
    )
    if expected != set(values) or any(
        not isinstance(k, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,31}", k)
        or k.startswith("0x")
        for k in values
    ):
        raise ValueError("wallet_margin_unknown")
    if (source == "exchange" and books) or (
        source == "books_only" and "master" in values
    ):
        raise ValueError("wallet_margin_unknown")
    aggregate = wallet_evidence(account)
    if not aggregate:
        raise ValueError("wallet_margin_unknown")
    result = {}
    for name, raw in values.items():
        wallet = wallet_evidence(raw) if isinstance(raw, dict) else None
        if not wallet:
            raise ValueError("wallet_margin_unknown")
        # The legacy books breakdown is rounded to cents. It must still
        # identify the same wallet balances, even when the total is unchanged.
        if books:
            rounded = _coerce_non_negative_float(books[name])
            if rounded is None or round(float(wallet["accountValue"]), 2) != rounded:
                raise ValueError("wallet_totals_changed")
        result[name] = wallet
    for key in aggregate:
        # The daemon adds the exchange values as floats before publication.
        if not math.isclose(
            sum(decimal(v[key]) for v in result.values()),
            decimal(aggregate[key]),
            rel_tol=1e-12,
            abs_tol=1e-12,
        ):
            raise ValueError("wallet_totals_changed")
    return result
