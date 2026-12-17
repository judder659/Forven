"""Research scores and selection diagnostics. The lifecycle owns all stage changes."""

import math
from enum import IntEnum

from forven.db import kv_get, kv_read_scope
from forven.gauntlet.queries import CANDIDATE_SQL
from forven.policy import _normalize_pipeline_config, score_strategy
from forven.transition_evidence import is_nonresult_validation_row, result_object


# Alias for backtest.py compatibility
compute_fitness_score = score_strategy


class SelectionSupport(IntEnum):
    """Evidence behind a Sharpe estimate within the selection window only."""

    EXPLORATORY = 0
    THIN = 1
    RELIABLE = 2
    CONSISTENT = 3


def selection_support(metrics: dict) -> SelectionSupport:
    """Describe support across both parts of a selection backtest.

    The cross-market comparison did not justify reordering trials by this
    diagnostic. Neither this split nor its score is independent validation.
    """
    from forven.strategies.backtest import _MIN_RELIABLE_SHARPE_TRADES

    def reliable_gain(section: object) -> SelectionSupport:
        if not isinstance(section, dict) or section.get("funding_complete") is False:
            return SelectionSupport.EXPLORATORY
        try:
            trades = float(section.get("total_trades"))
            sharpe = float(section.get("sharpe", section.get("sharpe_ratio")))
            net = float(section.get("total_return_pct", section.get("total_return")))
        except (TypeError, ValueError, OverflowError):
            return SelectionSupport.EXPLORATORY
        if not trades.is_integer() or trades < 2 or not all(math.isfinite(v) and v > 0 for v in (sharpe, net)):
            return SelectionSupport.EXPLORATORY
        if trades < _MIN_RELIABLE_SHARPE_TRADES or section.get("sharpe_is_reliable") is False:
            return SelectionSupport.THIN
        return SelectionSupport.RELIABLE

    support = reliable_gain(metrics.get("out_of_sample", metrics))
    if support == SelectionSupport.RELIABLE and reliable_gain(metrics.get("in_sample")) == support:
        return SelectionSupport.CONSISTENT
    return support


def _describe(strategy_id: str, name: str, raw: object, pipeline: dict) -> dict:
    """A malformed or unfinished run has no fitness or lifecycle verdict."""
    metrics = result_object(raw) or {}
    score = 0.0
    measured = False
    if metrics and not is_nonresult_validation_row(metrics, {}):
        try:
            trades = metrics.get("total_trades", 0)
            fields = ("sharpe", "total_return_pct", "max_drawdown_pct", "win_rate", "profit_factor")
            if (not isinstance(trades, bool) and float(trades).is_integer() and trades >= 2
                    and all(not isinstance(metrics.get(k), bool) and math.isfinite(metrics[k]) for k in fields)):
                score = score_strategy(metrics, pipeline=pipeline)
                measured = math.isfinite(score)
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return {
        "id": strategy_id, "name": name, "fitness": score if measured else 0.0,
        "verdict": "research" if measured else "missing_evidence",
        "metrics": metrics if measured else {},
    }


def evaluate_all(*, results: dict | None = None) -> list[dict]:
    """Describe one run or the current research inventory without publishing anything."""
    with kv_read_scope() as conn:
        config = kv_get("forven:pipeline_thresholds")
        pipeline = _normalize_pipeline_config(config if isinstance(config, dict) else None)
        if results is not None:
            records = [
                _describe(sid, str(result.get("name") or sid), result.get("metrics"), pipeline)
                for sid, result in results.items() if isinstance(result, dict) and not result.get("error")
            ]
        else:
            records = [
                _describe(row["id"], row["name"], row["metrics"], pipeline)
                for row in conn.execute(f"SELECT s.id,s.name,s.metrics FROM strategies s WHERE {CANDIDATE_SQL}")
            ]
    return sorted(records, key=lambda row: row["fitness"], reverse=True)


def get_promotion_candidates() -> dict:
    """Retain the legacy response shape without a second promotion or retirement policy.

    An absent deploy_gate formerly defaulted to a zero score threshold, giving
    even empty rows a deployment label. Only the Gauntlet, paper pool and
    probation workflows evaluate eligibility and own the corresponding moves.
    """
    return {"promote_to_paper": [], "promote_to_deploy": [], "retire": [], "all": evaluate_all()}


# ── P2-2: Dual-output scoring ───────────────────────────────────────────────

_REGIME_SENSITIVITY_THRESHOLD = 0.60  # 60% degradation = regime_sensitive


def compute_dual_score(
    gated_metrics: dict,
    ungated_metrics: dict | None = None,
) -> dict:
    """P2-2: Compute primary (gated) score + regime sensitivity delta.

    Primary score: from ``regime_gate=True`` (deploy-realistic).
    Secondary signal: edge degradation delta between ungated and gated runs.
    If degradation exceeds threshold, strategy is marked ``regime_sensitive``.

    Args:
        gated_metrics: Metrics from backtest with ``regime_gate=True``.
        ungated_metrics: Optional metrics from backtest with ``regime_gate=False``.

    Returns:
        Dict with ``primary_score``, ``ungated_score``, ``degradation_delta``,
        ``regime_sensitive``, and ``deployment_fitness``.
    """
    primary_score = score_strategy(gated_metrics)

    if not ungated_metrics:
        return {
            "primary_score": primary_score,
            "ungated_score": None,
            "degradation_delta": 0.0,
            "regime_sensitive": False,
            "deployment_fitness": primary_score,
        }

    ungated_score = score_strategy(ungated_metrics)

    # Compute degradation: how much fitness drops when regime gating is applied
    if ungated_score > 0:
        degradation_delta = 1.0 - (primary_score / ungated_score)
    else:
        degradation_delta = 0.0

    regime_sensitive = degradation_delta > _REGIME_SENSITIVITY_THRESHOLD

    return {
        "primary_score": primary_score,
        "ungated_score": ungated_score,
        "degradation_delta": round(degradation_delta, 4),
        "regime_sensitive": regime_sensitive,
        "deployment_fitness": primary_score,  # Always use gated score for deployment
    }
