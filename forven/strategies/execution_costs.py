"""Shared two-leg execution costs for the trading kernel and research studies."""


def confirmation_funding_complete(metrics: dict) -> bool:
    """Verify charges on the full run and the portion used for admission."""
    scored = metrics.get("out_of_sample", metrics)
    return isinstance(scored, dict) and all(
        proof.get("funding_applied") is True and proof.get("funding_complete") is True
        for proof in (metrics, scored)
    )


def selection_funding_incomplete(metrics: dict) -> bool:
    """Detect unpriced exposure in a trial, saved optimizer result or walk-forward.

    Older producers never emitted this flag. Where it is reported, a partial
    leg invalidates the comparison even if an older headline says complete.
    The comparison uses both training and test results (including degradation).
    """
    def incomplete(section: dict) -> bool:
        return "funding_complete" in section and section["funding_complete"] is not True

    sections = [metrics]
    for key in ("best_metrics", "aggregate_oos"):
        if isinstance(metrics.get(key), dict):
            sections.append(metrics[key])
    if isinstance(metrics.get("splits"), list):
        sections.extend(fold for fold in metrics["splits"] if isinstance(fold, dict))
    return any(
        incomplete(section)
        or any(
            isinstance(section.get(leg), dict) and incomplete(section[leg])
            for leg in ("in_sample", "out_of_sample")
        )
        for section in sections
    )


def round_trip_drag(fee_bps: float, slippage_bps: float, leverage: float) -> float:
    """Round-trip cost at unchanged price, as a fraction of account equity.

    This remains the public cost-rate helper.  At trade finalization the exit leg is
    scaled by ``exit_price / entry_price`` so costs are charged on the actual exit
    notional rather than assuming both legs have the entry notional.
    """
    return (
        2.0
        * (max(float(fee_bps or 0.0), 0.0) + max(float(slippage_bps or 0.0), 0.0))
        / 10000.0
        * max(float(leverage), 0.0)
    )


def trade_drag(round_trip_cost_at_entry: float, entry_price: float, exit_price: float) -> float:
    """Return exact two-leg drag for a fixed-unit position.

    Half of ``round_trip_cost_at_entry`` is the entry leg.  The other half is the
    exit leg and changes with the position's notional value.
    """
    if entry_price <= 0:
        return max(float(round_trip_cost_at_entry or 0.0), 0.0)
    exit_notional_ratio = max(float(exit_price or 0.0), 0.0) / entry_price
    return max(float(round_trip_cost_at_entry or 0.0), 0.0) * 0.5 * (1.0 + exit_notional_ratio)
