"""Read-only attribution comparing closed live trades against confirmation backtests.

Measures live execution performance, exit-lag/slippage distributions, close-reason
and regime breakdowns, family/strategy decay against admitted confirmation backtests,
and pairwise entry overlap across active live/probation strategies.

Holdout isolation: this module NEVER reads ``research_holdout`` metadata, holdout
``backtest_results`` rows (``result_type = 'holdout'``), or backtest date columns
(``start_date`` / ``end_date``). It uses stored netted-cost receipts, ``trades``, ``strategies``, passed
``gauntlet_steps`` confirmation bindings, and visible ``result_type = 'backtest'``
metrics JSON via ``VISIBLE_BASELINE_SQL``.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from itertools import combinations
from typing import Any

from forven import probation_costs
from forven.db import get_db, kv_set
from forven.engine_provenance import BACKTEST_ENGINE_VERSION, is_stale_engine_artifact
from forven.execution_results import UNRESOLVED_COST_FLAGS
from forven.metrics_integrity import check_metrics_integrity
from forven.strategies.live_revalidation import _LIVE_STAGES, _OPERATOR_ACTORS
from forven.strategies.params import resolve_strategy_family
from forven.symbols import normalize_symbol
from forven.transition_evidence import (
    PAPER_FORWARD_SQL,
    VISIBLE_BASELINE_SQL,
    is_nonresult_validation_row,
    result_object,
)

SUMMARY_SCHEMA_VERSION = 3
SUMMARY_KV_KEY = "forven:live_attribution:summary"
DEFAULT_DAYS = 90
MIN_DAYS = 1
MAX_DAYS = 365
DEFAULT_OVERLAP_WINDOW_MINUTES = 60
DEFAULT_MIN_CO_ENTRIES = 2
ACTIVE_LIVE_STAGES = frozenset(_LIVE_STAGES | {"probation"})
_SUMMARY_MAX_OVERLAP_PAIRS = 25
_SUMMARY_MAX_STRATEGIES = 50


def _clamp_days(days: int) -> int:
    return max(MIN_DAYS, min(int(days), MAX_DAYS))


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _finite_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_json_dict(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_asset(value: object) -> str:
    text = str(value or "").strip().upper()
    if not text:
        return ""
    return text.split("/", 1)[0].split(":", 1)[0].strip()


def _normalize_direction(value: object) -> str:
    return str(value or "").strip().lower()


def _close_reason(signal_data: Mapping[str, Any]) -> str:
    reason = str(signal_data.get("close_reason") or "").strip().lower()
    return reason or "unknown"


def _trade_regime(raw_regime: object, signal_data: Mapping[str, Any]) -> str:
    regime = str(raw_regime or signal_data.get("regime") or "").strip().lower()
    return regime or "unknown"


def _fetchall_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    columns = [col[0] for col in (cursor.description or ())]
    if not columns:
        return []
    return [dict(zip(columns, row, strict=False)) for row in cursor.fetchall()]


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _percentile(sorted_values: Sequence[float], q: float) -> float | None:
    """Linear-interpolation percentile with ``q`` in ``[0.0, 1.0]``."""
    n = len(sorted_values)
    if n == 0:
        return None
    if n == 1:
        return sorted_values[0]
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    weight = pos - lo
    return sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight


def _round_opt(value: float | None, digits: int) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _extract_avg_trade_pct(metrics: Mapping[str, Any]) -> float | None:
    """Extract decimal ``avg_trade_pct`` from a backtest metrics payload."""
    oos = metrics.get("out_of_sample")
    if isinstance(oos, Mapping):
        oos_val = _finite_float(oos.get("avg_trade_pct"))
        if oos_val is not None:
            return oos_val
    return _finite_float(metrics.get("avg_trade_pct"))


def _decay_bps(live_mean: float | None, bt_mean: float | None) -> float | None:
    if live_mean is None or bt_mean is None:
        return None
    return _round_opt((live_mean - bt_mean) * 1e4, 2)


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _admission_history(conn: sqlite3.Connection, sid: str) -> list[tuple[datetime, dict | None]]:
    """Track the frozen execution proof in effect at entry, including reviewed replacements.

    None indicates a legacy admission without an execution snapshot. A broken or
    superseded proof must not fall back to another workflow.
    """
    history: list[tuple[datetime, dict | None]] = []
    if not _has_table(conn, "strategy_events"):
        return history
    admission_id = None
    original = None
    for event_id, before, after, at, actor, reason, raw in conn.execute(
        """SELECT id, from_state, to_state, created_at, actor, reason,
                  CASE WHEN json_valid(details_json) THEN json_object(
                    'admission', json_extract(details_json, '$.live_admission_event_id'),
                    'research', json_type(details_json, '$.research_gates_revalidated'),
                    'proof', json_extract(details_json, '$.execution_validation')) END
           FROM strategy_events WHERE strategy_id=? AND
             (from_state<>to_state OR CASE WHEN json_valid(details_json)
              THEN json_extract(details_json, '$.event')='live_execution_baseline' END)
           ORDER BY id""", (sid,),
    ):
        details = _parse_json_dict(raw)
        proof = details.get("proof")
        if before != after and after == "paper" and before not in _LIVE_STAGES:
            original = proof if isinstance(proof, dict) else None
        if after not in _LIVE_STAGES and before not in _LIVE_STAGES:
            continue
        stamp = _parse_ts(at)
        if stamp is None or (history and stamp < history[-1][0]):
            # A corrupt timeline cannot identify an approved report.
            return [(datetime.min.replace(tzinfo=timezone.utc), {})]
        if after not in _LIVE_STAGES:
            history.append((stamp, {}))
            admission_id = None
        elif before != after:
            admission_id = event_id
            history.append((stamp, {**original, "_admission_id": admission_id} if original else original))
        else:
            approved = (
                admission_id is not None and type(details.get("admission")) is int
                and details["admission"] == admission_id
                and actor in _OPERATOR_ACTORS and str(reason or "").strip()
                and details.get("research") == "false" and isinstance(proof, dict)
                and proof.get("scope") == "existing_live_execution"
            )
            history.append((stamp, {**proof, "_admission_id": admission_id} if approved else {}))
    return history


def _attach_confirmations(conn: sqlite3.Connection, complete: Sequence[dict[str, Any]]) -> None:
    """Use each entry's own visible confirmation, never a later run for the same strategy."""
    for trade in complete:
        trade["baseline_gap"] = ("missing_contract" if not trade["contract"] else
                                 "missing_size" if trade["comparison_return"] is None else "missing_result")
    if not _has_table(conn, "backtest_results"):
        return
    groups: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    for trade in complete:
        if trade["contract"] and trade["comparison_return"] is not None:
            groups[trade["contract"]].append(trade)

    histories = {sid: _admission_history(conn, sid) for sid in {key[0] for key in groups}}
    gauntlet = "1"
    if _has_table(conn, "gauntlet_workflows") and _has_table(conn, "gauntlet_steps"):
        # In the absence of an operator replacement, require a passed confirmation
        # whenever the strategy has a workflow. Never substitute its latest result.
        gauntlet = """
            (NOT EXISTS (SELECT 1 FROM gauntlet_workflows w WHERE w.strategy_id=br.strategy_id)
                 OR EXISTS (
                    SELECT 1 FROM gauntlet_workflows w JOIN gauntlet_steps s ON s.workflow_id=w.id
                    WHERE w.strategy_id=br.strategy_id AND s.result_id=br.result_id
                      AND s.step_key='confirmation_backtest' AND s.status='passed'
                      AND CASE WHEN COALESCE(s.output_json, '')='' THEN 1
                               WHEN json_valid(s.output_json) THEN
                                  COALESCE(NULLIF(json_extract(s.output_json,'$.result_id'),''),br.result_id)
                                      = br.result_id
                               ELSE 0 END
                 ))
        """
    for (sid, market, timeframe, rid), trades in groups.items():
        row = conn.execute(
            f"""SELECT br.metrics_json, br.config_json, br.symbol, br.created_at, {gauntlet} AS confirmed
                FROM backtest_results br
                WHERE br.strategy_id=? AND br.result_id=? AND LOWER(TRIM(br.timeframe))=?
                  AND {VISIBLE_BASELINE_SQL}""",
            (sid, rid, timeframe),
        ).fetchone()
        if not row:
            continue
        if normalize_symbol(row[2]).symbol != market:
            for trade in trades:
                trade["baseline_gap"] = "market_mismatch"
            continue
        metrics, config, created = result_object(row[0]), result_object(row[1]), _parse_ts(row[3])
        if (not metrics or config is None or not created or is_nonresult_validation_row(metrics, config)
                or is_stale_engine_artifact(config) or check_metrics_integrity(metrics)):
            for trade in trades:
                trade["baseline_gap"] = "stale_engine" if config and is_stale_engine_artifact(config) else "invalid_result"
            continue
        avg = _extract_avg_trade_pct(metrics)
        for trade in trades:
            opened = trade["opened_at"]
            if created > opened:
                trade["baseline_gap"] = "post_entry_result"
                continue
            trade["baseline_gap"] = "missing_admission_proof"
            history = histories[sid]
            proof = next((p for at, p in reversed(history) if at <= opened), {} if history else None)
            binding = trade.get("binding", {})
            if "admission_event_id" in binding:
                if (not proof or not binding.get("admission_event_id")
                        or proof.get("_admission_id") != binding["admission_event_id"]):
                    continue
                contract = config.get("execution_contract") or {}
                if (not isinstance(contract, dict) or any(binding.get(field) != contract.get(key)
                        for field,key in (("validation_asset","asset"),("validation_engine","engine_version"),
                                          ("validation_params_hash","params_hash")))):
                    trade["baseline_gap"] = "contract_mismatch"
                    continue
            if proof is not None:
                if (proof.get("verified") is not True or proof.get("result_id") != rid
                        or proof.get("scope") not in (None, "existing_live_execution")
                        or not isinstance(proof.get("contract"), dict)
                        or proof["contract"] != config.get("execution_contract")):
                    continue
            if not row[4] and (proof or {}).get("scope") != "existing_live_execution":
                trade["baseline_gap"] = "unconfirmed_result"
                continue
            if avg is None:
                trade["baseline_gap"] = "missing_expectation"
                continue
            trade.pop("baseline_gap", None)
            trade["baseline"] = avg


def _comparison_stats(complete: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Keep the sample and equity-return units identical on both sides of decay."""
    matched = [r for r in complete if r.get("baseline") is not None]
    expected = _mean([r["baseline"] for r in matched])
    realized = _mean([r["comparison_return"] for r in matched])
    return {
        "decay_count": len(matched),
        "bt_avg_trade_pct": _round_opt(expected, 6),
        "live_at_backtest_size_pct": _round_opt(realized, 6),
        "decay_bps": _decay_bps(realized, expected),
    }


def _distribution(values: Sequence[float]) -> tuple[float | None, float | None, float | None]:
    if not values:
        return None, None, None
    ordered = sorted(values)
    return _mean(ordered), _percentile(ordered, 0.5), _percentile(ordered, 0.75)


def _summarize_overall(
    complete: Sequence[dict[str, Any]],
    excluded: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    count = len(complete)
    pnls = [row["net_pnl_pct"] for row in complete]
    pnls_sorted = sorted(pnls)
    wins = sum(1 for p in pnls if p > 0)
    total_pnl_usd = math.fsum(row["pnl_usd"] for row in complete)

    entry_lag = [row["entry_lag_bps"] for row in complete if row["entry_lag_bps"] is not None]
    exit_lag = [row["exit_lag_bps"] for row in complete if row["exit_lag_bps"] is not None]
    entry_slip = [row["entry_slippage_bps"] for row in complete if row["entry_slippage_bps"] is not None]
    exit_slip = [row["exit_slippage_bps"] for row in complete if row["exit_slippage_bps"] is not None]
    fees = [row["fees_pct"] for row in complete if row["fees_pct"] is not None]

    mean_el, med_el, p75_el = _distribution(entry_lag)
    mean_xl, med_xl, p75_xl = _distribution(exit_lag)
    mean_es, med_es, p75_es = _distribution(entry_slip)
    mean_xs, med_xs, p75_xs = _distribution(exit_slip)

    return {
        "count": count,
        "incomplete_or_unreconciled": len(excluded),
        "exclusion_counts": dict(Counter(r["exclusion"] for r in excluded)),
        "cost_basis_counts": dict(Counter(r["cost_basis"] for r in complete)),
        "return_basis": "margin",
        "win_rate": _round_opt(wins / count, 4) if count else None,
        "mean_net_pnl_pct": _round_opt(_mean(pnls), 6),
        "median_net_pnl_pct": _round_opt(_percentile(pnls_sorted, 0.5), 6),
        "total_pnl_usd": round(total_pnl_usd, 2) if count else None,
        "mean_entry_lag_bps": _round_opt(mean_el, 2),
        "median_entry_lag_bps": _round_opt(med_el, 2),
        "p75_entry_lag_bps": _round_opt(p75_el, 2),
        "mean_exit_lag_bps": _round_opt(mean_xl, 2),
        "median_exit_lag_bps": _round_opt(med_xl, 2),
        "p75_exit_lag_bps": _round_opt(p75_xl, 2),
        "mean_entry_slippage_bps": _round_opt(mean_es, 2),
        "median_entry_slippage_bps": _round_opt(med_es, 2),
        "p75_entry_slippage_bps": _round_opt(p75_es, 2),
        "mean_exit_slippage_bps": _round_opt(mean_xs, 2),
        "median_exit_slippage_bps": _round_opt(med_xs, 2),
        "p75_exit_slippage_bps": _round_opt(p75_xs, 2),
        "mean_fees_pct": _round_opt(_mean(fees), 6),
    }


def _summarize_bucket(
    complete: Sequence[dict[str, Any]],
    incomplete_count: int,
) -> dict[str, Any]:
    count = len(complete)
    pnls = [row["net_pnl_pct"] for row in complete]
    pnls_sorted = sorted(pnls)
    wins = sum(1 for p in pnls if p > 0)
    total_pnl_usd = math.fsum(row["pnl_usd"] for row in complete)
    exit_lag = sorted(row["exit_lag_bps"] for row in complete if row["exit_lag_bps"] is not None)
    return {
        "count": count,
        "incomplete_count": incomplete_count,
        "win_rate": _round_opt(wins / count, 4) if count else None,
        "mean_net_pnl_pct": _round_opt(_mean(pnls), 6),
        "median_net_pnl_pct": _round_opt(_percentile(pnls_sorted, 0.5), 6),
        "total_pnl_usd": round(total_pnl_usd, 2) if count else None,
        "mean_exit_lag_bps": _round_opt(_mean(exit_lag), 2),
        "median_exit_lag_bps": _round_opt(_percentile(exit_lag, 0.5), 2),
        "max_exit_lag_bps": _round_opt(exit_lag[-1], 2) if exit_lag else None,
    }


def _group_stats(
    rows: Sequence[dict[str, Any]],
    key_field: str,
) -> dict[str, dict[str, Any]]:
    complete_by_key: dict[str, list[dict[str, Any]]] = {}
    incomplete_by_key: dict[str, int] = {}
    for row in rows:
        key = str(row[key_field])
        if row["complete"]:
            complete_by_key.setdefault(key, []).append(row)
        else:
            incomplete_by_key[key] = incomplete_by_key.get(key, 0) + 1

    keys = sorted(
        set(complete_by_key) | set(incomplete_by_key),
        key=lambda k: (-(len(complete_by_key.get(k, ())) + incomplete_by_key.get(k, 0)), k),
    )
    return {
        key: _summarize_bucket(complete_by_key.get(key, ()), incomplete_by_key.get(key, 0))
        for key in keys
    }


def _trade_contract(trade: dict, sd: dict) -> tuple[str, str, str, str] | None:
    """No cross-coin or cross-version matches for multi-market paper strategies."""
    rid = str(sd.get("validation_result_id") or "").strip()
    timeframe = str(trade.get("timeframe") or "").strip().lower()
    validated = str(sd.get("validation_timeframe") or "").strip().lower()
    market = normalize_symbol(trade.get("symbol") or trade.get("asset"))
    if (not market.ok or not timeframe or not rid or (validated and timeframe != validated)
            or market.symbol.split("/")[0] != _normalize_asset(trade.get("asset"))):
        return None
    return trade["strategy_id"], market.symbol, timeframe, rid


def _attribute_costs(trade: dict, sd: dict, *, live: bool, now: datetime) -> dict[str, Any]:
    """Use the ladder's cost checks. Never substitute the live ledger's gross dollar field."""
    opened, closed = _parse_ts(trade["opened_at"]), _parse_ts(trade["closed_at"])
    if not opened or not closed or not opened <= closed <= now:
        return {"exclusion": "invalid_trade_times"}
    if any(sd.get(key) for key in UNRESOLVED_COST_FLAGS):
        return {"exclusion": "unresolved_execution"}
    if not live:
        from forven.evidence_quality import stop_issue
        problem = stop_issue(trade, sd)
        if problem:
            return {"exclusion": problem}
    if sd.get("funding_complete", live) is not True:
        return {"exclusion": "incomplete_funding"}
    net = _finite_float(trade["net_pnl_pct"])
    fees = _finite_float(trade["fees_pct"])
    fraction = _finite_float(sd.get("kernel_backtest_size_fraction"))
    if live:
        if _normalize_direction(trade.get("direction")) not in {"long", "short"}:
            return {"exclusion": "invalid_direction"}
        if not probation_costs.costs_known(trade, sd, {"engine_version": BACKTEST_ENGINE_VERSION}):
            return {"exclusion": "unverified_costs"}
        entry, size, leverage = (_finite_float(trade[k]) for k in ("fill_entry_price", "size", "leverage"))
        if not entry or not size or not leverage or min(entry, size, leverage) <= 0:
            return {"exclusion": "invalid_margin"}
        margin = _finite_float(entry * size / leverage)
        if not margin or margin <= 0:
            return {"exclusion": "invalid_margin"}
        if receipt := trade.get("verified_costs"):
            dollars = float(receipt["net_usd"])
            net = dollars / margin
            fees = float(receipt["fees_usd"]) / margin
            basis = "verified_venue_costs"
        else:
            # Direct closes use observed fills and funding with the scanner's fee model.
            dollars = net * margin if net is not None else None
            basis = "reconciled_modeled_fees"
    else:
        # Kernel paper trades store net returns on equity and net dollars.
        weight = _finite_float(sd.get("kernel_size_fraction"))
        dollars = _finite_float(trade["pnl_usd"])
        if (sd.get("pnl_is_equity_fraction") is not True or sd.get("kernel_managed") is not True
                or not weight or not 0 < weight <= 1 or net is None):
            return {"exclusion": "unknown_paper_basis"}
        net /= weight
        fees = fees / weight if fees is not None else None
        basis = "paper_model"
    if _finite_float(net) is None or _finite_float(dollars) is None:
        return {"exclusion": "missing_net_return"}
    return {
        "net_pnl_pct": net,
        "pnl_usd": dollars,
        "fees_pct": _finite_float(fees),
        "cost_basis": basis,
        # The backtest measures equity impact. Restore only the kernel's original
        # allocation, before probation or live capital controls reduced the order.
        "comparison_return": net * fraction if fraction and 0 < fraction <= 1 else None,
    }


def _load_closed_trades(
    conn: sqlite3.Connection,
    *,
    execution_type: str,
    since_iso: str,
    now: datetime,
    strategy_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    if not _has_table(conn, "trades"):
        return []
    params: list[Any] = [execution_type, since_iso]
    extra_where = ""
    if execution_type == "paper":
        extra_where += f" AND ({PAPER_FORWARD_SQL.replace('signal_data', 't.signal_data')})"
    if strategy_ids is not None:
        if not strategy_ids:
            return []
        placeholders = ",".join("?" for _ in strategy_ids)
        extra_where += f" AND COALESCE(t.strategy_id, t.strategy) IN ({placeholders})"
        params.extend(strategy_ids)

    raw_rows = _fetchall_dicts(
        conn.execute(
            f"""SELECT t.id,
                       COALESCE(t.strategy_id, t.strategy) AS strategy_id,
                       t.asset, t.symbol, t.timeframe, t.opened_at, t.closed_at,
                       t.entry_price, t.exit_price, t.fill_entry_price, t.fill_exit_price, t.size, t.leverage, t.direction,
                       t.net_pnl_pct,
                       t.pnl_usd,
                       t.fees_pct,
                       t.entry_lag_bps,
                       t.exit_lag_bps,
                       t.entry_slippage_bps,
                       t.exit_slippage_bps,
                       t.regime,
                       t.signal_data,
                       s.type AS strategy_type,
                       s.runtime_type AS strategy_runtime_type,
                       LOWER(COALESCE(s.stage, s.status, '')) AS strategy_stage
                FROM trades t
                LEFT JOIN strategies s ON s.id = COALESCE(t.strategy_id, t.strategy)
                WHERE LOWER(COALESCE(t.execution_type, '')) = ?
                  AND UPPER(COALESCE(t.status, '')) = 'CLOSED'
                  AND datetime(COALESCE(NULLIF(TRIM(t.closed_at), ''), t.opened_at, t.created_at))
                      >= datetime(?)
                  {extra_where}""",
            params,
        )
    )

    live = execution_type == "live"
    if live and _has_table(conn, "kv"):
        by_strategy: dict[str, list[dict]] = defaultdict(list)
        for row in raw_rows:
            by_strategy[row["strategy_id"]].append(row)
        for sid, trades in by_strategy.items():
            if sid:
                probation_costs.attach(conn, sid, trades, receipts_only=True)

    normalized: list[dict[str, Any]] = []
    for raw in raw_rows:
        sid = str(raw.get("strategy_id") or "unknown").strip() or "unknown"
        sd = _parse_json_dict(raw.get("signal_data"))
        costs = _attribute_costs(raw, sd, live=live, now=now)
        raw_type = raw.get("strategy_type") or raw.get("strategy_runtime_type")
        family = resolve_strategy_family(str(raw_type)) if raw_type else "unknown"
        normalized.append(
            {
                "id": raw.get("id"),
                "strategy_id": sid,
                "family": family or "unknown",
                "stage": str(raw.get("strategy_stage") or ""),
                "complete": "exclusion" not in costs,
                "contract": _trade_contract(raw, sd),
                "binding": {k: sd[k] for k in ("admission_event_id", "validation_asset", "validation_engine",
                                               "validation_params_hash") if k in sd},
                "opened_at": _parse_ts(raw["opened_at"]),
                **costs,
                "entry_lag_bps": _finite_float(raw.get("entry_lag_bps")),
                "exit_lag_bps": _finite_float(raw.get("exit_lag_bps")),
                "entry_slippage_bps": _finite_float(raw.get("entry_slippage_bps")),
                "exit_slippage_bps": _finite_float(raw.get("exit_slippage_bps")),
                "close_reason": _close_reason(sd),
                "regime": _trade_regime(raw.get("regime"), sd),
            }
        )
    return normalized


def _match_timestamps(times_a: Sequence[float], times_b: Sequence[float], window_seconds: float) -> int:
    """Maximum 1-to-1 matching between two sorted timestamp lists within ``window_seconds``."""
    i = 0
    j = 0
    matches = 0
    len_a = len(times_a)
    len_b = len(times_b)
    while i < len_a and j < len_b:
        diff = times_a[i] - times_b[j]
        if abs(diff) <= window_seconds:
            matches += 1
            i += 1
            j += 1
        elif diff < 0:
            i += 1
        else:
            j += 1
    return matches


def compute_overlap_pairs(
    conn: sqlite3.Connection,
    *,
    days: int = DEFAULT_DAYS,
    now: datetime | None = None,
    window_minutes: int = DEFAULT_OVERLAP_WINDOW_MINUTES,
    min_co_entries: int = DEFAULT_MIN_CO_ENTRIES,
) -> list[dict[str, Any]]:
    """Find active live/probation strategy pairs with overlapping same-side entries."""
    if not _has_table(conn, "trades") or not _has_table(conn, "strategies"):
        return []
    days = _clamp_days(days)
    now_dt = _utc_now(now)
    since_iso = (now_dt - timedelta(days=days)).isoformat()
    window_seconds = max(0.0, float(window_minutes) * 60.0)
    threshold = max(1, int(min_co_entries))

    stage_placeholders = ",".join("?" for _ in ACTIVE_LIVE_STAGES)
    rows = _fetchall_dicts(
        conn.execute(
            f"""SELECT COALESCE(t.strategy_id, t.strategy) AS strategy_id,
                       t.asset,
                       t.direction,
                       t.opened_at, COALESCE(NULLIF(s.type, ''), s.runtime_type) AS strategy_type
                FROM trades t
                JOIN strategies s ON s.id = COALESCE(t.strategy_id, t.strategy)
                WHERE LOWER(COALESCE(t.execution_type, '')) = 'live'
                  AND UPPER(t.status) IN ('OPEN', 'CLOSED')
                  AND ({PAPER_FORWARD_SQL.replace('signal_data', 't.signal_data')})
                  AND LOWER(COALESCE(s.stage, s.status, '')) IN ({stage_placeholders})
                  AND NULLIF(TRIM(t.opened_at), '') IS NOT NULL
                  AND datetime(t.opened_at) >= datetime(?)""",
            (*sorted(ACTIVE_LIVE_STAGES), since_iso),
        )
    )

    entries: dict[str, dict[tuple[str, str], list[float]]] = {}
    families: dict[str, str] = {}
    totals: dict[str, int] = {}
    for row in rows:
        sid = str(row.get("strategy_id") or "").strip()
        asset = _normalize_asset(row.get("asset"))
        direction = _normalize_direction(row.get("direction"))
        opened = _parse_ts(row.get("opened_at"))
        if not sid or not asset or direction not in {"long", "short"} or opened is None or opened > now_dt:
            continue
        ts = opened.timestamp()
        if sid not in families:
            families[sid] = resolve_strategy_family(str(row.get("strategy_type") or "")) or "unknown"
        entries.setdefault(sid, {}).setdefault((asset, direction), []).append(ts)
        totals[sid] = totals.get(sid, 0) + 1

    for by_key in entries.values():
        for ts_list in by_key.values():
            ts_list.sort()

    pairs: list[dict[str, Any]] = []
    for strat_a, strat_b in combinations(sorted(entries), 2):
        keys_a = entries[strat_a]
        keys_b = entries[strat_b]
        shared_keys = keys_a.keys() & keys_b.keys()
        if not shared_keys:
            continue
        co_entries = sum(
            _match_timestamps(keys_a[key], keys_b[key], window_seconds)
            for key in shared_keys
        )
        if co_entries < threshold:
            continue
        union = totals[strat_a] + totals[strat_b] - co_entries
        jaccard = (co_entries / union) if union > 0 else 0.0
        pairs.append(
            {
                "strategy_a": strat_a,
                "strategy_b": strat_b,
                # Open-only strategies and those outside the 50-row summary
                # still need family labels for the overlap penalty.
                "family_a": families[strat_a],
                "family_b": families[strat_b],
                "co_entries": co_entries,
                "jaccard_overlap": round(jaccard, 4),
            }
        )

    pairs.sort(
        key=lambda item: (
            -int(item["co_entries"]),
            -float(item["jaccard_overlap"]),
            str(item["strategy_a"]),
            str(item["strategy_b"]),
        )
    )
    return pairs


def _build_by_strategy(
    rows: Sequence[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    complete_by_sid: dict[str, list[dict[str, Any]]] = {}
    incomplete_by_sid: dict[str, int] = {}
    meta_by_sid: dict[str, tuple[str, str]] = {}

    for row in rows:
        sid = row["strategy_id"]
        meta_by_sid.setdefault(sid, (row["family"], row["stage"]))
        if row["complete"]:
            complete_by_sid.setdefault(sid, []).append(row)
        else:
            incomplete_by_sid[sid] = incomplete_by_sid.get(sid, 0) + 1

    sids = sorted(
        set(complete_by_sid) | set(incomplete_by_sid),
        key=lambda s: (-(len(complete_by_sid.get(s, ())) + incomplete_by_sid.get(s, 0)), s),
    )

    out: dict[str, dict[str, Any]] = {}
    for sid in sids:
        complete = complete_by_sid.get(sid, ())
        incomplete = incomplete_by_sid.get(sid, 0)
        count = len(complete)
        pnls = [r["net_pnl_pct"] for r in complete]
        mean_pnl = _mean(pnls)
        med_pnl = _percentile(sorted(pnls), 0.5)
        wins = sum(1 for p in pnls if p > 0)
        pnl_usd = math.fsum(r["pnl_usd"] for r in complete)
        rt_lags = sorted(
            (r["entry_lag_bps"] or 0.0) + (r["exit_lag_bps"] or 0.0)
            for r in complete
            if r["entry_lag_bps"] is not None or r["exit_lag_bps"] is not None
        )
        family, stage = meta_by_sid.get(sid, ("unknown", ""))
        out[sid] = {
            "family": family,
            "stage": stage or None,
            "count": count,
            "incomplete_count": incomplete,
            "win_rate": _round_opt(wins / count, 4) if count else None,
            "mean_net_pnl_pct": _round_opt(mean_pnl, 6),
            "median_net_pnl_pct": _round_opt(med_pnl, 6),
            "pnl_usd": round(pnl_usd, 2) if count else None,
            "median_round_trip_lag_bps": _round_opt(_percentile(rt_lags, 0.5), 2),
            **_comparison_stats(complete),
        }
    return out


def _build_by_family(
    rows: Sequence[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    complete_by_fam: dict[str, list[dict[str, Any]]] = {}
    incomplete_by_fam: dict[str, int] = {}
    sids_by_fam: dict[str, set[str]] = {}

    for row in rows:
        fam = row["family"]
        sids_by_fam.setdefault(fam, set()).add(row["strategy_id"])
        if row["complete"]:
            complete_by_fam.setdefault(fam, []).append(row)
        else:
            incomplete_by_fam[fam] = incomplete_by_fam.get(fam, 0) + 1

    families = sorted(
        set(complete_by_fam) | set(incomplete_by_fam),
        key=lambda f: (-(len(complete_by_fam.get(f, ())) + incomplete_by_fam.get(f, 0)), f),
    )

    out: dict[str, dict[str, Any]] = {}
    for fam in families:
        complete = complete_by_fam.get(fam, ())
        incomplete = incomplete_by_fam.get(fam, 0)
        count = len(complete)
        pnls = [r["net_pnl_pct"] for r in complete]
        mean_pnl = _mean(pnls)
        med_pnl = _percentile(sorted(pnls), 0.5)
        wins = sum(1 for p in pnls if p > 0)
        pnl_usd = math.fsum(r["pnl_usd"] for r in complete)

        out[fam] = {
            "count": count,
            "incomplete_count": incomplete,
            "strategy_count": len(sids_by_fam.get(fam, ())),
            "win_rate": _round_opt(wins / count, 4) if count else None,
            "mean_net_pnl_pct": _round_opt(mean_pnl, 6),
            "median_net_pnl_pct": _round_opt(med_pnl, 6),
            "total_pnl_usd": round(pnl_usd, 2) if count else None,
            **_comparison_stats(complete),
        }
    return out


def build_attribution_report_from_conn(
    conn: sqlite3.Connection,
    *,
    days: int = DEFAULT_DAYS,
    now: datetime | None = None,
    min_co_entries: int = DEFAULT_MIN_CO_ENTRIES,
    overlap_window_minutes: int = DEFAULT_OVERLAP_WINDOW_MINUTES,
) -> dict[str, Any]:
    """Build the full read-only live attribution report using ``conn``."""
    days = _clamp_days(days)
    now_dt = _utc_now(now)
    since_iso = (now_dt - timedelta(days=days)).isoformat()

    live_rows = _load_closed_trades(conn, execution_type="live", since_iso=since_iso, now=now_dt)
    complete_live = [row for row in live_rows if row["complete"]]
    incomplete_live = [row for row in live_rows if not row["complete"]]
    _attach_confirmations(conn, complete_live)
    contracts = {row["contract"] for row in complete_live if row["contract"]}

    live_sids = sorted({row["strategy_id"] for row in live_rows})

    paper_rows = _load_closed_trades(
        conn,
        execution_type="paper",
        since_iso=since_iso,
        strategy_ids=live_sids,
        now=now_dt,
    )
    matched = [row for row in paper_rows if row["contract"] in contracts]
    complete_paper = [row for row in matched if row["complete"]]
    incomplete_paper = [row for row in matched if not row["complete"]]

    return {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "window_days": days,
        "generated_at": now_dt.isoformat(),
        "since": since_iso,
        "overall": _summarize_overall(complete_live, incomplete_live),
        "baseline_coverage": dict(Counter(
            row.get("exclusion") or row.get("baseline_gap") or "matched" for row in live_rows
        )),
        "paper_matched": {
            **_summarize_overall(complete_paper, incomplete_paper),
            "unmatched_count": len(paper_rows) - len(matched),
        },
        "by_close_reason": _group_stats(live_rows, "close_reason"),
        "by_regime": _group_stats(live_rows, "regime"),
        "by_family": _build_by_family(live_rows),
        "overlap_pairs": compute_overlap_pairs(
            conn,
            days=days,
            now=now_dt,
            window_minutes=overlap_window_minutes,
            min_co_entries=min_co_entries,
        ),
        "by_strategy": _build_by_strategy(live_rows),
    }


def build_attribution_report(
    *,
    days: int = DEFAULT_DAYS,
    now: datetime | None = None,
    min_co_entries: int = DEFAULT_MIN_CO_ENTRIES,
    overlap_window_minutes: int = DEFAULT_OVERLAP_WINDOW_MINUTES,
) -> dict[str, Any]:
    """Open the configured SQLite database and return the live attribution report."""
    with get_db() as conn:
        # The ledger, peer exposure and stored receipts must share a snapshot.
        conn.execute("BEGIN")
        return build_attribution_report_from_conn(
            conn,
            days=days,
            now=now,
            min_co_entries=min_co_entries,
            overlap_window_minutes=overlap_window_minutes,
        )


def compact_summary(report: dict[str, Any]) -> dict[str, Any]:
    """Use one bounded representation for scheduled and offline feedback."""
    by_strategy_items = list(report["by_strategy"].items())[:_SUMMARY_MAX_STRATEGIES]
    return {
        "schema_version": report["schema_version"],
        "window_days": report["window_days"],
        "generated_at": report["generated_at"],
        "since": report["since"],
        "overall": report["overall"],
        "baseline_coverage": report["baseline_coverage"],
        "paper_matched": report["paper_matched"],
        "by_close_reason": report["by_close_reason"],
        "by_regime": report["by_regime"],
        "by_family": report["by_family"],
        "overlap_pairs": report["overlap_pairs"][:_SUMMARY_MAX_OVERLAP_PAIRS],
        "by_strategy": dict(by_strategy_items),
    }


def refresh_daily_summary(
    *,
    days: int = DEFAULT_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute and persist a compact attribution summary under ``SUMMARY_KV_KEY``."""
    report = build_attribution_report(days=days, now=now)
    summary = compact_summary(report)
    kv_set(SUMMARY_KV_KEY, summary)
    try:
        from forven import paper_panel
        from forven.portfolio.read_model import read

        at = _parse_ts(report["generated_at"])
        with read() as conn:
            bars = paper_panel.load(conn, at)
        kv_set(paper_panel.KEY, paper_panel.evaluate(bars, at))
    except Exception:
        import logging
        logging.getLogger(__name__).warning("Paper study refresh unavailable", exc_info=True)
    return summary
