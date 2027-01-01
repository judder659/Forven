"""Turn research evidence into distinct experiments for internal creation slots.

This module is deliberately independent of task execution, market I/O and the
promotion policy. Only the internal planner can allocate a question. External
claims and operator ideas must be tested as stated.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from forven.discovery import (
    ALL_CONDITIONS, ALL_EVENTS, HORIZON, INTERVAL, PANEL_TRIALS, PANEL_VERSION, VERSION, Evidence, Probe,
)
from forven.research_holdout import HOLDOUT_RESULT_TYPE, normalize_settings, protected_cutoff, utc

# Prompts ask for a causal distinction and a negative control. These are not
# rules to implement verbatim. Keep unscreened slots for genuinely new ideas.
QUESTIONS = {
    "liquidity_recovery": (
        "How could you tell temporary price pressure from a lasting repricing? "
        "Compare similar-sized moves with different subsequent recovery speeds."
    ),
    "costly_urgency": (
        "When might an impatient participant keep paying for immediacy across several bars? "
        "Compare with equally busy periods that make little directional progress."
    ),
    "risk_transfer": (
        "What observable sequence would distinguish forced risk reduction from ordinary selling? "
        "Specify a case where the same price decline should give no signal."
    ),
    "fragmented_demand": (
        "How might a large order split over time leave a different price path than a single shock? "
        "Match total movement and volume while testing the order of events."
    ),
    "inventory_reset": (
        "After a one-sided move, when might liquidity providers need to rebalance inventory? "
        "Use a control with a similar trend but no sign of absorption."
    ),
    "false_consensus": (
        "When might apparent agreement across successive closes conceal weakening demand? "
        "Compare paths with equal returns and different participation."
    ),
    "failed_recovery": (
        "What would make a second failed recovery more informative than the first? "
        "Compare an otherwise similar path with only one recovery attempt."
    ),
    "holding_decay": (
        "Which market behaviour could make the useful life of a signal shorter than the life of the move? "
        "Specify in advance when the effect should disappear and use a later entry as a control."
    ),
    "crowded_carry": (
        "When can the side paying to hold a perpetual position become vulnerable to an unwind? "
        "Separate the funding payment itself from any subsequent price move. Verify local funding coverage."
    ),
    "liquidity_vacuum": (
        "Can a large displacement on little turnover persist once participation returns? "
        "Distinguish a temporary gap in liquidity from slow adoption of a new price."
    ),
    "funding_basis_divergence": (
        "When does a reversal in extreme prior funding or perpetual-spot basis divergence "
        "precede a price shift beyond the carry payment itself? "
        "Use strictly lagged funding inputs and compare against periods where extreme funding stays persistent."
    ),
    "btc_relative_regime": (
        "When does an altcoin's prior return relative to BTC separate idiosyncratic continuation "
        "from broad beta-driven drift? "
        "Use only a pre-aligned causal BTC reference series and compare against matched moves in line with BTC."
    ),
}

# Rotate the disproof test independently of the economic question. None of
# these design choices depends on a favourable return or a confirmation run.
DESIGNS = {
    "delay": "Specify what should be lost if entry is delayed one bar.",
    "sequence": "Identify which two observations must occur in order. Consider the reversed order.",
    "asymmetry": "Predict whether the opposite side should behave differently and explain why.",
    "decay": "State a holding horizon and a time beyond which the mechanism should have expired.",
    "participation": "Distinguish changes in participation from movements of the same size on ordinary volume.",
    "persistence": "Distinguish a one-bar shock from repeated pressure with the same cumulative move.",
    "prior_state": "Name a preceding market state that should reverse or erase the effect.",
    "exposure": "Find a simpler rule with similar time in the market. Explain what it should miss.",
}

LIVE_ATTRIBUTION_SUMMARY_KEY = "forven:live_attribution:summary"
_FEEDBACK_SCHEMA_VERSION = 3
_SETTINGS_KV_KEY = "forven:settings"
DEFAULT_FEEDBACK_MAX_AGE_DAYS = 14
MIN_LIVE_DECAY_COUNT = 5
MAX_DECAY_PENALTY = 3
MAX_OVERLAP_PENALTY = 2
EXHAUSTED_FAMILY_PENALTY = 3
MAX_FEEDBACK_PENALTY = 5
EXPLORATION_FLOOR_SHARE = 0.30

# Coarse mapping from discovery questions and event-study probes to canonical
# strategy families (matching forven.strategy_diversity / research_holdout).
QUESTION_FAMILIES: dict[str, tuple[str, ...]] = {
    "liquidity_recovery": ("bollinger", "vwap", "rsi"),
    "costly_urgency": ("volume", "adx", "macd"),
    "risk_transfer": ("volume", "bollinger"),
    "fragmented_demand": ("volume", "vwap"),
    "inventory_reset": ("bollinger", "rsi", "stochastic"),
    "false_consensus": ("rsi", "macd", "volume"),
    "failed_recovery": ("donchian", "bollinger", "rsi"),
    "holding_decay": ("ema", "macd", "supertrend"),
    "crowded_carry": ("funding",),
    "liquidity_vacuum": ("volume", "donchian", "keltner"),
    "funding_basis_divergence": ("funding",),
    "btc_relative_regime": ("ema", "adx"),
}

_PROBE_EVENT_FAMILIES: dict[str, tuple[str, ...]] = {
    "range_break": ("donchian", "orb", "keltner"),
    "failed_break": ("donchian", "bollinger"),
    "pullback": ("ema", "vwap", "supertrend"),
    "shock_reversal": ("bollinger", "rsi"),
    "persistence": ("ema", "macd", "adx"),
    "expansion": ("volume", "keltner", "donchian"),
    "funding_extreme_unwind": ("funding",),
}

_KNOWN_ROOT_FAMILIES = frozenset({
    "rsi", "stochastic", "macd", "ema", "bollinger", "donchian",
    "keltner", "vwap", "supertrend", "adx", "orb", "funding", "volume",
})

_FAMILY_ALIASES: dict[str, str] = {
    "bb": "bollinger",
    "zscore": "bollinger",
    "connors": "rsi",
    "stoch": "stochastic",
    "kdj": "stochastic",
    "obv": "volume",
    "mfi": "volume",
    "chaikin": "volume",
    "adl": "volume",
    "dema": "ema",
    "tema": "ema",
    "hma": "ema",
    "ppo": "macd",
    "trix": "macd",
    "aroon": "adx",
    "carry": "funding",
    "basis": "funding",
}


@dataclass(frozen=True)
class Assignment:
    brief: str
    record: dict

    def comparison_brief(self, market: str, peer: str) -> str:
        intro = f"Test the same rule on {market} and {peer}. Use {peer} as a comparison only. "
        if self.record["kind"] == "challenge":
            request = {
                "asset": market, "timeframe": INTERVAL, "strategy_type": "rule_engine",
                "compare_entry_filter": True, "params": {"assigned_probe": True},
            }
            horizon = int(self.record.get("horizon", HORIZON))
            registration = (
                "The selection replay supplies an aligned BTC reference. Report a missing feed if the "
                "registration environment cannot reproduce it. Never substitute a proxy or fetch a second asset."
                if self.record["mechanism_id"].endswith("_btc_rel_strength")
                else "Register the primary strategy module with register_strategy."
            )
            return (
                f"{intro}After writing the hypothesis, replay the exact event and condition. "
                f"Call run_backtest with {json.dumps(request)}. "
                "The tool tests both markets with and without the filter, including doubled costs, "
                f"ATR protection and a {horizon}-bar time stop. Use the returned prototype_params "
                f"to check the entries of your predeclared implementation. {registration} Report contrary evidence."
            )
        return (
            f"{intro}When the mechanism is an entry filter, call run_backtest with strategy_type=rule_engine, "
            "params={spec: ...} and compare_entry_filter=true. Put the proposed filter last in each "
            "active entry side's AND conditions. This compares both markets with and without that filter "
            "and doubles trading costs as a stress test. Report if it adds nothing over the simpler rule."
        )


def _stats(sample: Evidence) -> dict:
    return {
        "pairs": sample.pairs, "entries": sample.entries, "markets": sample.markets,
        "supporting": len(sample.supporting), "positive_blocks": sample.positive_blocks, "blocks": sample.blocks,
        "difference_bps": round(sample.difference_bps, 3), "net_bps": round(sample.net_bps, 3),
        "double_cost_bps": round(sample.stressed_bps, 3),
    }


def _challenge(probe: Probe, end: str, fee_bps: float, slippage_bps: float) -> Assignment:
    repeat = probe.repeat
    if repeat is None:
        raise ValueError("Missing replication")
    record: dict[str, Any] = {
        "version": VERSION, "kind": "challenge", "mechanism_id": probe.mechanism_id,
        "timeframe": INTERVAL, "end_exclusive": end, "trials": probe.trials,
        "fee_bps": fee_bps, "slippage_bps": slippage_bps,
        "fit": _stats(probe.fit), "replication": _stats(repeat),
    }
    if probe.trials == PANEL_TRIALS:
        # Even a six-bar winner was selected from the entire expanded grid.
        record.update(version=PANEL_VERSION, horizon=probe.horizon)
    filtered = "the event side (+1 long or -1 short)" if probe.condition == "btc_rel_strength" else "1"
    return Assignment(
        f"Try to disprove this observation on {INTERVAL} candles before {end}. "
        f"Test {ALL_EVENTS[probe.event]} when {ALL_CONDITIONS[probe.condition]}. "
        f"This was selected from {probe.trials} comparisons on earlier data. The subsequent 180 training days "
        f"had {repeat.entries} entries and {repeat.pairs} matched pairs. "
        f"{len(repeat.supporting)}/{repeat.markets} markets supported both a positive difference and a net gain "
        f"at double costs. Across-market medians were {repeat.net_bps:+.1f} bp per entry after costs, "
        f"{repeat.stressed_bps:+.1f} bp at doubled costs and {repeat.difference_bps:+.1f} bp versus the control. "
        f"The exploratory calculation used the next open, a {probe.horizon * 4}-hour hold, 1x, both directions, historical funding, "
        f"{fee_bps:g} bp fees and {slippage_bps:g} bp slippage per side. "
        "The study matched earlier controls on market, side and prior weekly trend. "
        "The execution comparison instead trades every eligible event with and without the filter. "
        "Reuse the exact causal features via `from forven.strategies.indicators import compute_indicator`, "
        "then `x = compute_indicator(df, {'kind': 'discovery_v1', 'id': 'probe'})`. "
        f"`x['probe_{probe.event}']` is +1 for long or -1 for short. "
        f"Require `x['probe_{probe.condition}']` to equal {filtered} for the filtered entry. "
        "A less negative result than the control can still "
        "lose money. Identify a distinct economic cause and a test that separates it from market or trend exposure. "
        "These measurements are research context only. They confer no gate credit.",
        record,
    )


def _canonical_family(name: object) -> str:
    """Normalize strategy/family labels without collapsing unrelated custom types."""
    text = str(name or "").strip().lower()
    if not text:
        return ""
    if text.startswith("type:"):
        text = text[5:].strip()
    if text in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[text]
    prefix = text.split("_", 1)[0]
    if prefix in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[prefix]
    if prefix in _KNOWN_ROOT_FAMILIES:
        return prefix
    return text


def _safe_finite_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _safe_nonneg_int(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


def _parse_utc(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _read_kv_json(conn: sqlite3.Connection, key: str) -> Any:
    if not _has_table(conn, "kv"):
        return None
    try:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    raw = row[0]
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            return json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            return None
    return raw


def empty_discovery_feedback() -> dict[str, Any]:
    """Return a safe empty discovery-feedback payload with no steering bias."""
    return {
        "exhausted_families": [],
        "family_budget_counts": {},
        "max_family_shots": 0,
        "family_decay": {},
        "close_reason_stats": {},
        "overlap_pairs": [],
        "has_signal": False,
    }


def _load_holdout_budget_status(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime,
    holdout_settings: Mapping[str, Any] | None = None,
) -> tuple[list[str], dict[str, int], int]:
    """Return ``(exhausted_families, counts, limit)`` for the current holdout bucket.

    Holdout isolation: reads ONLY the four budget-accounting JSON fields from
    ``backtest_results.config_json`` (``holdout_spent``, ``status``,
    ``request.family``, ``request.cutoff``). Never reads ``metrics_json``,
    ``start_date``, ``end_date``, scores, returns, or pass/fail verdicts, and
    never returns or stores the cutoff date.
    """
    if holdout_settings is not None:
        cfg = normalize_settings(holdout_settings)
    else:
        raw_settings = _read_kv_json(conn, _SETTINGS_KV_KEY)
        research_block = raw_settings.get("research_settings") if isinstance(raw_settings, Mapping) else None
        raw_holdout = research_block.get("research_holdout") if isinstance(research_block, Mapping) else None
        cfg = normalize_settings(raw_holdout)

    cutoff = protected_cutoff(cfg, now=now_dt)
    limit = int(cfg.get("max_family_shots") or 0)
    if cutoff is None or str(cfg.get("paper_mode") or "").lower() == "off" or limit <= 0:
        return [], {}, 0
    if not _has_table(conn, "backtest_results"):
        return [], {}, limit

    try:
        rows = conn.execute(
            """SELECT json_extract(config_json, '$.holdout_spent'),
                      json_extract(config_json, '$.status'),
                      json_extract(config_json, '$.request.family'),
                      json_extract(config_json, '$.request.cutoff')
               FROM backtest_results
               WHERE result_type = ?
                 AND json_valid(config_json)""",
            (HOLDOUT_RESULT_TYPE,),
        ).fetchall()
    except sqlite3.Error:
        return [], {}, limit

    counts: Counter[str] = Counter()
    for spent_flag, status, req_family, req_cutoff in rows:
        is_spent = bool(spent_flag) or str(status or "").strip().lower() in {"running", "succeeded"}
        if not is_spent:
            continue
        family = str(req_family or "").strip().lower()
        if not family:
            continue
        if utc(req_cutoff) == cutoff:
            counts[family] += 1

    sorted_counts = dict(sorted(counts.items()))
    exhausted = sorted(fam for fam, count in sorted_counts.items() if count >= limit)
    return exhausted, sorted_counts, limit


def load_discovery_feedback(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    max_age_days: int = DEFAULT_FEEDBACK_MAX_AGE_DAYS,
    holdout_settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load read-only live attribution and holdout-budget exhaustion signals.

    Reads ONLY:
    - ``kv`` key ``forven:live_attribution:summary`` (only a current, versioned
      report generated within the last ``max_age_days``).
    - Quarterly holdout-budget exhaustion counts (and ``forven:settings``
      holdout limits when ``holdout_settings`` is omitted).

    Never reads or exposes sealed holdout dates, scores, returns, or verdicts.
    """
    feedback = empty_discovery_feedback()
    if now is None:
        now_dt = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now_dt = now.replace(tzinfo=timezone.utc)
    else:
        now_dt = now.astimezone(timezone.utc)

    exhausted, budget_counts, limit = _load_holdout_budget_status(
        conn, now_dt=now_dt, holdout_settings=holdout_settings,
    )
    feedback["exhausted_families"] = exhausted
    feedback["family_budget_counts"] = budget_counts
    feedback["max_family_shots"] = limit

    summary = _read_kv_json(conn, LIVE_ATTRIBUTION_SUMMARY_KEY)
    return feedback_from_summary(summary, now_dt, feedback=feedback, max_age_days=max_age_days)


def feedback_from_summary(
    summary: Mapping[str, Any] | None, now_dt: datetime, *,
    feedback: dict[str, Any] | None = None, max_age_days: int = DEFAULT_FEEDBACK_MAX_AGE_DAYS,
) -> dict[str, Any]:
    """Recalculate the performance component without accessing sealed research."""
    if feedback is None:
        feedback = empty_discovery_feedback()
    age_limit = timedelta(days=max(1, int(max_age_days)))
    if isinstance(summary, Mapping) and summary.get("schema_version") == _FEEDBACK_SCHEMA_VERSION:
        generated_at = _parse_utc(summary.get("generated_at"))
        if generated_at is not None and timedelta(0) <= now_dt - generated_at <= age_limit:
            raw_by_strategy = summary.get("by_strategy")
            strategy_families: dict[str, str] = {}
            if isinstance(raw_by_strategy, Mapping):
                for sid, meta in raw_by_strategy.items():
                    if isinstance(meta, Mapping):
                        fam = str(meta.get("family") or "").strip().lower()
                        if fam and fam != "unknown":
                            strategy_families[str(sid).strip()] = fam

            raw_by_family = summary.get("by_family")
            if isinstance(raw_by_family, Mapping):
                family_decay: dict[str, dict[str, Any]] = {}
                for family, stats in raw_by_family.items():
                    fam = str(family or "").strip().lower()
                    if not fam or fam == "unknown" or not isinstance(stats, Mapping):
                        continue
                    # Only the subset with an entry-bound, comparable baseline
                    # contributes to decay. Total reconciled closes can be larger.
                    live_count = _safe_nonneg_int(stats.get("decay_count"))
                    decay_bps = _safe_finite_float(stats.get("decay_bps"))
                    # Missing receipts are not random. A partial cohort cannot
                    # justify steering the next generation away from a family.
                    total = _safe_nonneg_int(stats.get("count"))
                    incomplete = _safe_nonneg_int(stats.get("incomplete_count"))
                    if (not live_count or live_count > total or decay_bps is None
                            or 5 * live_count < 4 * (total + incomplete)):
                        continue
                    win_rate = _safe_finite_float(stats.get("win_rate"))
                    strategy_count = _safe_nonneg_int(stats.get("strategy_count"))
                    family_decay[fam] = {
                        "live_count": live_count,
                        "decay_bps": decay_bps,
                        "win_rate": win_rate,
                        "strategy_count": strategy_count,
                    }
                feedback["family_decay"] = family_decay

            raw_close = summary.get("by_close_reason")
            if isinstance(raw_close, Mapping):
                close_stats: dict[str, dict[str, Any]] = {}
                for reason, stats in raw_close.items():
                    key = str(reason or "").strip().lower()
                    if not key or not isinstance(stats, Mapping):
                        continue
                    count = _safe_nonneg_int(stats.get("count"))
                    if count <= 0:
                        continue
                    close_stats[key] = {
                        "count": count,
                        "mean_exit_lag_bps": _safe_finite_float(stats.get("mean_exit_lag_bps")),
                        "median_exit_lag_bps": _safe_finite_float(stats.get("median_exit_lag_bps")),
                        "max_exit_lag_bps": _safe_finite_float(stats.get("max_exit_lag_bps")),
                        "win_rate": _safe_finite_float(stats.get("win_rate")),
                    }
                feedback["close_reason_stats"] = close_stats

            raw_pairs = summary.get("overlap_pairs")
            if isinstance(raw_pairs, list):
                pairs: list[dict[str, Any]] = []
                for item in raw_pairs:
                    if not isinstance(item, Mapping):
                        continue
                    strat_a = str(item.get("strategy_a") or "").strip()
                    strat_b = str(item.get("strategy_b") or "").strip()
                    co_entries = _safe_nonneg_int(item.get("co_entries"))
                    jaccard = _safe_finite_float(item.get("jaccard_overlap"))
                    if (not strat_a or not strat_b or strat_a == strat_b or co_entries < 2
                            or jaccard is None or not 0 <= jaccard <= 1):
                        continue
                    pair_entry: dict[str, Any] = {
                        "strategy_a": strat_a,
                        "strategy_b": strat_b,
                        "co_entries": co_entries,
                        "jaccard_overlap": jaccard,
                    }
                    fam_a = str(item.get("family_a") or strategy_families.get(strat_a) or "").strip().lower()
                    fam_b = str(item.get("family_b") or strategy_families.get(strat_b) or "").strip().lower()
                    if fam_a:
                        pair_entry["family_a"] = fam_a
                    if fam_b:
                        pair_entry["family_b"] = fam_b
                    asset = str(item.get("asset") or "").strip().upper()
                    direction = str(item.get("direction") or "").strip().lower()
                    if asset and direction in {"long", "short"}:
                        pair_entry["asset"] = asset
                        pair_entry["direction"] = direction
                    pairs.append(pair_entry)
                feedback["overlap_pairs"] = pairs

    has_actionable_decay = any(
        entry.get("live_count", 0) >= MIN_LIVE_DECAY_COUNT and entry.get("decay_bps") is not None
        for entry in feedback["family_decay"].values()
    )
    has_lag_note = any(
        reason == "take_profit"
        or (
            entry.get("count", 0) >= 3
            and (
                entry.get("median_exit_lag_bps")
                if entry.get("median_exit_lag_bps") is not None
                else entry.get("mean_exit_lag_bps")
            ) >= 5.0
        )
        for reason, entry in feedback["close_reason_stats"].items()
        if entry.get("median_exit_lag_bps") is not None or entry.get("mean_exit_lag_bps") is not None
    )
    feedback["has_signal"] = bool(
        feedback["exhausted_families"]
        or has_actionable_decay
        or feedback["overlap_pairs"]
        or has_lag_note
    )
    return feedback


def _mechanism_families(key: str) -> tuple[str, ...]:
    if key in QUESTION_FAMILIES:
        return QUESTION_FAMILIES[key]
    for event, families in _PROBE_EVENT_FAMILIES.items():
        if key.startswith(f"{event}_"):
            return families
    return ()


def _compile_feedback_penalties(feedback: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(feedback, Mapping):
        return None
    exhausted_raw = {
        str(f).strip().lower() for f in (feedback.get("exhausted_families") or ()) if str(f or "").strip()
    }
    exhausted_canon = {_canonical_family(f) for f in exhausted_raw if _canonical_family(f)}

    worst_decay_by_raw: dict[str, float] = {}
    worst_decay_by_canon: dict[str, float] = {}
    raw_decay = feedback.get("family_decay")
    if isinstance(raw_decay, Mapping):
        for family, stats in raw_decay.items():
            if not isinstance(stats, Mapping):
                continue
            fam = str(family or "").strip().lower()
            if not fam:
                continue
            live_count = _safe_nonneg_int(stats.get("live_count", stats.get("count")))
            decay_bps = _safe_finite_float(stats.get("decay_bps"))
            if live_count < MIN_LIVE_DECAY_COUNT or decay_bps is None or decay_bps >= 0:
                continue
            prev = worst_decay_by_raw.get(fam)
            if prev is None or decay_bps < prev:
                worst_decay_by_raw[fam] = decay_bps
            canon = _canonical_family(fam)
            if canon:
                prev_c = worst_decay_by_canon.get(canon)
                if prev_c is None or decay_bps < prev_c:
                    worst_decay_by_canon[canon] = decay_bps

    overlap_hits: Counter[str] = Counter()
    raw_pairs = feedback.get("overlap_pairs")
    if isinstance(raw_pairs, Sequence) and not isinstance(raw_pairs, (str, bytes)):
        for item in raw_pairs:
            if not isinstance(item, Mapping):
                continue
            co_entries = _safe_nonneg_int(item.get("co_entries"))
            jaccard = _safe_finite_float(item.get("jaccard_overlap"))
            if co_entries < 2:
                continue
            if jaccard is not None and jaccard < 0.3 and co_entries < 3:
                continue
            seen_in_pair: set[str] = set()
            for field in ("family_a", "family_b"):
                fam = _canonical_family(item.get(field))
                if fam and fam not in seen_in_pair:
                    overlap_hits[fam] += 1
                    seen_in_pair.add(fam)

    if not exhausted_raw and not worst_decay_by_raw and not overlap_hits:
        return None
    return {
        "exhausted_raw": exhausted_raw,
        "exhausted_canon": exhausted_canon,
        "decay_raw": worst_decay_by_raw,
        "decay_canon": worst_decay_by_canon,
        "overlap_hits": overlap_hits,
    }


def _feedback_penalty(key: str, compiled: Mapping[str, Any] | None) -> int:
    if compiled is None:
        return 0
    key_lower = key.strip().lower()
    key_canon = _canonical_family(key_lower)
    mapped = _mechanism_families(key)
    mapped_canon = {_canonical_family(f) for f in mapped if _canonical_family(f)}
    all_canon = mapped_canon | ({key_canon} if key_canon else set())

    exhausted_penalty = 0
    if key_lower in compiled["exhausted_raw"] or key_canon in compiled["exhausted_canon"]:
        exhausted_penalty = EXHAUSTED_FAMILY_PENALTY
    elif mapped_canon:
        hits = len(mapped_canon & compiled["exhausted_canon"])
        if hits == len(mapped_canon):
            exhausted_penalty = EXHAUSTED_FAMILY_PENALTY
        elif hits > 0:
            exhausted_penalty = 1

    worst_decay: float | None = None
    for candidate in (compiled["decay_raw"].get(key_lower), *(compiled["decay_canon"].get(c) for c in all_canon)):
        if candidate is not None and (worst_decay is None or candidate < worst_decay):
            worst_decay = candidate
    decay_penalty = 0
    if worst_decay is not None and worst_decay < 0:
        decay_penalty = min(MAX_DECAY_PENALTY, max(1, math.ceil(abs(worst_decay) / 25.0)))

    overlap_count = sum(int(compiled["overlap_hits"].get(c, 0)) for c in all_canon)
    overlap_penalty = min(MAX_OVERLAP_PENALTY, overlap_count)

    return min(MAX_FEEDBACK_PENALTY, exhausted_penalty + decay_penalty + overlap_penalty)


# Only the open-ended, internal questions use this shortlist. Predeclared
# panel challenges have their own matched evidence and sealed replay protocol.
QUESTION_INPUTS = {
    "risk_transfer": {"long_liq_usd"},
    "costly_urgency": {"taker_buy_sell_ratio"},
    "crowded_carry": {"funding_rate"},
    "funding_basis_divergence": {"funding_rate", "basis"},
    "btc_relative_regime": {"btc_close"},
}


def assign_questions(
    slots: Sequence[tuple[int, str | None]], *,
    probes: Sequence[Probe], end: str, fee_bps: float, slippage_bps: float,
    recent: Sequence[tuple[str, str, str]], outcomes: Mapping[str, Mapping[str, int]],
    feedback: Mapping[str, Any] | None = None,
    available_inputs: Mapping[int, set[str]] | None = None,
) -> dict[int, Assignment]:
    """Give at most half the recent internal tasks a screen-derived question.

    Use once-per-market evidence and confirmed paper outcomes as constraints,
    never reward a lucky close or promote a rule by historical P&L. When
    history is sparse or mixed, keep research open. When ``feedback`` carries
    active live-attribution or holdout-budget signals, apply bounded penalties
    while keeping at least ``max(1, ceil(len(slots) * 0.3))`` unbiased
    exploration slots whenever ``len(slots) >= 2``.
    """
    used = set(recent)
    visits = Counter(key for _, key, _ in recent)
    market_visits = Counter((symbol, key) for symbol, key, _ in recent)
    challenges = sum(bool(cutoff) for _, _, cutoff in recent)
    allowance = max(0, (len(recent) + len(slots)) // 2 - challenges)
    compiled_feedback = _compile_feedback_penalties(feedback)
    has_bias = compiled_feedback is not None and (
        any(_feedback_penalty(k, compiled_feedback) > 0 for k in QUESTIONS)
        or any(_feedback_penalty(p.mechanism_id, compiled_feedback) > 0 for p in probes)
    )
    explore_floor = max(1, math.ceil(len(slots) * EXPLORATION_FLOOR_SHARE)) if (has_bias and len(slots) >= 2) else 0
    allocated: dict[int, Assignment] = {}
    assigned: set[str] = set()

    def priority(key: str, symbol: str, *, use_feedback: bool = False) -> tuple[int, int, int, int]:
        stats = outcomes.get(key, {})
        # Treat contradictory and unverified outcomes as unknown. Never set
        # a permanent ban. Less studied questions still receive a turn.
        loss_balance = max(0, stats.get("losses", 0) - stats.get("survivors", 0))
        penalty = _feedback_penalty(key, compiled_feedback) if use_feedback else 0
        return (int(key in assigned), market_visits[symbol, key] + penalty, visits[key] + loss_balance + penalty,
                stats.get("measured", 0))

    for slot_index, (ordinal, market) in enumerate(slots):
        symbol = market or ""
        is_floor_slot = has_bias and slot_index >= len(slots) - explore_floor
        use_feedback = has_bias and not is_floor_slot
        eligible = [
            p for p in probes
            if end and symbol in p.replicated_on and p.mechanism_id not in assigned
            and (symbol, p.mechanism_id, end) not in used
            and outcomes.get(p.mechanism_id, {}).get("losses", 0)
            <= outcomes.get(p.mechanism_id, {}).get("survivors", 0)
        ]
        if eligible and allowance:
            # Rank on the earlier period only. Replication can veto, never rerank.
            choice = min(
                eligible,
                key=lambda p: (priority(p.mechanism_id, symbol, use_feedback=use_feedback), -p.fit.score, p.mechanism_id),
            )
            key = choice.mechanism_id
            assignment = _challenge(choice, end, fee_bps, slippage_bps)
            if is_floor_slot:
                assignment.record["exploration_floor"] = True
            allocated[ordinal] = assignment
            allowance -= 1
        else:
            choices = [
                k
                for k in QUESTIONS
                if available_inputs is None
                or QUESTION_INPUTS.get(k, set()) <= available_inputs.get(ordinal, set())
            ]
            key = min(choices, key=lambda k: priority(k, symbol, use_feedback=use_feedback))
            design = tuple(DESIGNS)[(market_visits[symbol, key] + tuple(QUESTIONS).index(key)) % len(DESIGNS)]
            record: dict[str, Any] = {
                "version": VERSION, "kind": "explore", "mechanism_id": key, "design": design, "trials": 0,
            }
            if is_floor_slot:
                record["exploration_floor"] = True
            allocated[ordinal] = Assignment(
                f"Develop an original mechanism around this question. {QUESTIONS[key]} {DESIGNS[design]} "
                "Use only locally observable inputs. If the exact idea already exists, find a distinct explanation "
                "for the same observation and a test that distinguishes them.",
                record,
            )
        visits[key] += 1
        market_visits[symbol, key] += 1
        assigned.add(key)
    return allocated
