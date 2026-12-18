"""Read-only attribution comparing closed live trades against confirmation backtests.

Measures live execution performance, exit-lag/slippage distributions, close-reason
and regime breakdowns, family/strategy decay against admitted confirmation backtests,
and pairwise entry overlap across active live/probation strategies.

Holdout isolation: this module NEVER reads ``research_holdout`` metadata, holdout
``backtest_results`` rows (``result_type = 'holdout'``), or backtest date columns
(``start_date`` / ``end_date``). It reads only ``trades``, ``strategies``, passed
``gauntlet_steps`` confirmation bindings, and visible ``result_type = 'backtest'``
metrics JSON via ``VISIBLE_BASELINE_SQL``.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from itertools import combinations
from typing import Any

from forven.db import get_db, kv_set
from forven.strategies.params import resolve_strategy_family
from forven.transition_evidence import (
    PAPER_FORWARD_SQL,
    VISIBLE_BASELINE_SQL,
    is_nonresult_validation_row,
    result_object,
)

SUMMARY_KV_KEY = "forven:live_attribution:summary"
DEFAULT_DAYS = 90
MIN_DAYS = 1
MAX_DAYS = 365
DEFAULT_OVERLAP_WINDOW_MINUTES = 60
DEFAULT_MIN_CO_ENTRIES = 2
ACTIVE_LIVE_STAGES = frozenset({"live_graduated", "probation"})
_EXCLUDED_ENTRY_STATUSES = frozenset({"FAILED", "REJECTED", "CANCELLED", "CANCELED"})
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
    except (TypeError, ValueError):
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


def load_confirmation_avg_trade_pct(
    conn: sqlite3.Connection,
    strategy_ids: Iterable[str],
) -> dict[str, float]:
    """Return ``strategy_id -> avg_trade_pct`` from admitted confirmation backtests.

    Never selects ``start_date``, ``end_date``, or ``result_type = 'holdout'`` rows.
    If a strategy has a gauntlet workflow, only its latest workflow's passed
    ``confirmation_backtest`` row is used (never falling back to an older screen).
    For strategies without a gauntlet workflow (e.g. legacy rows), the latest
    visible ``result_type = 'backtest'`` row is used.
    """
    unique_ids = sorted({str(sid).strip() for sid in strategy_ids if str(sid or "").strip()})
    if not unique_ids or not _has_table(conn, "backtest_results"):
        return {}

    has_gauntlet = _has_table(conn, "gauntlet_workflows") and _has_table(conn, "gauntlet_steps")
    out: dict[str, float] = {}

    for sid in unique_ids:
        metrics_raw: object = None
        config_raw: object = None
        has_workflow = False

        if has_gauntlet:
            wf_rows = _fetchall_dicts(
                conn.execute(
                    f"""SELECT w.id AS workflow_id,
                               s.result_id AS step_result_id,
                               CASE WHEN json_valid(s.output_json)
                                    THEN json_extract(s.output_json, '$.result_id')
                               END AS output_result_id,
                               br.result_id,
                               br.metrics_json,
                               br.config_json
                        FROM gauntlet_workflows w
                        LEFT JOIN gauntlet_steps s
                          ON s.workflow_id = w.id
                         AND s.step_key = 'confirmation_backtest'
                         AND s.status = 'passed'
                        LEFT JOIN backtest_results br
                          ON br.result_id = s.result_id
                         AND br.strategy_id = w.strategy_id
                         AND {VISIBLE_BASELINE_SQL}
                        WHERE w.strategy_id = ?
                        ORDER BY w.definition_version DESC, w.created_at DESC
                        LIMIT 1""",
                    (sid,),
                )
            )
            if wf_rows:
                has_workflow = True
                wf = wf_rows[0]
                rid = wf.get("result_id")
                out_rid = wf.get("output_result_id")
                if rid and (not out_rid or out_rid == rid):
                    metrics_raw = wf.get("metrics_json")
                    config_raw = wf.get("config_json")

        if not has_workflow:
            bt_rows = _fetchall_dicts(
                conn.execute(
                    f"""SELECT br.result_id, br.metrics_json, br.config_json
                        FROM backtest_results br
                        WHERE br.strategy_id = ?
                          AND {VISIBLE_BASELINE_SQL}
                        ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC
                        LIMIT 10""",
                    (sid,),
                )
            )
            for bt in bt_rows:
                metrics = result_object(bt.get("metrics_json"))
                config = result_object(bt.get("config_json"))
                if not metrics or config is None or is_nonresult_validation_row(metrics, config):
                    continue
                val = _extract_avg_trade_pct(metrics)
                if val is not None:
                    out[sid] = val
                    break
            continue

        metrics = result_object(metrics_raw)
        config = result_object(config_raw)
        if not metrics or config is None or is_nonresult_validation_row(metrics, config):
            continue
        val = _extract_avg_trade_pct(metrics)
        if val is not None:
            out[sid] = val

    return out


def _distribution(values: Sequence[float]) -> tuple[float | None, float | None, float | None]:
    if not values:
        return None, None, None
    ordered = sorted(values)
    return _mean(ordered), _percentile(ordered, 0.5), _percentile(ordered, 0.75)


def _summarize_overall(
    complete: Sequence[dict[str, Any]],
    incomplete_count: int,
) -> dict[str, Any]:
    count = len(complete)
    pnls = [row["net_pnl_pct"] for row in complete]
    pnls_sorted = sorted(pnls)
    wins = sum(1 for p in pnls if p > 0)
    total_pnl_usd = sum(row["pnl_usd"] for row in complete if row["pnl_usd"] is not None)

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
        "incomplete_or_unreconciled": incomplete_count,
        "win_rate": _round_opt(wins / count, 4) if count else None,
        "mean_net_pnl_pct": _round_opt(_mean(pnls), 6),
        "median_net_pnl_pct": _round_opt(_percentile(pnls_sorted, 0.5), 6),
        "total_pnl_usd": round(total_pnl_usd, 2),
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
    total_pnl_usd = sum(row["pnl_usd"] for row in complete if row["pnl_usd"] is not None)
    exit_lag = sorted(row["exit_lag_bps"] for row in complete if row["exit_lag_bps"] is not None)
    return {
        "count": count,
        "incomplete_count": incomplete_count,
        "win_rate": _round_opt(wins / count, 4) if count else None,
        "mean_net_pnl_pct": _round_opt(_mean(pnls), 6),
        "median_net_pnl_pct": _round_opt(_percentile(pnls_sorted, 0.5), 6),
        "total_pnl_usd": round(total_pnl_usd, 2),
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


def _load_closed_trades(
    conn: sqlite3.Connection,
    *,
    execution_type: str,
    since_iso: str,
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

    normalized: list[dict[str, Any]] = []
    for raw in raw_rows:
        sid = str(raw.get("strategy_id") or "unknown").strip() or "unknown"
        sd = _parse_json_dict(raw.get("signal_data"))
        net_pnl = _finite_float(raw.get("net_pnl_pct"))
        raw_type = raw.get("strategy_type") or raw.get("strategy_runtime_type")
        family = resolve_strategy_family(str(raw_type)) if raw_type else "unknown"
        normalized.append(
            {
                "id": raw.get("id"),
                "strategy_id": sid,
                "family": family or "unknown",
                "stage": str(raw.get("strategy_stage") or ""),
                "complete": net_pnl is not None,
                "net_pnl_pct": net_pnl,
                "pnl_usd": _finite_float(raw.get("pnl_usd")),
                "fees_pct": _finite_float(raw.get("fees_pct")),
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
                       t.opened_at,
                       UPPER(COALESCE(t.status, '')) AS status
                FROM trades t
                JOIN strategies s ON s.id = COALESCE(t.strategy_id, t.strategy)
                WHERE LOWER(COALESCE(t.execution_type, '')) = 'live'
                  AND LOWER(COALESCE(s.stage, s.status, '')) IN ({stage_placeholders})
                  AND NULLIF(TRIM(t.opened_at), '') IS NOT NULL
                  AND datetime(t.opened_at) >= datetime(?)""",
            (*sorted(ACTIVE_LIVE_STAGES), since_iso),
        )
    )

    entries: dict[str, dict[tuple[str, str], list[float]]] = {}
    totals: dict[str, int] = {}
    for row in rows:
        if row["status"] in _EXCLUDED_ENTRY_STATUSES:
            continue
        sid = str(row.get("strategy_id") or "").strip()
        asset = _normalize_asset(row.get("asset"))
        direction = _normalize_direction(row.get("direction"))
        opened = _parse_ts(row.get("opened_at"))
        if not sid or not asset or direction not in {"long", "short"} or opened is None:
            continue
        ts = opened.timestamp()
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
    bt_avg_by_sid: Mapping[str, float],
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
        pnl_usd = sum(r["pnl_usd"] for r in complete if r["pnl_usd"] is not None)
        rt_lags = sorted(
            (r["entry_lag_bps"] or 0.0) + (r["exit_lag_bps"] or 0.0)
            for r in complete
            if r["entry_lag_bps"] is not None or r["exit_lag_bps"] is not None
        )
        bt_avg = bt_avg_by_sid.get(sid)
        family, stage = meta_by_sid.get(sid, ("unknown", ""))
        out[sid] = {
            "family": family,
            "stage": stage or None,
            "count": count,
            "incomplete_count": incomplete,
            "win_rate": _round_opt(wins / count, 4) if count else None,
            "mean_net_pnl_pct": _round_opt(mean_pnl, 6),
            "median_net_pnl_pct": _round_opt(med_pnl, 6),
            "pnl_usd": round(pnl_usd, 2),
            "median_round_trip_lag_bps": _round_opt(_percentile(rt_lags, 0.5), 2),
            "bt_avg_trade_pct": _round_opt(bt_avg, 6),
            "decay_bps": _decay_bps(mean_pnl, bt_avg),
        }
    return out


def _build_by_family(
    rows: Sequence[dict[str, Any]],
    bt_avg_by_sid: Mapping[str, float],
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
        pnl_usd = sum(r["pnl_usd"] for r in complete if r["pnl_usd"] is not None)

        # Weight confirmation backtest avg_trade_pct by each strategy's complete
        # live trade count so the comparison aligns with the family's live_mean.
        bt_values = [bt_avg_by_sid[r["strategy_id"]] for r in complete if r["strategy_id"] in bt_avg_by_sid]
        bt_mean = _mean(bt_values)
        if bt_mean is None:
            # Fall back to simple mean over strategies in the family with a confirmation
            # when only incomplete trades exist in the window.
            fam_bt = [bt_avg_by_sid[sid] for sid in sorted(sids_by_fam.get(fam, ())) if sid in bt_avg_by_sid]
            bt_mean = _mean(fam_bt)

        out[fam] = {
            "count": count,
            "incomplete_count": incomplete,
            "strategy_count": len(sids_by_fam.get(fam, ())),
            "win_rate": _round_opt(wins / count, 4) if count else None,
            "mean_net_pnl_pct": _round_opt(mean_pnl, 6),
            "median_net_pnl_pct": _round_opt(med_pnl, 6),
            "total_pnl_usd": round(pnl_usd, 2),
            "bt_avg_trade_pct": _round_opt(bt_mean, 6),
            "decay_bps": _decay_bps(mean_pnl, bt_mean),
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

    live_rows = _load_closed_trades(conn, execution_type="live", since_iso=since_iso)
    complete_live = [row for row in live_rows if row["complete"]]
    incomplete_live = len(live_rows) - len(complete_live)

    live_sids = sorted({row["strategy_id"] for row in live_rows})
    bt_avg_by_sid = load_confirmation_avg_trade_pct(conn, live_sids)

    paper_rows = _load_closed_trades(
        conn,
        execution_type="paper",
        since_iso=since_iso,
        strategy_ids=live_sids,
    )
    complete_paper = [row for row in paper_rows if row["complete"]]
    incomplete_paper = len(paper_rows) - len(complete_paper)

    return {
        "window_days": days,
        "generated_at": now_dt.isoformat(),
        "since": since_iso,
        "overall": _summarize_overall(complete_live, incomplete_live),
        "paper_matched": _summarize_overall(complete_paper, incomplete_paper),
        "by_close_reason": _group_stats(live_rows, "close_reason"),
        "by_regime": _group_stats(live_rows, "regime"),
        "by_family": _build_by_family(live_rows, bt_avg_by_sid),
        "overlap_pairs": compute_overlap_pairs(
            conn,
            days=days,
            now=now_dt,
            window_minutes=overlap_window_minutes,
            min_co_entries=min_co_entries,
        ),
        "by_strategy": _build_by_strategy(live_rows, bt_avg_by_sid),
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
        return build_attribution_report_from_conn(
            conn,
            days=days,
            now=now,
            min_co_entries=min_co_entries,
            overlap_window_minutes=overlap_window_minutes,
        )


def refresh_daily_summary(
    *,
    days: int = DEFAULT_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute and persist a compact attribution summary under ``SUMMARY_KV_KEY``."""
    report = build_attribution_report(days=days, now=now)
    by_strategy_items = list(report["by_strategy"].items())[:_SUMMARY_MAX_STRATEGIES]
    summary: dict[str, Any] = {
        "window_days": report["window_days"],
        "generated_at": report["generated_at"],
        "since": report["since"],
        "overall": report["overall"],
        "paper_matched": report["paper_matched"],
        "by_close_reason": report["by_close_reason"],
        "by_regime": report["by_regime"],
        "by_family": report["by_family"],
        "overlap_pairs": report["overlap_pairs"][:_SUMMARY_MAX_OVERLAP_PAIRS],
        "by_strategy": dict(by_strategy_items),
    }
    kv_set(SUMMARY_KV_KEY, summary)
    return summary
