from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from forven import probation, probation_rules
from forven.db import get_db, kv_get, kv_read_scope
from forven.strategies.execution_contract import parameter_identity
from forven.transition_evidence import evidence_timestamp, result_object


log = logging.getLogger(__name__)
DEFAULT_RECENT_LIMIT = 80
DEFAULT_SATURATION_THRESHOLD = 0.35
DEFAULT_HARD_SATURATION_THRESHOLD = 0.55
DEFAULT_OUTCOME_WINDOW_DAYS = 90
_MAX_CANDIDATES = 5000
_MAX_CLOSES_PER_STAY = 2048
_MEASURED = {"survivors", "losses", "mixed"}
_OUTCOME_KEYS = ("attempts", "measured", "survivors", "losses", "mixed",
                 "pending", "insufficient", "unverified", "untestable")

FAMILY_LABELS = {
    "rsi": "RSI / oscillator momentum",
    "stochastic": "stochastic oscillator",
    "williams_r": "Williams %R oscillator",
    "macd": "MACD momentum",
    "ema": "EMA trend",
    "bollinger": "Bollinger / band mean reversion",
    "donchian": "Donchian breakout",
    "keltner": "Keltner channel",
    "vwap": "VWAP execution/mean reversion",
    "supertrend": "Supertrend",
    "adx": "ADX trend strength",
    "orb": "opening range breakout",
    "funding": "funding/carry",
    "volume": "volume/order-flow",
    "cross_asset": "cross-asset/relative value",
    "other": "other",
}

FAMILY_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("rsi", ("rsi", "connors")),
    ("stochastic", ("stochastic", "stoch", "kdj")),
    ("williams_r", ("williams_r", "williams-r", "williams %r", "williams")),
    ("macd", ("macd", "ppo", "trix")),
    ("ema", ("ema", "dema", "tema", "moving_average", "moving average")),
    ("bollinger", ("bollinger", "bb_", "band_reversion", "mean_reversion", "zscore")),
    ("donchian", ("donchian",)),
    ("keltner", ("keltner",)),
    ("vwap", ("vwap",)),
    ("supertrend", ("supertrend",)),
    ("adx", ("adx", "aroon")),
    ("orb", ("orb", "opening_range", "opening range")),
    ("funding", ("funding", "basis", "carry", "perp")),
    ("volume", ("volume", "obv", "mfi", "chaikin", "adl", "taker", "liquidation")),
    ("cross_asset", ("cross_asset", "cross-asset", "dominance", "relative_value", "relative value", "rotation")),
)

def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """Compile a family pattern with token boundaries at its alphanumeric edges.

    Bare substring matching classified any text containing "pe-rsi-stence",
    "reve-rsi-on" or "dive-rsi-fied" as the rsi family (checked FIRST, so it
    swallowed other families' hypotheses — 80% of the rsi graveyard was such
    false positives). Normalization maps punctuation to "_", so "_", space, "-"
    and "%" all count as separators: "rsi_period"/"RSI(14)" still match, while
    "persistence" no longer does. Edge-only anchoring keeps prefix patterns like
    "bb_" matching "bb_width".
    """
    prefix = r"(?<![a-z0-9])" if re.match(r"[a-z0-9]", pattern) else ""
    suffix = r"(?![a-z0-9])" if re.search(r"[a-z0-9]$", pattern) else ""
    return re.compile(prefix + re.escape(pattern) + suffix)


_FAMILY_PATTERN_REGEXES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = tuple(
    (family, tuple(_pattern_regex(p) for p in patterns)) for family, patterns in FAMILY_PATTERNS
)


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _flatten_payload(value: Any) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str, sort_keys=True)
    except Exception:
        return str(value)


def infer_strategy_family(*values: Any) -> str:
    text = " ".join(_flatten_payload(value) for value in values)
    normalized = re.sub(r"[^a-z0-9_% -]+", "_", text.lower())
    for family, regexes in _FAMILY_PATTERN_REGEXES:
        if any(rx.search(normalized) for rx in regexes):
            return family
    return "other"


def _row_family(row: sqlite3.Row) -> str:
    # Strategy identity precedes editable prose. Results and notes frequently
    # mention other indicators, and change after the candidate was registered.
    family = infer_strategy_family(row["type"], row["runtime_type"])
    return infer_strategy_family(row["name"]) if family == "other" else family


def recent_strategy_family_counts(limit: int = DEFAULT_RECENT_LIMIT) -> dict[str, Any]:
    normalized_limit = max(1, min(int(limit or DEFAULT_RECENT_LIMIT), 500))
    try:
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT name, type, runtime_type
                FROM strategies
                ORDER BY datetime(created_at) DESC, id DESC
                LIMIT ?
                """,
                (normalized_limit,),
            ).fetchall()
    except Exception:
        return {"total": 0, "counts": {}, "shares": {}, "top_family": None}

    counts = Counter(_row_family(row) for row in rows)
    total = sum(counts.values())
    shares = {family: count / total for family, count in counts.items()} if total else {}
    top_family = counts.most_common(1)[0][0] if counts else None
    return {
        "total": total,
        "counts": dict(counts),
        "shares": shares,
        "top_family": top_family,
    }


def saturated_strategy_families(
    *,
    limit: int = DEFAULT_RECENT_LIMIT,
    threshold: float = DEFAULT_SATURATION_THRESHOLD,
) -> list[dict[str, Any]]:
    stats = recent_strategy_family_counts(limit=limit)
    total = int(stats.get("total") or 0)
    if total <= 0:
        return []
    counts = stats.get("counts") if isinstance(stats.get("counts"), dict) else {}
    shares = stats.get("shares") if isinstance(stats.get("shares"), dict) else {}
    saturated: list[dict[str, Any]] = []
    for family, count in counts.items():
        share = float(shares.get(family) or 0.0)
        if share >= threshold:
            saturated.append(
                {
                    "family": family,
                    "label": FAMILY_LABELS.get(family, family.replace("_", " ")),
                    "count": int(count),
                    "share": share,
                    "total": total,
                    "severity": "hard" if share >= DEFAULT_HARD_SATURATION_THRESHOLD else "soft",
                }
            )
    saturated.sort(key=lambda item: (item["share"], item["count"]), reverse=True)
    return saturated


def _cohort(
    conn: sqlite3.Connection, since: datetime, now: datetime, *, by_mechanism: bool,
) -> list[sqlite3.Row]:
    """Recent registrations plus active and recently exited stays, including retirees."""
    # Registration records the task display ID, including second and later
    # variants that agent_tasks.strategy_id (the first registration) misses.
    assignments = """
        JOIN (
            SELECT display_id, json_extract(input_data, '$.discovery.mechanism_id') AS mechanism
            FROM agent_tasks
            WHERE type='generate_strategies' AND display_id IN (SELECT origin_task_id FROM candidates)
              AND CASE WHEN json_valid(input_data) THEN
                json_extract(input_data, '$.origin_mode') = 'autonomous_creation'
                AND COALESCE(json_extract(input_data, '$.outside_idea'), 0) = 0
                AND json_type(input_data, '$.discovery.mechanism_id') = 'text'
            END
            GROUP BY display_id HAVING COUNT(*) = 1
        ) assignments ON assignments.display_id = s.origin_task_id
    """ if by_mechanism else ""
    return conn.execute(
        f"""
        WITH exits AS (
            SELECT DISTINCT strategy_id FROM strategy_events
            WHERE from_state IN ('paper','paper_trading') AND to_state NOT IN ('paper','paper_trading')
              AND datetime(created_at) BETWEEN datetime(:since) AND datetime(:now)
        ), candidates AS (
            SELECT id, name, type, runtime_type, symbol, timeframe, params, stage, stage_changed_at,
                   status_reason, hypothesis_id, origin_task_id
            FROM strategies LEFT JOIN exits ON exits.strategy_id = strategies.id
            WHERE datetime(created_at) BETWEEN datetime(:since) AND datetime(:now)
               OR stage IN ('paper', 'paper_trading') OR exits.strategy_id IS NOT NULL
            -- New registrations must not push prior forward outcomes out of the bounded sample.
            ORDER BY (stage IN ('paper','paper_trading') OR exits.strategy_id IS NOT NULL) DESC,
                     datetime(COALESCE(stage_changed_at, created_at)) DESC, id DESC
            LIMIT :cap
        )
        SELECT s.*, {"assignments.mechanism," if by_mechanism else ""} h.derived_from_hypothesis_id,
               a.created_at AS admitted, a.details_json, x.created_at AS exited
        FROM candidates s
        {assignments}
        LEFT JOIN hypotheses h ON h.id = s.hypothesis_id
        LEFT JOIN strategy_events a ON a.id = (
            SELECT id FROM strategy_events WHERE strategy_id = s.id
              AND to_state IN ('paper','paper_trading') AND from_state NOT IN ('paper','paper_trading')
            ORDER BY id DESC LIMIT 1
        )
        LEFT JOIN strategy_events x ON x.id = (
            SELECT id FROM strategy_events WHERE strategy_id = s.id AND id > a.id
              AND from_state IN ('paper','paper_trading') AND to_state NOT IN ('paper','paper_trading')
            ORDER BY id LIMIT 1
        )
        """,
        {"since": since.isoformat(), "now": now.isoformat(), "cap": _MAX_CANDIDATES},
    ).fetchall()


def _paper_outcome(
    conn: sqlite3.Connection, row: sqlite3.Row, contract: dict[str, Any],
    since: datetime, now: datetime, minimum: int,
) -> str:
    """Count only home-market net equity returns from one verified paper stay."""
    if _normalize_text(row["status_reason"]).lower().startswith("untestable:"):
        return "untestable"
    active = row["stage"] in {"paper", "paper_trading"}
    start = evidence_timestamp(row["admitted"])
    end = evidence_timestamp(row["exited"])
    if not start:
        return "unverified" if active or row["stage"] in {"archived", "rejected"} else "pending"
    if (not all(isinstance(contract.get(k), str) and contract[k].strip()
                for k in ("asset", "timeframe", "runtime_type", "result_id"))
            or contract.get("trade_mode") not in ("both", "long_only", "short_only")):
        return "unverified"
    if active:
        symbol = _normalize_text(row["symbol"]).upper().replace("-", "/").split("/")[0]
        if (row["exited"] or start != evidence_timestamp(row["stage_changed_at"])
                or symbol != contract.get("asset") or row["timeframe"] != contract.get("timeframe")
                or (row["runtime_type"] or row["type"]) != contract.get("runtime_type")):
            return "unverified"
        if "params_hash" in contract:
            params = result_object(row["params"])
            try:
                if params is None or parameter_identity(contract["runtime_type"], params) != contract["params_hash"]:
                    return "unverified"
            except (ValueError, TypeError, OverflowError):
                return "unverified"
        end = now
    if not end or end > now or end < start or end < since:
        return "unverified"

    # Both ID indexes support this lookup. Scanner kernel rows have NULL source.
    # Supply only actual net returns to the shared matcher, with no gross fallback.
    rows = conn.execute(
        """
        SELECT id, asset, direction, timeframe, opened_at, closed_at, signal_data,
               net_pnl_pct, NULL AS pnl_pct, entry_price, exit_price, fill_entry_price, fill_exit_price
        FROM trades WHERE (strategy_id = :id OR strategy = :id)
          AND COALESCE(NULLIF(strategy_id, ''), strategy) = :id AND +status = 'CLOSED'
          AND execution_type = 'paper' AND COALESCE(source, 'paper') = 'paper'
          AND UPPER(asset) = :coin AND (datetime(closed_at) >= datetime(:since) OR datetime(closed_at) IS NULL)
        LIMIT :cap
        """,
        {"id": row["id"], "coin": contract["asset"], "since": since.isoformat(), "cap": _MAX_CLOSES_PER_STAY + 1},
    ).fetchall()
    if len(rows) > _MAX_CLOSES_PER_STAY:
        return "unverified"  # A truncated sample could reverse the sign.
    rows = [t for t in rows if since <= (evidence_timestamp(t["closed_at"]) or since) <= end]
    sample = probation._paper_sample(rows, row["admitted"], contract)
    if sample["unresolved"] or (rows and not sample["rows"]):
        return "unverified"
    if not sample["rows"]:
        return "pending"
    if len(sample["rows"]) < minimum:
        return "insufficient"
    net = sample["return_pct"]
    if net is None:
        return "unverified"
    return "survivors" if net > 0 else "losses" if net < 0 else "mixed"


def _rule_design(spec: dict) -> str:
    """Identify the signal logic, ignoring names, display data and numeric tuning.

    The source file for every declarative rule is the same interpreter. Its
    actual logic is in the admission snapshot. Normalize operand aliases and
    unordered groups so cosmetic variants cannot create independent votes.
    """
    from forven.strategies.builtin.rule_engine import validate_rule_spec
    from forven.strategies.indicators import REGISTRY

    if validate_rule_spec(spec):
        raise ValueError("Incomplete rule definition")
    outputs: dict[str, tuple[str, tuple[float, ...]]] = {}
    for ind in spec.get("indicators") or []:
        kind = ind["kind"].lower()
        definition = REGISTRY[kind]
        settings = tuple(definition.resolve_params(ind.get("params")).values())
        for pos, name in enumerate(definition.outputs(ind["id"].strip())):
            outputs[name] = (f"{kind}:{pos}", settings)

    def operand(value: object) -> tuple[str, tuple[float, ...]]:
        if isinstance(value, dict):
            if "param" in value or "const" in value:
                return "number", ()
            value = value.get("indicator") or value.get("series")
        name = str(value).strip()
        if name in outputs:
            return outputs[name]
        try:
            float(name)
        except ValueError:
            return name, ()
        return "number", ()

    reverse = {"<": ">", ">": "<", "<=": ">=", ">=": "<=",
               "crosses_above": "crosses_below", "crosses_below": "crosses_above"}

    def group(tree: dict | None) -> tuple:
        if not tree or not tree.get("conditions"):
            return ()
        logic = "or" if str(tree.get("logic")).strip().lower() == "or" else "and"
        terms = set()
        for term in tree["conditions"]:
            if "conditions" in term:
                child = group(term)
                if child and child[0] == logic:
                    terms.update(child[1])
                else:
                    terms.add(child)
                continue
            left, right, op = operand(term["left"]), operand(term["right"]), term["op"].strip()
            # Settings only break ties between indicators of the same kind.
            # Keep fast-over-slow distinct from slow-over-fast across sweeps.
            if left > right:
                left, right, op = right, left, reverse.get(op, op)
            terms.add(("test", left[0], op, right[0]))
        return next(iter(terms)) if len(terms) == 1 else (logic, tuple(sorted(terms)))

    tree = [(side, group(spec["entry_" + side]), group(spec.get("exit_" + side)))
            for side in ("long", "short") if (spec.get("entry_" + side) or {}).get("conditions")]
    return hashlib.sha256(json.dumps(tree, separators=(",", ":")).encode()).hexdigest()


def _code_key(contract: dict) -> str | None:
    if contract.get("runtime_type") == "rule_engine":
        try:
            return "rule:" + _rule_design(contract["params"]["spec"])
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
            # Never split legacy or malformed admissions using today's editable rules.
            pass
    identity = result_object(contract.get("execution_identity")) or {}
    return identity.get("source_sha256")


def _outcome_stats(days: int, *, by_mechanism: bool) -> dict[str, dict[str, int]]:
    """Only measured ideas enter forward comparisons.

    A hypothesis, its refinements, co-registered variants and identical code
    or declarative designs share one vote. Conflicting signs are mixed.
    The historical promotion snapshot survives retirement and later code edits.
    No backtest performance, held-back results or current strategy notes enter.
    """
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=max(1, min(3650, abs(int(days)))))
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    aliases: dict[tuple[str, str], str] = {}

    def root(family: str, key: str) -> str:
        while (family, key) in aliases:
            key = aliases[family, key]
        return key

    try:
        with get_db() as conn, kv_read_scope(connection=conn):
            settings = probation_rules.settings(kv_get("forven:pipeline_thresholds"))
            minimum = max(2, int(settings["confirm_trades"]))
            for row in _cohort(conn, since, now, by_mechanism=by_mechanism):
                family = row["mechanism"] if by_mechanism else _row_family(row)
                if by_mechanism and not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", family):
                    continue
                details = result_object(row["details_json"]) or {}
                evidence = result_object(details.get("execution_validation")) or {}
                contract = result_object(evidence.get("contract")) or {}
                if evidence.get("verified") is True and evidence.get("scope") != "paper_only":
                    contract["result_id"] = evidence.get("result_id")
                else:
                    contract = {}
                keys = [f"{kind}:{value}" for kind, value in (
                    ("idea", row["derived_from_hypothesis_id"]), ("idea", row["hypothesis_id"]),
                    ("task", row["origin_task_id"]), ("code", _code_key(contract)),
                ) if value]
                if not keys:
                    keys = [f"runtime:{row['runtime_type'] or row['type'] or row['id']}"]
                primary = root(family, keys[0])
                for key in keys[1:]:
                    linked = root(family, key)
                    if linked != primary:
                        aliases[family, linked] = primary
                        groups[family, primary].update(groups.pop((family, linked), ()))
                groups[family, primary].add(_paper_outcome(conn, row, contract, since, now, minimum))
    except (sqlite3.Error, ValueError, TypeError, RuntimeError):
        log.warning("Discovery feedback unavailable", exc_info=True)
        return {}

    stats: dict[str, dict[str, int]] = {}
    for (family, _), outcomes in groups.items():
        entry = stats.setdefault(family, dict.fromkeys(_OUTCOME_KEYS, 0))
        measured = outcomes & _MEASURED
        if measured:
            outcome = next(iter(measured)) if len(measured) == 1 else "mixed"
            entry["measured"] += 1
        else:
            outcome = next(k for k in ("insufficient", "unverified", "pending", "untestable") if k in outcomes)
        entry["attempts"] += int(outcome != "untestable")
        entry[outcome] += 1
    return stats


def family_outcome_stats(days: int = DEFAULT_OUTCOME_WINDOW_DAYS) -> dict[str, dict[str, int]]:
    """Counts by inferred family. Use measured, not registrations, as the return denominator."""
    return _outcome_stats(days, by_mechanism=False)


def mechanism_outcome_stats(days: int = DEFAULT_OUTCOME_WINDOW_DAYS) -> dict[str, dict[str, int]]:
    """Same counts by the assigned internal discovery task's mechanism ID."""
    return _outcome_stats(days, by_mechanism=True)


def render_strategy_diversity_guard(
    *,
    task_description: str = "",
    limit: int = DEFAULT_RECENT_LIMIT,
    threshold: float = DEFAULT_SATURATION_THRESHOLD,
    outcome_window_days: int = DEFAULT_OUTCOME_WINDOW_DAYS,
) -> str:
    saturated = saturated_strategy_families(limit=limit, threshold=threshold)
    outcomes = family_outcome_stats(days=outcome_window_days)
    if not saturated and not outcomes:
        return ""
    lines = ["# STRATEGY DIVERSITY GUARD"]
    if saturated:
        lines.append("Prefer families outside the saturated set when choosing a new mechanism.")
        for item in saturated[:4]:
            pct = round(float(item["share"]) * 100)
            lines.append(f"- {item['label']}: {item['count']}/{item['total']} recent registrations ({pct}%).")
    if outcomes:
        lines.append(
            f"Matched paper closes over {int(outcome_window_days)} days, grouped by idea. "
            "Positive and negative refer to compounded net returns. Mixed includes flat results "
            "and conflicting variants. Small samples are uncertain. Missing evidence is not a loss."
        )
        for family, counts in sorted(outcomes.items(), key=lambda item: (-item[1]["measured"], item[0]))[:8]:
            lines.append(
                f"- {FAMILY_LABELS[family]}: {counts['measured']} measured "
                f"({counts['survivors']} positive, {counts['losses']} negative, {counts['mixed']} mixed), "
                f"{counts['pending']} pending, {counts['insufficient']} insufficient, "
                f"{counts['unverified']} unverified, {counts['untestable']} untestable."
            )
    return "\n".join(lines)


# Unknown or operational codes lack affirmative evidence of a measured failure.
_MEASURED_GATE_FAILURES = frozenset({
    "source_divergence_reject", "overfit_reject", "s00552_reject", "s00152_reject", "sharpe_reject",
    "drawdown_reject", "return_reject", "win_rate_reject", "profit_factor_reject", "robustness_reject",
    "wfa_reject", "wfa_degradation", "monte_carlo_reject", "baseline_hurdle_reject", "live_evidence_fail",
})


def _taxonomy_token(value: Any, default: str) -> str:
    token = _normalize_text(value).lower()
    return token if re.fullmatch(r"[a-z][a-z0-9_]{0,47}", token) else default


def render_failure_taxonomy(*, days: int = 30, limit: int = 8) -> str:
    """Separate measured screening failures from evidence or operational gaps."""
    from forven.db import query_failure_taxonomy

    rows = query_failure_taxonomy(days=days, summary_limit=max(1, min(limit, 24)))
    if not rows:
        return ""
    lines = [f"# FAILURE TAXONOMY (last {int(days)}d)"]
    for measured, title in (
        (True, "Measured gate failures. Address the failure mode when revisiting a mechanism."),
        (False, "Evidence gaps, operational constraints or unclassified checks. No inference about edge."),
    ):
        items = []
        for row in rows:
            reason = _taxonomy_token(row.get("reason_code"), "unspecified")
            if (reason in _MEASURED_GATE_FAILURES) != measured:
                continue
            gate = _taxonomy_token(row.get("gate"), "unknown")
            strategy_type = _taxonomy_token(row.get("strategy_type"), "unknown family")
            regime = _taxonomy_token(row.get("regime_context"), "any regime")
            items.append(f"- {strategy_type} @ {gate}: {reason} ×{row['count']} ({regime})")
        if items:
            lines.extend([title, *items])
    return "\n".join(lines)


def filter_recall_records_for_diversity(records: Iterable[dict[str, Any]], *, max_family_share: float = 0.4) -> list[dict[str, Any]]:
    """Limit overrepresented families in retrieved examples.

    This is intentionally generic: callers can pass Chroma flattened records and
    get back a list where no family dominates the examples shown to an agent.
    """
    output: list[dict[str, Any]] = []
    family_counts: Counter[str] = Counter()
    for record in records:
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        family = infer_strategy_family(record.get("document"), metadata)
        projected_total = len(output) + 1
        projected_share = (family_counts[family] + 1) / projected_total
        if projected_total > 3 and projected_share > max_family_share:
            continue
        output.append(record)
        family_counts[family] += 1
    return output
