"""Versioned paper funding diagnostics. A proposal never modifies an execution."""

from __future__ import annotations

import math
import sqlite3
from typing import Any

from forven.evidence_quality import stop_issue
from forven.funding_observations import fingerprint, observation
from forven.trade_payload import parse_trade_signal_data


def proposal(conn: sqlite3.Connection, trade_id: str) -> dict[str, Any]:
    """Only retry the recorded interval, venue and units. Legacy proposals require provenance review."""
    from forven.market_data import resolve_market_data_source
    from forven.scanner import _late_trade_funding

    raw = conn.execute(
        "SELECT * FROM trades WHERE id=? AND execution_type='paper' AND status='CLOSED'",
        (trade_id,),
    ).fetchone()
    base = {
        "version": 1,
        "trade_id": trade_id,
        "authority": "review_only",
        "status": "unavailable",
    }
    if not raw:
        return {**base, "reason": "closed_paper_row_required"}
    row = dict(raw)
    sd = parse_trade_signal_data(row["signal_data"])
    prior = sd.get("funding_evidence") or {}
    if (
        not isinstance(prior, dict)
        or sd.get("funding_complete") is not False
        or not sd.get("kernel_managed")
        or sd.get("paper_test_simulation")
        or sd.get("forced_test_signal")
        or stop_issue(row, sd)
        or row["direction"] not in ("long", "short")
        or not sd.get("validation_result_id")
        or not isinstance(sd.get("execution_assumptions"), dict)
        or sd["execution_assumptions"].get("include_funding") is not True
    ):
        return {**base, "reason": "ineligible_evidence"}
    from forven.execution_results import kernel_terms_match
    from forven.transition_evidence import (
        VISIBLE_BASELINE_SQL,
        result_object,
        evidence_timestamp,
    )

    if prior and any(
        prior.get(field)
        and evidence_timestamp(prior[field]) != evidence_timestamp(row[col])
        for field, col in (
            ("required_from", "opened_at"),
            ("required_until", "closed_at"),
        )
    ):
        return {**base, "reason": "interval_mismatch"}
    reference = conn.execute(
        f"""SELECT br.config_json,br.timeframe FROM backtest_results br
        WHERE br.result_id=? AND br.strategy_id=? AND {VISIBLE_BASELINE_SQL}""",
        (sd["validation_result_id"], row["strategy_id"]),
    ).fetchone()
    contract = (
        (result_object(reference[0]) or {}).get("execution_contract")
        if reference
        else None
    )
    if reference and (
        reference[1] != row["timeframe"]
        or not isinstance(contract, dict)
        or not kernel_terms_match(row, sd, contract)
    ):
        return {**base, "reason": "contract_mismatch"}
    venue = resolve_market_data_source()
    if prior and (prior.get("venue") != venue or prior.get("asset") != row["asset"]):
        return {**base, "reason": "source_mismatch"}
    equity, leverage, units, price = (
        sd.get("kernel_equity_at_entry"),
        row["leverage"],
        row["size"],
        row["fill_entry_price"],
    )
    if not all(
        type(n) in (int, float) and math.isfinite(n) and n > 0
        for n in (equity, leverage, units, price)
    ):
        return {**base, "reason": "missing_sizing"}
    fraction = units * price / (equity * leverage)
    obs = observation(row["opened_at"], row["closed_at"], row["asset"], venue)
    gain, complete = _late_trade_funding(
        None,
        row["direction"],
        row["opened_at"],
        row["closed_at"],
        leverage,
        fraction,
        row["timeframe"] or "1h",
        asset=row["asset"],
        evidence=obs,
    )
    if not complete or obs.get("venue") != venue or not obs.get("prints_digest"):
        return {**base, "reason": "insufficient_observations", "observation": obs}
    return {
        **base,
        "status": "proposal",
        "original_digest": fingerprint(row),
        "observation": obs,
        "source_confirmed": bool(prior),
        "contract_matched": bool(reference and contract),
        "validation_result_id": sd["validation_result_id"],
        "recorded_funding_usd": sd.get("funding_usd"),
        "proposed_funding_usd": round(-gain * equity, 6),
        "requires": [
            "verify_original_source",
            "match_confirmation_contract",
            "verify_settlement_amounts",
        ],
    }
