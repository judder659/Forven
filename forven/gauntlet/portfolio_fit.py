"""Portfolio-aware strategy evaluation, research coverage, and open-book correlation sizing.

Provides three focused, deterministic capabilities without touching exchange code:
  1. Live/paper portfolio coverage brief (asset counts, directional long/short mix,
     effective independent bets N_eff) to steer autonomous strategy research toward
     under-represented markets and directional deficits.
  2. Gauntlet -> paper portfolio-fit checks:
     - Peer redundancy (daily return correlation, trade-window overlap, drawdown-day
       correlation, and replacement flagging when a challenger beats a correlated
       incumbent by >= 25% Sharpe).
     - Closed-form Markowitz marginal portfolio contribution (S_c > rho_{c,P} * S_P)
       plus drawdown-day correlation against the active live portfolio.
     - Per-side expectancy check on bidirectional strategies (flags statistically
       persistent losing legs across IS/OOS or >= 20 trades with PF < 0.85).
  3. Live open-book correlation multiplier for shared_pool sizing: scales a candidate's
     sizing basis within [0.75x, 1.25x] (15%-25% around a 20% base) based purely on
     causal empirical correlation to CURRENTLY OPEN live positions.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from pathlib import Path
import sqlite3
from collections import Counter
from contextlib import nullcontext
from typing import Any, Mapping, Sequence, TypedDict

import numpy as np

from forven.candle_intervals import INTERVAL_TO_MS
from forven.gauntlet.peer_replay import PeerReplay
from forven.gauntlet.portfolio_series import (
    DAY, METHOD, FileRevision, Window, daily_returns, finite as _safe_float, timestamp, trade_intervals,
)

log = logging.getLogger("forven.gauntlet.portfolio_fit")

# Defaults (configurable via paper_door / settings)
DEFAULT_MAX_PEER_CORRELATION = 0.60
DEFAULT_MIN_REPLACEMENT_SHARPE_LIFT = 1.25
DEFAULT_MIN_OVERLAP_DAYS = 60
PAPER_PEER_STATUSES = ("live_graduated", "probation", "paper", "paper_trading", "deployed", "live")
DEFAULT_MIN_SIDE_TRADES_SPLIT = 15
DEFAULT_MIN_SIDE_TRADES_TOTAL = 20
DEFAULT_MAX_LOSING_SIDE_PF = 0.85

# Dynamic open-book sizing bounds: [0.75x, 1.25x] -> [15%, 25%] around 20% base
OPEN_CORR_FLOOR = 0.75
OPEN_CORR_CEIL = 1.25
OPEN_CORR_DECAY = 0.50

def _base_asset(symbol: object) -> str:
    raw = str(symbol or "").strip().upper()
    if "/" in raw:
        return raw.split("/", 1)[0]
    if "-" in raw:
        return raw.split("-", 1)[0]
    return raw


class PortfolioEvidence(TypedDict):
    result_id: str
    revision: str
    source_identity: str
    symbol: str
    timeframe: str
    params_hash: str
    data_fingerprint: str
    engine_version: int
    window: Window
    equity_path: str
    trades_path: str
    in_sample_path: str
    files: dict[str, str]
    metrics: dict[str, Any]
    trade_mode: str


def _resolve_evidence(
    conn: sqlite3.Connection, row: dict[str, Any], profile: str,
) -> PortfolioEvidence:
    """Only a bound admission or the current workflow's passed confirmation can qualify."""
    from forven.config import repo_results_dir
    from forven.strategies.execution_contract import accepted_for_stage, contract_error
    from forven.transition_evidence import VISIBLE_BASELINE_SQL, workflow_confirmation

    sid = row["id"]
    stage = row.get("stage") or row.get("status")
    binding = None
    if stage == "gauntlet":
        result = workflow_confirmation(conn, sid)
    elif stage in ("paper", "paper_trading", "probation", "live_graduated", "deployed", "live"):
        binding = accepted_for_stage(conn, row)
        if (binding.get("verified") is not True or not binding.get("result_id")
                or not isinstance(binding.get("contract"), dict) or contract_error(row, binding["contract"])):
            raise ValueError("missing_execution_binding")
        if binding.get("scope") == "paper_only" and stage not in ("paper", "paper_trading"):
            raise ValueError("paper_only_binding")
        # Keep the workflow projection (and its revision) stable when the
        # approved result becomes the execution binding. A later workflow
        # must never replace a different accepted execution result.
        result = workflow_confirmation(conn, sid)
        if result is None or result["result_id"] != binding["result_id"]:
            result = conn.execute(
                f"""SELECT br.* FROM backtest_results br
                    WHERE br.strategy_id=? AND br.result_id=? AND {VISIBLE_BASELINE_SQL}""",
                (sid, binding["result_id"]),
            ).fetchone()
    else:
        raise ValueError("ineligible_stage")
    if result is None:
        raise ValueError("missing_bound_result")
    return _portfolio_item(row, profile, result, binding, repo_results_dir())


def _portfolio_item(
    row: dict, profile: str, result: sqlite3.Row | dict, binding: dict | None, root: Path,
) -> PortfolioEvidence:
    from forven.engine_provenance import artifact_data_fingerprint
    from forven.result_artifacts import result_artifact_candidate_ids
    from forven.scored_artifacts import verified_files
    from forven.strategies.live_revalidation import _check_scored_window, validated_contract
    from forven.transition_evidence import confirmation_metrics, result_object

    sid = row["id"]
    metrics = confirmation_metrics(result)
    config = result_object(result["config_json"])
    if not metrics or not config or result_object(row.get("params")) is None:
        raise ValueError("invalid_bound_result")
    fingerprint = artifact_data_fingerprint(config)
    if not fingerprint:
        raise ValueError("missing_data_fingerprint")
    try:
        contract = validated_contract(row, result, admission=None, require_fresh=False)
    except ValueError as exc:
        raise ValueError("invalid_execution_contract") from exc
    if binding and contract != binding.get("contract"):
        raise ValueError("admission_mismatch")
    for key in ("leverage", "fee_bps", "slippage_bps", "initial_capital", "trade_mode", "include_funding",
                "regime_gate", "warmup"):
        if any(key in part and part[key] != contract[key] for part in (config, metrics)):
            raise ValueError("settings_mismatch")
    try:
        _check_scored_window(result, config, metrics, require_dates=True)
    except ValueError as exc:
        raise ValueError("invalid_scored_window") from exc
    scored = metrics.get("out_of_sample", metrics)
    start = timestamp(scored.get("start_date", result["start_date"]))
    end = timestamp(scored.get("end_date", result["end_date"]))
    step = INTERVAL_TO_MS.get(result["timeframe"], 0) // 1000
    if not step or DAY % step or start is None or end is None:
        raise ValueError("unsupported_window")

    # This is the writer's primary stem. Job aliases and *_full chart files
    # cannot prove that their data belong to this exact scored result.
    rid = result["result_id"]
    stem = result_artifact_candidate_ids(rid, config, "backtest")[0]
    if stem != rid:
        raise ValueError("ambiguous_artifact_name")
    files = verified_files(sid, result, config, metrics, binding)
    revision = hashlib.sha256(json.dumps(dict(result), sort_keys=True).encode()).hexdigest()
    return PortfolioEvidence(
        result_id=rid, revision=revision, source_identity=contract["execution_identity"],
        symbol=result["symbol"], timeframe=result["timeframe"], params_hash=contract["params_hash"],
        data_fingerprint=fingerprint, engine_version=contract["engine_version"],
        window=Window(profile, revision, start, end, step, float(contract["initial_capital"]), metrics["total_trades"]),
        equity_path=str(root / f"{stem}_equity.json"), trades_path=str(root / f"{stem}_trades.json"),
        in_sample_path=str(root / f"{stem}_trades_is.json"), files=files,
        metrics=metrics, trade_mode=contract["trade_mode"],
    )


def _find_strategy_artifacts(
    conn: sqlite3.Connection, strategy_ids: Sequence[str], *, rejected: dict[str, str] | None = None,
    paper_candidate: str | None = None,
) -> dict[str, PortfolioEvidence]:
    ids = sorted(set(strategy_ids))
    if not ids:
        return {}
    profile = conn.execute("PRAGMA database_list").fetchone()[2]
    rows = conn.execute(f"SELECT * FROM strategies WHERE id IN ({','.join('?' for _ in ids)})", ids)
    evidence: dict[str, PortfolioEvidence] = {}
    for row in rows:
        sid = row["id"]
        try:
            if paper_candidate and paper_candidate != sid:
                replayed = peer_replays.comparison(conn, dict(row))
                if replayed is not None:
                    evidence[sid] = replayed
                    continue
            evidence[sid] = _resolve_evidence(conn, dict(row), profile)
        except (ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
            if rejected is not None:
                rejected[sid] = str(exc) if isinstance(exc, ValueError) else "invalid_evidence"
    if rejected is not None:
        for sid in set(ids) - evidence.keys():
            rejected.setdefault(sid, "missing_strategy")
    return evidence


def _load_daily_returns_from_equity(path: str | None) -> dict[int, float]:
    """Read an unbound daily file for diagnostics only. Admission always supplies a Window."""
    try:
        return daily_returns(path) if path else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _sharpe(metrics: Mapping[str, Any]) -> float | None:
    return _safe_float(metrics.get("sharpe", metrics.get("sharpe_ratio")))


def _scored_sources(item: PortfolioEvidence) -> tuple[FileRevision, ...]:
    files = item["files"]
    if not files:
        raise ValueError("missing_scored_artifacts")
    sources = [
        FileRevision.inspect(item["equity_path"], files["equity"]),
        FileRevision.inspect(item["trades_path"], files["trades"]),
    ]
    if "trades_is" in files:
        sources.append(FileRevision.inspect(item["in_sample_path"], files["trades_is"]))
    return tuple(sources)


def _check_original(row: dict, original: sqlite3.Row, old: dict, cfg: dict) -> None:
    from forven.strategies.live_revalidation import _check_report_identity, _check_scored_window

    _check_report_identity(row, original, old, admission=None, require_fresh=False)
    _check_scored_window(original, cfg, json.loads(original["metrics_json"]), require_dates=True)


peer_replays = PeerReplay(_check_original, _portfolio_item, _scored_sources)


def peer_snapshot(conn: sqlite3.Connection) -> tuple[set[str], dict[str, str]]:
    """One verification per cohort per sweep. A change only authorizes another normal gate check."""
    ids = _peer_ids(conn, "")
    evidence = _find_strategy_artifacts(conn, ids, paper_candidate="*")
    revisions = {}
    for sid, item in evidence.items():
        try:
            revisions[sid] = _projection_revision(item, _scored_sources(item))
        except (OSError, ValueError):
            continue
    return set(ids), revisions


def verified_quality_scores(conn: sqlite3.Connection, ids: Sequence[str]) -> dict[str, float]:
    scores = {}
    for sid, item in _find_strategy_artifacts(conn, ids).items():
        try:
            _scored_sources(item)
        except (OSError, ValueError):
            continue
        if (score := _sharpe(item["metrics"])) is not None:
            scores[sid] = score
    return scores


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) < 10 or len(xs) != len(ys):
        return None
    a = np.asarray(xs, dtype=np.float64)
    b = np.asarray(ys, dtype=np.float64)
    sa = float(np.std(a))
    sb = float(np.std(b))
    if sa < 1e-12 or sb < 1e-12:
        return None
    r = float(np.corrcoef(a, b)[0, 1])
    return r if math.isfinite(r) else None


def _trade_overlap_ratio(
    a: Sequence[tuple[float, float, int]],
    b: Sequence[tuple[float, float, int]],
) -> float | None:
    """Fraction of candidate A's active trade time spent same-direction overlapping B."""
    if not a or not b:
        return None
    b_sorted = sorted(b, key=lambda x: x[0])
    total_dur = 0.0
    overlap_dur = 0.0
    for et_a, xt_a, sign_a in a:
        dur = xt_a - et_a
        if dur <= 0:
            continue
        total_dur += dur
        ov = 0.0
        for et_b, xt_b, sign_b in b_sorted:
            if et_b >= xt_a:
                break
            if xt_b <= et_a or sign_b != sign_a:
                continue
            ov += min(xt_a, xt_b) - max(et_a, et_b)
        overlap_dur += min(dur, ov)
    if total_dur <= 0:
        return None
    return max(0.0, min(1.0, overlap_dur / total_dur))


def _daily_series_sharpe(series: Mapping[int, float]) -> float | None:
    if len(series) < 30:
        return None
    arr = np.asarray(list(series.values()), dtype=np.float64)
    sd = float(np.std(arr, ddof=1))
    if sd < 1e-12:
        return None
    val = float(np.mean(arr) / sd * math.sqrt(365.0))
    return val if math.isfinite(val) else None


def _coverage(windows: Sequence[Window], usable: int) -> dict[str, Any]:
    # UTC day IDs for intervals bounded by two observed UTC closes.
    first = max(math.ceil((w.start + w.step) / DAY) for w in windows)
    last = min(math.floor((w.end + w.step) / DAY) for w in windows) - 1
    expected = max(0, last - first + 1)
    return {
        "method": METHOD, "first_day": first, "last_day": last,
        "expected": expected, "usable": usable, "excluded": expected - usable,
        "coverage": usable / expected if expected else None,
    }


def _portfolio_daily(ids: Sequence[str], returns: Mapping[str, dict[int, float]]) -> dict[int, float]:
    """Frozen equal weights. An absent member invalidates a day instead of redistributing weight."""
    if not ids or not all(sid in returns for sid in ids):
        return {}
    dates = set.intersection(*(set(returns[sid]) for sid in ids))
    return {d: math.fsum(returns[sid][d] for sid in ids) / len(ids) for d in sorted(dates)}


def _build_cohort_bundle(
    strategy_ids: Sequence[str],
    *,
    force_refresh: bool = False,
    read_conn: sqlite3.Connection | None = None,
    candidate: str | None = None,
    sizing: bool = False,
) -> dict[str, Any]:
    """Recheck every binding. Only immutable, single-artifact projections can be reused."""
    from forven.db import get_db

    ids = sorted({s.strip() for s in strategy_ids if s and s.strip()})
    bundle: dict[str, Any] = {
        "returns": {}, "intervals": {}, "sharpes": {}, "assets": {}, "pairwise_corr": {},
        "result_ids": {}, "revisions": {}, "reasons": {}, "trade_reasons": {}, "coverage": {},
        "pair_coverage": {}, "errors": {}, "evidence": {},
        "portfolio_daily": {}, "portfolio_sharpe": None, "portfolio_dd_days": set(),
    }
    try:
        with (nullcontext(read_conn) if read_conn is not None else get_db()) as conn:
            evidence = _find_strategy_artifacts(
                conn, ids, rejected=bundle["reasons"], paper_candidate=candidate if not sizing else None,
            )
    except Exception:
        log.exception("Portfolio cohort lookup failed")
        bundle["errors"]["cohort"] = "lookup_failed"
        return bundle

    bundle["evidence"] = evidence
    for sid, item in evidence.items():
        bundle["assets"][sid] = _base_asset(item["symbol"])
        bundle["result_ids"][sid] = item["result_id"]
        window = item["window"]
        bundle["coverage"][sid] = _coverage([window], 0)
        try:
            sources = _scored_sources(item)
            daily = daily_returns(sources[0], window, refresh=force_refresh)
            for source in sources:
                source.check_unchanged()
            bundle["revisions"][sid] = _projection_revision(item, sources)
            bundle["coverage"][sid] = _coverage([window], len(daily))
            score = _sharpe(item["metrics"])
            if score is not None:
                bundle["sharpes"][sid] = score
            if daily:
                bundle["returns"][sid] = daily
            else:
                bundle["reasons"][sid] = "no_complete_days"
        except FileNotFoundError as exc:
            bundle["reasons"][sid] = "missing_equity" if exc.filename == item["equity_path"] else "missing_trades"
            continue
        except (ValueError, RecursionError) as exc:
            bundle["reasons"][sid] = (str(exc) if str(exc) in {"missing_scored_artifacts", "artifact_content_mismatch"}
                                      else "invalid_equity")
            continue
        except OSError:
            bundle["errors"][sid] = "artifact_read_failed"
            continue
        if sizing:
            continue
        try:
            bundle["intervals"][sid] = trade_intervals(sources[1], window, refresh=force_refresh)
        except FileNotFoundError:
            bundle["trade_reasons"][sid] = "missing_trades"
        except (ValueError, RecursionError):
            bundle["trade_reasons"][sid] = "invalid_trades"
        except OSError:
            bundle["trade_reasons"][sid] = "trade_read_failed"

    peers = [sid for sid in ids if sid != candidate]
    port_daily = _portfolio_daily(peers, bundle["returns"])
    if candidate:
        candidate_returns = bundle["returns"].get(candidate, {})
        port_daily = {d: v for d, v in port_daily.items() if d in candidate_returns}
    bundle["portfolio_daily"] = port_daily
    if len(port_daily) >= DEFAULT_MIN_OVERLAP_DAYS:
        bundle["portfolio_sharpe"] = _daily_series_sharpe(port_daily)
        threshold = float(np.percentile(list(port_daily.values()), 15))
        bundle["portfolio_dd_days"] = {d for d, v in port_daily.items() if v <= threshold}

    for i, sid in enumerate(ids):
        for other in ids[i+1:]:
            if candidate and candidate not in (sid, other):
                continue
            if sid not in evidence or other not in evidence:
                continue
            left = bundle["returns"].get(sid, {})
            right = bundle["returns"].get(other, {})
            common = sorted(left.keys() & right.keys())
            coverage = _coverage([evidence[sid]["window"], evidence[other]["window"]], len(common))
            bundle["pair_coverage"][sid, other] = bundle["pair_coverage"][other, sid] = coverage
            if len(common) < DEFAULT_MIN_OVERLAP_DAYS:
                coverage["reason"] = "insufficient_overlap"
                continue
            rho = _pearson([left[d] for d in common], [right[d] for d in common])
            if rho is None:
                coverage["reason"] = "constant_or_invalid_returns"
                continue
            bundle["pairwise_corr"][sid, other] = bundle["pairwise_corr"][other, sid] = rho
    return bundle


# ---------------------------------------------------------------------------
# 1. Research Coverage Balance (Live + Paper Portfolio Gaps)
# ---------------------------------------------------------------------------

def active_portfolio_coin_counts(
    *,
    include_paper: bool = True,
) -> dict[str, int]:
    """Count active live (+ optionally paper) strategies per base coin."""
    from forven.db import get_db

    statuses = ("live_graduated", "probation", "paper") if include_paper else ("live_graduated", "probation")
    ph = ",".join("?" for _ in statuses)
    counts: dict[str, int] = {}
    try:
        with get_db() as conn:
            rows = conn.execute(
                f"SELECT symbol FROM strategies WHERE status IN ({ph})",
                list(statuses),
            ).fetchall()
        for r in rows:
            base = _base_asset(r[0])
            if base:
                counts[base] = counts.get(base, 0) + 1
    except Exception:
        return {}
    return counts


def live_portfolio_coverage_brief(
    *,
    universe: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Summarize live book concentration, directional bias, and priority research gaps."""
    from forven.db import get_db

    # Discovery must never consume validation/holdout outcomes. Closed live
    # directions can establish the forward mix, but cannot supply a marked
    # daily return history or prove any effective number of independent bets.
    empty = {
        "available": True, "live_count": 0, "summary_text": "",
        "effective_bets": None, "mean_pairwise_corr": None, "direction_priority": None,
        "long_trade_share": None, "short_trade_share": None, "direction_status": "not_applicable",
        "correlation_status": "not_applicable", "effective_bets_status": "not_applicable",
    }
    try:
        with get_db() as conn:
            live_rows = conn.execute(
                """SELECT s.id, s.symbol,
                          COUNT(t.id) AS n,
                          COUNT(CASE WHEN lower(t.direction)='long' THEN 1 END) AS longs,
                          COUNT(CASE WHEN lower(t.direction)='short' THEN 1 END) AS shorts
                   FROM strategies s LEFT JOIN trades t
                     ON t.strategy_id=s.id AND upper(t.status)='CLOSED' AND lower(t.execution_type)='live'
                     AND COALESCE(t.source,'') NOT LIKE 'bot:%'
                     AND julianday(t.opened_at)<=julianday(t.closed_at) AND julianday(t.closed_at)<=julianday('now')
                     AND CASE WHEN json_valid(t.signal_data) THEN
                        COALESCE(json_extract(t.signal_data, '$.paper_test_simulation'),0)=0
                        AND COALESCE(json_extract(t.signal_data, '$.forced_test_signal'),0)=0
                        AND COALESCE(json_extract(t.signal_data, '$.emergency_ledger_adjustment'),0)=0
                        AND COALESCE(json_extract(t.signal_data, '$.close_incomplete'),0)=0
                         ELSE t.signal_data IS NULL OR trim(t.signal_data)='' END
                   WHERE s.status IN ('live_graduated','probation') GROUP BY s.id,s.symbol"""
            ).fetchall()
    except Exception:
        log.exception("Live portfolio coverage unavailable")
        return {**empty, "available": False, "live_count": None, "direction_status": "error",
                "correlation_status": "error", "effective_bets_status": "error"}
    if not live_rows:
        return empty

    coin_counts: Counter[str] = Counter()
    long_trades = short_trades = long_only = short_only = bidirectional = 0
    for _, symbol, observed, longs, shorts in live_rows:
        base = _base_asset(symbol)
        if base:
            coin_counts[base] += 1
        if not observed or observed != longs + shorts:
            continue
        long_trades += longs
        short_trades += shorts
        long_only += int(not shorts)
        short_only += int(not longs)
        bidirectional += int(bool(longs and shorts))

    n = len(live_rows)
    covered = long_only + short_only + bidirectional
    total_dir_trades = long_trades + short_trades
    measured = covered == n
    long_share = long_trades / total_dir_trades if measured else None
    short_share = short_trades / total_dir_trades if measured else None

    # Identify overcrowded vs under-represented coins
    if universe:
        cand_bases = [_base_asset(u) for u in universe if _base_asset(u)]
    else:
        cand_bases = ["BTC", "ETH", "SOL", "XRP", "NEAR", "BNB", "ADA", "AAVE", "LINK", "LTC", "AVAX", "DOGE", "SUI"]
    overcrowded = [c for c, cnt in coin_counts.most_common() if cnt >= 5]
    under_rep = sorted(
        {c for c in cand_bases if coin_counts.get(c, 0) <= 2},
        key=lambda c: (coin_counts.get(c, 0), c),
    )

    direction_priority = None
    lines = [f"Live portfolio coverage ({n} active strategies):"]
    if measured:
        direction_priority = "balanced"
        if short_share >= 0.58:
            direction_priority = "long_deficit"
        elif long_share >= 0.58:
            direction_priority = "short_deficit"
        lines.append(
            f"- Closed live trade mix: {long_share * 100:.0f}% long / {short_share * 100:.0f}% short "
            f"({long_only} long-only, {short_only} short-only, {bidirectional} bidirectional)."
        )
    if direction_priority == "long_deficit":
        lines.append(
            "- Priority gap (direction): portfolio is overweight shorts. Strongly prioritize long-capable or long-only hypotheses "
            "that perform during rallies and portfolio drawdowns (still subject to full Gauntlet gates)."
        )
    elif direction_priority == "short_deficit":
        lines.append(
            "- Priority gap (direction): portfolio is overweight longs. Prioritize short-capable hypotheses for bear-market balance "
            "(still subject to full Gauntlet gates)."
        )
    if under_rep:
        lines.append(f"- Under-represented markets (<=2 live strategies): {', '.join(under_rep)}.")
    if overcrowded:
        crowded_fmt = ", ".join(f"{c} ({coin_counts[c]})" for c in overcrowded)
        lines.append(
            f"- Crowded markets: {crowded_fmt}. Check diversification and side expectancy against current policy."
        )
    lines.append(
        "- Avoid building bidirectional strategies where one side persistently loses money; use single-direction if only one side has edge."
    )

    return {
        "available": True,
        "live_count": n,
        "effective_bets": None, "mean_pairwise_corr": None,
        "correlation_status": "unavailable", "effective_bets_status": "unavailable",
        "direction_status": "measured" if measured else "partial" if covered else "unavailable",
        "directional_strategies": covered,
        "coin_counts": dict(coin_counts),
        "overcrowded_coins": overcrowded,
        "underrepresented_coins": under_rep,
        "long_trade_share": round(long_share, 4) if measured else None,
        "short_trade_share": round(short_share, 4) if measured else None,
        "long_only_count": long_only,
        "short_only_count": short_only,
        "bidirectional_count": bidirectional,
        "direction_priority": direction_priority,
        "summary_text": "\n".join(lines),
    }


# ---------------------------------------------------------------------------
# 2. Gauntlet -> Paper Portfolio Fit Gates (Correlation + Contribution + Side)
# ---------------------------------------------------------------------------

def evaluate_side_expectancy(
    metrics: Mapping[str, Any] | None,
    *,
    min_side_trades_split: int = DEFAULT_MIN_SIDE_TRADES_SPLIT,
    min_side_trades_total: int = DEFAULT_MIN_SIDE_TRADES_TOTAL,
    max_losing_side_pf: float = DEFAULT_MAX_LOSING_SIDE_PF,
) -> dict[str, Any]:
    """Check whether a bidirectional strategy carries a persistently losing side leg."""
    m = metrics if isinstance(metrics, Mapping) else {}
    by_side = m.get("by_side") if isinstance(m.get("by_side"), Mapping) else {}
    is_block = m.get("in_sample") if isinstance(m.get("in_sample"), Mapping) else {}
    oos_block = m.get("out_of_sample") if isinstance(m.get("out_of_sample"), Mapping) else {}
    is_bs = is_block.get("by_side") if isinstance(is_block.get("by_side"), Mapping) else {}
    oos_bs = oos_block.get("by_side") if isinstance(oos_block.get("by_side"), Mapping) else {}

    def _side_stats(block: object) -> dict[str, Any]:
        raw = block if isinstance(block, Mapping) else {}
        trades = _safe_float(raw.get("total_trades", raw.get("trades")))
        count = int(trades) if trades is not None and trades >= 0 and trades.is_integer() else None
        ret = _safe_float(raw.get("total_return_pct", raw.get("pnl_pct")))
        avg = _safe_float(raw.get("avg_return_pct", raw.get("avg_trade_pct")))
        if avg is None and ret is not None and count:
            avg = ret / count
        return {"trades": count, "return_pct": ret, "avg_return_pct": avg,
                "profit_factor": _safe_float(raw.get("profit_factor"))}

    stats = {name: _side_stats(by_side.get(name)) for name in ("long", "short")}
    mode = m.get("trade_mode")
    active = [name for name, side in stats.items() if side["trades"]]
    bidirectional = len(active) == 2
    result: dict[str, Any] = {
        **stats, "bidirectional": bidirectional, "return_unit": "fraction",
        "status": "unavailable", "reason": "missing_directional_counts",
        "verdict": None, "detail": None, "failing_sides": [],
    }
    if any(name in by_side and st["trades"] is None for name, st in stats.items()):
        return {**result, "reason": "invalid_directional_counts"}
    if by_side and "total_trades" in m:
        total = _safe_float(m["total_trades"])
        if total is None or sum(st["trades"] or 0 for st in stats.values()) != total:
            return {**result, "reason": "inconsistent_directional_counts"}
    if mode in ("long_only", "short_only"):
        if any(name + "_only" != mode for name in active):
            return {**result, "reason": "contradictory_trade_mode"}
        return {**result, "status": "not_applicable", "reason": "single_direction", "verdict": "PASS"}
    if mode is None and len(active) == 1:
        # Standalone legacy diagnostics. Bound reports always supply the contract's mode.
        return {**result, "status": "not_applicable", "reason": "single_direction", "verdict": "PASS"}
    if not bidirectional or mode not in (None, "both"):
        return result

    missing = False
    failing_sides: list[dict[str, Any]] = []
    for name, st in stats.items():
        ins, oos = _side_stats(is_bs.get(name)), _side_stats(oos_bs.get(name))
        n_tr, ret, pf = st["trades"], st["return_pct"], st["profit_factor"]
        split_persistent = (
            n_tr >= min_side_trades_split
            and all((leg["trades"] or 0) >= 5 and leg["return_pct"] is not None
                    and leg["return_pct"] <= 0 for leg in (ins, oos))
        )
        aggregate = n_tr >= min_side_trades_total and ret is not None and ret <= 0
        if ret is None or (aggregate and (pf is None or pf < 0)):
            missing = True
        if (m.get("scored_window") == "split" and n_tr >= min_side_trades_split
                and any(leg["trades"] is None or (leg["trades"] >= 5 and leg["return_pct"] is None)
                        for leg in (ins, oos))):
            missing = True
        if split_persistent or (aggregate and pf is not None and 0 <= pf < max_losing_side_pf):
            failing_sides.append({
                "side": name, "trades": n_tr, "return_pct": ret, "profit_factor": pf,
                "reason": "persistent_is_oos_negative" if split_persistent else "aggregate_negative_pf",
            })
    if failing_sides:
        parts = []
        for side in failing_sides:
            pf_txt = f", PF {side['profit_factor']:.2f}" if side["profit_factor"] is not None else ""
            ret_txt = f"{side['return_pct']:+.2%}" if side["return_pct"] is not None else "negative"
            parts.append(f"{side['side']} leg ({side['trades']} trades, {ret_txt}{pf_txt})")
        return {
            **result, "status": "measured", "reason": None, "verdict": "FAIL", "failing_sides": failing_sides,
            "detail": f"Losing side leg in bidirectional strategy: {', '.join(parts)}. "
                      "Fix that direction or register a single-direction strategy.",
        }
    if missing:
        return {**result, "reason": "incomplete_side_metrics"}
    return {**result, "status": "measured", "reason": None, "verdict": "PASS"}


def _peer_ids(
    conn: sqlite3.Connection, strategy_id: str, statuses: Sequence[str] = PAPER_PEER_STATUSES,
) -> list[str]:
    if not statuses:
        return []
    placeholders = ",".join("?" for _ in statuses)
    return [row[0] for row in conn.execute(
        f"SELECT id FROM strategies WHERE (status IN ({placeholders}) OR stage IN ({placeholders})) "
        "AND id != ? ORDER BY id", [*statuses, *statuses, strategy_id],
    )]


def _projection_revision(item: PortfolioEvidence, sources: tuple[FileRevision, ...]) -> str:
    return hashlib.sha256(f"{item['revision']}:{sources}".encode()).hexdigest()


def verified_paper_candidate(
    conn: sqlite3.Connection, strategy_id: str, result_id: str, result_revision: str,
) -> PortfolioEvidence | None:
    """Verify the execution contract and data even when no peer curve is needed."""
    candidate = _find_strategy_artifacts(conn, [strategy_id]).get(strategy_id)
    if candidate and candidate["result_id"] == result_id and candidate["revision"] == result_revision:
        return candidate
    return None


def paper_comparison_current(
    conn: sqlite3.Connection, strategy_id: str, receipt: dict[str, Any],
) -> bool:
    """Recheck the selected rows and file bytes without rebuilding any projections."""
    try:
        candidate = verified_paper_candidate(conn, strategy_id, receipt["result_id"], receipt["result_revision"])
        if candidate is None:
            return False
        check = receipt["checks"]["portfolio_correlation"]
        if not check["enforced"]:
            return True
        peers = _peer_ids(conn, strategy_id)
        if peers != sorted(receipt["peer_result_ids"]):
            return False
        if not peers:
            if check["status"] != "not_applicable" or check["reason"] != "empty_peer_set":
                return False
            # Legacy row-only confirmations do not claim any observations.
            # A published candidate still has to match the reviewed ledgers.
            return not candidate["files"] or _projection_revision(
                candidate, _scored_sources(candidate),
            ) == receipt["projection_revisions"].get(strategy_id)
        current = _find_strategy_artifacts(conn, peers, paper_candidate=strategy_id)
        if len(current) != len(peers):
            return False
        # Reuse the validated revision for the candidate's curve as well.
        current[strategy_id] = candidate
        reviewed: list[FileRevision] = []
        for sid, item in current.items():
            if sid != strategy_id and item["result_id"] != receipt["peer_result_ids"][sid]:
                return False
            sources = _scored_sources(item)
            if _projection_revision(item, sources) != receipt["projection_revisions"].get(sid):
                return False
            reviewed.extend(sources)
        # A prior file may have changed while a later peer was being hashed.
        for source in reviewed:
            source.check_unchanged()
        return True
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return False


def evaluate_portfolio_fit(
    strategy_id: str,
    metrics: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    *,
    cohort_statuses: Sequence[str] = PAPER_PEER_STATUSES,
    expected_result_id: str | None = None,
) -> dict[str, Any]:
    """Evaluate a candidate strategy's peer redundancy, portfolio lift, and side balance."""
    from forven import paper_door
    from forven.db import get_db

    door = paper_door.resolve(config or {})
    max_corr = float(door.get("max_peer_correlation", DEFAULT_MAX_PEER_CORRELATION))
    min_lift = float(door.get("min_replacement_sharpe_lift", DEFAULT_MIN_REPLACEMENT_SHARPE_LIFT))
    corr_enforced = paper_door.enforced_at_paper(config or {}, "portfolio_correlation")
    side_enforced = paper_door.enforced_at_paper(config or {}, "side_expectancy")

    peer_ids: list[str] = []
    try:
        with get_db() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            peer_ids = _peer_ids(conn, strategy_id, cohort_statuses)
            bundle = _build_cohort_bundle([strategy_id, *peer_ids], read_conn=conn, candidate=strategy_id)
    except Exception:
        log.exception("Portfolio peer lookup failed for %s", strategy_id)
        bundle = {"errors": {"cohort": "lookup_failed"}}

    errors = bundle.get("errors", {})
    evidence = bundle.get("evidence", {})
    candidate = evidence.get(strategy_id)
    result_id = candidate["result_id"] if candidate else None
    mismatch = expected_result_id is not None and result_id != expected_result_id
    if candidate and not mismatch:
        bound_metrics = candidate["metrics"]
        side_result = evaluate_side_expectancy({**bound_metrics, "trade_mode": candidate["trade_mode"]})
        cand_sharpe = _sharpe(bound_metrics)
    else:
        side_result = evaluate_side_expectancy(None)
        side_result["reason"] = "confirmation_mismatch" if mismatch else "missing_bound_result"
        if "cohort" in errors:
            side_result.update(status="error", reason="lookup_failed")
        # A submitted score may be displayed separately for diagnostics. Never
        # compare it or grant a replacement without the bound ledger.
        cand_sharpe = _sharpe(metrics or {}) if expected_result_id is None else None
    side_result.update(enforced=side_enforced, result_id=result_id if not mismatch else None)

    returns = bundle.get("returns", {})
    cand_rets = returns.get(strategy_id, {}) if not mismatch else {}
    correlations = bundle.get("pairwise_corr", {}) if not mismatch else {}
    matched = {pid: correlations[strategy_id, pid] for pid in peer_ids if (strategy_id, pid) in correlations}
    if errors:
        status, reason = "error", next(iter(errors.values()))
    elif candidate and candidate["files"] and strategy_id not in bundle["revisions"]:
        status, reason = "unavailable", bundle["reasons"].get(strategy_id, "invalid_scored_artifacts")
    elif not peer_ids:
        status, reason = "not_applicable", "empty_peer_set"
    elif mismatch:
        status, reason = "unavailable", "confirmation_mismatch"
    elif not cand_rets:
        status, reason = "unavailable", bundle["reasons"].get(strategy_id, "missing_candidate_returns")
    elif len(matched) != len(peer_ids):
        status, reason = "unavailable", "incomplete_peer_coverage"
    else:
        status, reason = "measured", None

    worst_peer_id = max(matched, key=matched.get) if matched else None
    max_peer_corr = matched.get(worst_peer_id)
    worst_peer_asset = bundle.get("assets", {}).get(worst_peer_id)
    worst_peer_sharpe = bundle.get("sharpes", {}).get(worst_peer_id)
    worst_peer_overlap = worst_peer_dd_corr = None
    dd_days = bundle.get("portfolio_dd_days", set())
    comparable_candidate = comparable_peer = None
    if worst_peer_id:
        other = returns[worst_peer_id]
        common = sorted(cand_rets.keys() & other.keys())
        comparable_candidate = _daily_series_sharpe({d: cand_rets[d] for d in common})
        comparable_peer = _daily_series_sharpe({d: other[d] for d in common})
        dd_common = dd_days.intersection(common)
        if len(dd_common) >= 15:
            worst_peer_dd_corr = _pearson([cand_rets[d] for d in dd_common], [other[d] for d in dd_common])
        # Trade overlap is descriptive only. Do not infer absence of a trade
        # outside either participant's observed window.
        left, right = candidate["window"], evidence[worst_peer_id]["window"]
        start, end = max(left.start, right.start), min(left.end, right.end)
        def clipped(sid: str) -> list[tuple[float, float, int]]:
            return [(max(start, a), min(end, b), sign) for a, b, sign in bundle["intervals"].get(sid, ())
                    if a < end and b > start]
        worst_peer_overlap = _trade_overlap_ratio(clipped(strategy_id), clipped(worst_peer_id))

    port_daily = bundle.get("portfolio_daily", {}) if not mismatch else {}
    port_corr = port_dd_corr = port_candidate_sharpe = required_sharpe = adds_portfolio_value = None
    port_sharpe = bundle.get("portfolio_sharpe") if not mismatch else None
    if len(port_daily) >= DEFAULT_MIN_OVERLAP_DAYS:
        port_candidate_sharpe = _daily_series_sharpe({d: cand_rets[d] for d in port_daily})
        port_corr = _pearson([cand_rets[d] for d in port_daily], list(port_daily.values()))
        if len(dd_days) >= 15:
            port_dd_corr = _pearson([cand_rets[d] for d in dd_days], [port_daily[d] for d in dd_days])
        if port_corr is not None and port_sharpe is not None and port_candidate_sharpe is not None:
            required_sharpe = max(0.0, port_corr * port_sharpe)
            adds_portfolio_value = port_candidate_sharpe > required_sharpe

    replacement_candidate = False
    corr_verdict = corr_detail = None
    if status == "measured" and max_peer_corr < max_corr:
        corr_verdict = "PASS"
    elif max_peer_corr is not None and max_peer_corr >= max_corr:
        if (cand_sharpe is None or worst_peer_sharpe is None or comparable_candidate is None
                or comparable_peer is None):
            if status == "measured":
                status, reason = "unavailable", "missing_replacement_sharpe"
        elif (comparable_peer > 0 and comparable_candidate >= comparable_peer * min_lift
              and worst_peer_sharpe > 0 and cand_sharpe >= worst_peer_sharpe * min_lift):
            if status == "measured":
                replacement_candidate = True
                corr_verdict = "REPLACE"
                corr_detail = (
                    f"Correlated with {worst_peer_id} ({worst_peer_asset or '?'}, corr {max_peer_corr:.2f}). "
                    f"Matched Sharpe {comparable_candidate:.2f} vs {comparable_peer:.2f} qualifies for replacement review."
                )
        else:
            corr_verdict = "FAIL" if corr_enforced else "HIGH"
            corr_detail = (
                f"Redundant correlated twin: daily return corr {max_peer_corr:.2f} with active "
                f"{worst_peer_id} ({worst_peer_asset or '?'}, ceiling {max_corr:.2f}). "
                f"Requires >= {int(round((min_lift - 1.0) * 100))}% Sharpe uplift to qualify as replacement."
            )

    return {
        "status": status, "reason": reason, "result_id": result_id if not mismatch else None,
        "peer_count": len(peer_ids), "matched_peer_count": len(matched),
        "result_revision": candidate["revision"] if candidate and not mismatch else None,
        "projection_revisions": bundle.get("revisions", {}),
        "peer_result_ids": {sid: evidence[sid]["result_id"] for sid in peer_ids if sid in evidence},
        "peer_result_revisions": {sid: evidence[sid]["revision"] for sid in peer_ids if sid in evidence},
        "coverage": {pid: bundle.get("pair_coverage", {}).get((strategy_id, pid)) for pid in peer_ids},
        "exclusions": {**bundle.get("reasons", {}), **errors}, "membership": "frozen_at_evaluation",
        "trade_overlap_status": "measured" if worst_peer_overlap is not None else "unavailable",
        "drawdown_status": "measured" if worst_peer_dd_corr is not None else "unavailable",
        "matched_peer_sharpe": comparable_peer, "matched_candidate_sharpe": comparable_candidate,
        "portfolio_candidate_sharpe": port_candidate_sharpe,
        "max_peer_corr": round(max_peer_corr, 3) if max_peer_corr is not None else None,
        "max_corr_limit": round(max_corr, 2),
        "peer_id": worst_peer_id,
        "peer_asset": worst_peer_asset,
        "peer_sharpe": round(worst_peer_sharpe, 2) if worst_peer_sharpe is not None else None,
        "candidate_sharpe": round(cand_sharpe, 2) if cand_sharpe is not None else None,
        "trade_overlap": round(worst_peer_overlap, 3) if worst_peer_overlap is not None else None,
        "drawdown_corr": round(worst_peer_dd_corr, 3) if worst_peer_dd_corr is not None else None,
        "replacement_candidate": replacement_candidate,
        "portfolio_corr": round(port_corr, 3) if port_corr is not None else None,
        "portfolio_dd_corr": round(port_dd_corr, 3) if port_dd_corr is not None else None,
        "portfolio_sharpe": round(port_sharpe, 2) if port_sharpe is not None else None,
        "required_sharpe": round(required_sharpe, 2) if required_sharpe is not None else None,
        "adds_portfolio_value": adds_portfolio_value,
        "enforced": corr_enforced,
        "verdict": corr_verdict,
        "detail": corr_detail,
        "side_expectancy": side_result,
    }


# ---------------------------------------------------------------------------
# 3. Live Dynamic Open-Book Correlation Sizing Multiplier ([0.75x .. 1.25x])
# ---------------------------------------------------------------------------

def open_book_correlation_multiplier(
    strategy_id: str,
    open_strategy_ids: Sequence[str],
    *,
    cohort_ids: Sequence[str] | None = None,
    floor: float = OPEN_CORR_FLOOR,
    ceil: float = OPEN_CORR_CEIL,
    decay: float = OPEN_CORR_DECAY,
    read_conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Only a verified empty book or fully measured peers can earn positive adjustments."""
    sid = str(strategy_id or "").strip()
    peers = sorted({str(s or "").strip() for s in open_strategy_ids})
    info = {
        "multiplier": 1.0, "open_corr_sum": 0.0, "open_peers_matched": 0,
        "open_peers_total": len(peers), "open_peer_ids": peers, "method": METHOD,
    }
    if not sid:
        return {**info, "reason": "no_strategy_id"}
    if not peers and read_conn is None:
        return {**info, "multiplier": round(ceil, 4), "reason": "uncorrelated_empty_book"}

    # Cohort membership outside the open inventory must not affect admission.
    ids = [sid, *peers]
    bundle = (_build_cohort_bundle(ids, read_conn=read_conn, candidate=sid, sizing=True)
              if read_conn is not None else _build_cohort_bundle(ids))
    if "cohort" in bundle.get("errors", {}) and read_conn is not None:
        raise ValueError("sizing_history_unavailable")
    info["coverage"] = {pid: bundle.get("pair_coverage", {}).get((sid, pid)) for pid in peers}
    info["result_ids"] = bundle.get("result_ids", {})
    info["revisions"] = bundle.get("revisions", {})
    bindings = {
        peer: {"asset": _base_asset(item["symbol"]), "result_id": item["result_id"],
               "timeframe": item["timeframe"]}
        for peer, item in bundle.get("evidence", {}).items()
    }
    info["candidate_binding"] = bindings.get(sid)
    info["peer_bindings"] = {peer: bindings[peer] for peer in peers if peer in bindings}
    if sid not in bundle.get("returns", {}):
        return {**info, "reason": "no_return_history"}
    if not peers:
        return {**info, "multiplier": round(ceil, 4), "reason": "uncorrelated_empty_book"}
    correlations = bundle.get("pairwise_corr", {})
    observed = []
    for peer in peers:
        rho = _safe_float(correlations.get((sid, peer)))
        if peer != sid and rho is not None and -1 <= rho <= 1:
            observed.append(max(0.0, rho))
    corr_sum = math.fsum(observed)
    multiplier = max(floor, min(ceil, ceil / (1.0 + decay * corr_sum)))
    complete = len(observed) == len(peers) and not any(
        summary and summary["excluded"] for summary in info["coverage"].values()
    )
    if not complete:
        multiplier = min(1.0, multiplier)
    return {
        **info,
        "multiplier": round(multiplier, 4),
        "open_corr_sum": round(corr_sum, 4),
        "open_peers_matched": len(observed),
        "reason": "open_book_corr" if complete else "partial_peer_coverage",
    }
