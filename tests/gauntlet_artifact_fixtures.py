"""Shared builders for PERSISTED gauntlet artifacts in gate tests.

The live/paper gates no longer score a strategy's stored ``metrics`` blob in
isolation: ``policy._strict_robustness_reject`` first calls
``_extract_gauntlet_verdict_payloads`` and rejects outright with

    "Live gate: robustness evidence unavailable (no usable gauntlet artifacts)"

when no usable ``backtest_results`` validation rows exist. A fixture that only
inserts a strategy row therefore never reaches the PF / overfitting / duration
logic it means to exercise — every assertion fails on the evidence precondition
instead.

Rows must also survive two provenance filters and a legitimacy check:

* ``engine_provenance.is_stale_engine_artifact`` — a row stamped with a
  different ``engine_version`` contributes no payload.
* ``data_provenance.is_stale_data_artifact`` — a row stamped with a different
  data fingerprint contributes no payload.
* ``gauntlet.legitimacy.validate_robustness_payload`` — per-type minimum
  evidence (fold counts, simulation counts, jitter iterations + a pass rate,
  cost-stress original/stressed metrics, >=2 regimes).

IMPORTANT: the engine stamp is read from ``BACKTEST_ENGINE_VERSION`` at call
time rather than hardcoded. The v2->v3->v4->v5 re-baselines silently rotted
every fixture that pinned a literal, because the version bump stales artifacts
by design but nothing staled the tests. Reading the constant keeps these
fixtures correct across future bumps. The data fingerprint is deliberately left
UNSTAMPED, which ``data_provenance`` grandfathers — these tests assert gate
arithmetic, not data provenance (``test_data_provenance.py`` owns that).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from forven.engine_provenance import BACKTEST_ENGINE_VERSION

__all__ = [
    "artifact_config_json",
    "bound_walk_forward",
    "passing_payloads",
    "insert_gauntlet_artifacts",
    "bind_validation_steps",
    "bind_adapter_confirmation",
    "seed_venue_comparison",
    "stub_paper_observations",
    "confirmation_config",
]


def seed_venue_comparison(symbol: str, timeframe: str, **overrides: object) -> None:
    """Supply one fresh, cached market comparison without any network access."""
    from forven.db import kv_set
    from forven.source_reconciliation import canonical_symbol, divergence_key

    kv_set(divergence_key(symbol, timeframe), {
        "symbol": canonical_symbol(symbol), "timeframe": timeframe, "status": "ok",
        "backtest_source": "binance", "live_venue": "hyperliquid",
        "overlap_bars": 480, "max_divergence_pct": 0.4, "mean_divergence_pct": 0.03,
        "last_common_close_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        "checked_at": datetime.now(timezone.utc).isoformat(), **overrides,
    })


def artifact_config_json(**extra) -> str:
    """A ``config_json`` blob stamped with the CURRENT engine version."""
    config = {"engine_version": BACKTEST_ENGINE_VERSION}
    config.update(extra)
    return json.dumps(config)


def bound_walk_forward(
    metrics: dict, *, contract: dict, baseline_result_id: str, start: str, end: str,
    as_of: str | None = None, params: dict | None = None, whole_window: bool = True,
) -> tuple[dict, dict]:
    """Attach a dated, confirmation-bound execution to a test's chosen fold scores."""
    from forven.market_data import INTERVAL_TO_MS
    from forven.transition_evidence import evidence_timestamp
    from forven.util import params_fingerprint

    symbol, timeframe = contract["asset"], contract["timeframe"]
    bar = timedelta(milliseconds=INTERVAL_TO_MS[timeframe])
    first, last = evidence_timestamp(start), evidence_timestamp(end)
    assert first and last
    if not whole_window:
        first += contract["warmup"] * bar
    prefix = first - 1000 * bar
    splits = []
    count = len(metrics["splits"])
    width = ((last - first) // bar + 1) // count
    assert width >= 2
    funding = {"funding_applied": True, "funding_complete": True} if contract["include_funding"] else {}
    for i, fold in enumerate(metrics["splits"]):
        left = first + i * width * bar
        right = last if i == count - 1 else left + (width - 1) * bar
        ins = {**funding, "sharpe": 4 / 3, "total_trades": 24, **fold.get("in_sample", {})}
        oos = {**funding, "sharpe": fold.get("oos_sharpe"), "total_trades": fold.get("oos_trades", 8),
               **fold.get("out_of_sample", {})}
        splits.append({
            **fold, "split": i + 1, "date_range": {
                "start": prefix.isoformat(), "train_end": (left - bar).isoformat(),
                "split_at": left.isoformat(), "end": right.isoformat(),
            },
            "in_sample": {**ins, "start_date": prefix.isoformat(), "end_date": (left - bar).isoformat()},
            "out_of_sample": {**oos, "start_date": left.isoformat(), "end_date": right.isoformat()},
        })
    avg_is = sum(fold["in_sample"]["sharpe"] for fold in splits) / count
    avg_oos = sum(fold["out_of_sample"]["sharpe"] for fold in splits) / count
    total = sum(fold["out_of_sample"]["total_trades"] for fold in splits)
    aggregate = {**funding, "total_trades": total, "trades": total, **metrics.get("aggregate_oos", {})}
    dates = {"start_date": prefix.isoformat(), "oos_start": first.isoformat(), "end_date": last.isoformat(),
             "as_of": as_of, "symbol": symbol, "timeframe": timeframe}
    return (
        {"avg_is_sharpe": round(avg_is, 5), "avg_oos_sharpe": round(avg_oos, 5),
         "degradation": round(1 - avg_oos / avg_is, 5) if avg_is > 0 else 1,
         **metrics, **dates, "splits": splits, "execution_contract": contract, "trade_mode": contract["trade_mode"],
         "aggregate_oos": aggregate},
        {"engine_version": BACKTEST_ENGINE_VERSION, "status": "succeeded", "baseline_result_id": baseline_result_id,
         "params_hash": params_fingerprint(contract["params"] if params is None else params),
         "execution_identity": contract["execution_identity"],
         "request": {**dates, "n_splits": count, "baseline_result_id": baseline_result_id}},
    )


def bind_adapter_confirmation(strategy_id: str, workflow_id: str) -> str:
    """Create the dated confirmation used by workflow adapter and status tests."""
    from forven.db import get_db

    result_id = f"confirmation-{workflow_id}"
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO backtest_results (
                result_id, strategy_id, result_type, symbol, timeframe, start_date, end_date, metrics_json, config_json, created_at
            )
            SELECT ?, id, 'backtest', symbol, timeframe, '2025-01-01', '2026-01-01',
                   '{"total_trades": 25}', '{}', '2026-04-23T00:00:00+00:00'
            FROM strategies WHERE id=?
            """,
            (result_id, strategy_id),
        )
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed', result_id=? "
            "WHERE workflow_id=? AND step_key='confirmation_backtest'",
            (result_id, workflow_id),
        )
    return result_id


def bind_validation_steps(conn: sqlite3.Connection, workflow_id: str) -> None:
    """Attach the fixture's persisted verdict rows to their actual workflow steps."""
    for row in conn.execute(
        """SELECT br.result_type, br.result_id FROM gauntlet_workflows w
           JOIN backtest_results br ON br.strategy_id=w.strategy_id WHERE w.id=? ORDER BY br.rowid""",
        (workflow_id,),
    ):
        kind = row["result_type"]
        if kind not in {"walk_forward", "monte_carlo", "param_jitter", "cost_stress", "regime_split"}:
            continue
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed',result_id=? WHERE workflow_id=? AND step_key=?",
            (row["result_id"], workflow_id, "parameter_jitter" if kind == "param_jitter" else kind),
        )


def passing_payloads() -> dict[str, dict]:
    """Per-type ``metrics_json`` payloads that clear the strict live battery.

    Values sit comfortably inside the Default-preset thresholds so a gate
    rejection in a test always points at the knob under test rather than at the
    scaffolding: WFA degradation 10% (limit 35%), 40 OOS trades (min 20), OOS
    Sharpe 1.20 (floor 0.30), MC percentile 0.85 (min 0.65), cost-stressed
    Sharpe 0.90 (min 0.30), 75% profitable regimes (min 50%).
    """
    return {
        "walk_forward": {
            "status": "succeeded",
            "verdict": "PASS",
            "n_folds": 5,
            "splits": [{"oos_sharpe": 1.2, "oos_trades": 8} for _ in range(5)],
            "degradation": 0.10,
            "total_oos_trades": 40,
            "avg_oos_sharpe": 1.20,
        },
        "monte_carlo": {
            "status": "succeeded",
            "verdict": "PASS",
            "n_simulations": 1000,
            "n_trades": 60,
            "max_dd_p95_ratio": 0.15,
            "percentile_score": 0.85,
        },
        "param_jitter": {
            "status": "succeeded",
            "verdict": "PASS",
            "n_iterations": 25,
            "pass_rate": 0.80,
        },
        "cost_stress": {
            "status": "succeeded",
            "verdict": "PASS",
            "original": {"sharpe_ratio": 1.30, "total_trades": 60},
            "stressed": {"sharpe_ratio": 0.90, "total_trades": 60},
            "degradation_pct": 30.0,
            "stressed_sharpe": 0.90,
        },
        "regime_split": {
            "status": "succeeded",
            "verdict": "PASS",
            "n_regimes": 4,
            "regimes": [
                {"regime": "uptrend", "profitable": True},
                {"regime": "downtrend", "profitable": True},
                {"regime": "chop", "profitable": True},
                {"regime": "highvol", "profitable": False},
            ],
            "profitable_regime_pct": 0.75,
        },
    }


def insert_gauntlet_artifacts(
    conn,
    strategy_id: str,
    *,
    symbol: str = "BTC/USDT",
    timeframe: str = "1h",
    overrides: dict[str, dict] | None = None,
    created_at: str | None = None,
) -> None:
    """Persist one passing validation row per gauntlet test type.

    ``overrides`` merges per-type keys into the default payloads so a test can
    push a single dimension out of tolerance (e.g.
    ``overrides={"walk_forward": {"degradation": 0.90}}``) while the rest of the
    battery stays clean.
    """
    payloads = passing_payloads()
    for test_type, extra in (overrides or {}).items():
        payloads.setdefault(test_type, {}).update(extra)

    stamp = created_at or (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    config_json = artifact_config_json()
    for test_type, payload in payloads.items():
        conn.execute(
            "INSERT INTO backtest_results (result_id, strategy_id, result_type, symbol, "
            "timeframe, metrics_json, config_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"{strategy_id}-{test_type}",
                strategy_id,
                test_type,
                symbol,
                timeframe,
                json.dumps(payload),
                config_json,
                stamp,
            ),
        )
    conn.commit()


def stub_paper_observations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply a traded long-only confirmation for isolated, workflow-less gate tests.

    Preserve every measured field, including zero. Tests with an actual workflow
    always go through the original selectors, including missing or corrupt steps.
    """
    from forven import policy
    from forven.gauntlet import paper_evidence, portfolio_fit

    read = policy._read_paper_confirmation
    compare = portfolio_fit.evaluate_portfolio_fit

    def confirmation(sid: str) -> tuple[dict | None, dict | None, str | None]:
        row, metrics, error = read(sid)
        if error != "missing_confirmation":
            return row, metrics, error
        metrics = policy._load_metrics_blob(policy._load_strategy_row_for_gate(sid))
        if not metrics:
            return row, metrics, error
        metrics.setdefault("avg_trade_pct", .002)
        for name in ("is", "oos", "in_sample", "out_of_sample"):
            leg = metrics.get(name)
            if isinstance(leg, dict):
                leg.setdefault("avg_trade_pct", .002)
                if name in ("oos", "out_of_sample") and not {"total_trades", "trades", "num_trades"} & leg.keys():
                    leg["total_trades"] = metrics.get("total_trades")
        result = {"result_id": f"unit-confirmation-{sid}", "workflow_id": f"unit-{sid}"}
        return result, metrics, None

    def portfolio(sid: str, metrics: dict, config: dict, *, expected_result_id: str) -> dict:
        if expected_result_id != f"unit-confirmation-{sid}":
            return compare(sid, metrics, config, expected_result_id=expected_result_id)
        return {
            "result_id": expected_result_id,
            "result_revision": paper_evidence.revision({"result_id": expected_result_id, "workflow_id": f"unit-{sid}"}),
            "peer_count": 0, "matched_peer_count": 0, "status": "not_applicable", "reason": "empty_peer_set",
            "side_expectancy": portfolio_fit.evaluate_side_expectancy({"trade_mode": "long_only"}),
        }

    monkeypatch.setattr(policy, "_read_paper_confirmation", confirmation)
    monkeypatch.setattr(portfolio_fit, "evaluate_portfolio_fit", portfolio)


def confirmation_config(contract: dict, symbol: str, **settings: object) -> dict:
    """Persist the same engine, data and execution identities as a primary backtest."""
    from forven.data_provenance import stamp_data_fingerprint

    return stamp_data_fingerprint(
        {"status": "succeeded", "engine_version": BACKTEST_ENGINE_VERSION, "execution_contract": contract, **settings},
        symbol, contract["timeframe"],
    )
