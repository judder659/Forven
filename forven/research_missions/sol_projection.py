"""Panel 07 strategy projection for a simulated BTC/USDT 4h comparison.

Only the inputs to the backtest may be local. The predeclared study uses
simulated fills. Never forward the local feed, any live record, IDs or prose
from the operator, research agents or raw receipts. Reconstruct the packet,
including diagnostic labels, from a fixed definition and typed measurements.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
import re

from forven.research_missions import diagnostics, journal, skeptic_judgment
from forven.research_missions.models import Blocked

REFERENCES = "(ABCD|AB|CD|A|B|C|D)"
FLAGS = ("pairing|timing|breadth|sample|comparator|cost_stress|concentration|matched_pairs|"
         "effective_settings|throughput|confirmation|cost|failures|duplicates|scan_delay|rollback")
NOTES = "prior|relative_loss|reversal|equal_volume|near_limit"


def _items(choices: str, maximum: int) -> dict:
    return {"type": "array", "maxItems": maximum,
            "items": {"type": "string", "pattern": f"^({choices}):{REFERENCES}$"}}


FORMAT = {
    "type": "json_schema", "name": "blinded_review", "strict": True,
    "schema": {
        "type": "object", "additionalProperties": False, "required": ["outcome", "flags", "notes"],
        "properties": {
            "outcome": {"type": "string", "enum": ["supported_in_scope", "contradicted", "inconclusive", "untested"]},
            "flags": _items(FLAGS, 12), "notes": _items(NOTES, 5),
        },
    },
}


_COMMON = """Independently assess one synthetic comparison. Return outcome, flags and notes.
If status is present, flags must contain exactly the name:letters of every check marked
unavailable, concern or defect. Do not flag pass or not_applicable. If status is absent,
use the same rules below. Include every applicable flag even on an inadequate sample.
Never change an outcome because of notes. Use [] when empty. Only include a note with
positive proof. prior:ABCD requires prior_observations > 0.
"""
_STRATEGY = """A proposed and B control use normal costs. C and D use doubled costs.
Use the signed basis points in the final table. Follow the first applicable outcome rule:
1. Any non-null first_affected_bar in A through D -> untested. Flag timing:ABCD.
2. Fewer than the minimum later closed trades on A or B -> inconclusive. Flag sample:AB.
Marked open trades do not count. Include both flags if both problems apply.
3. Later spread > 0 -> supported_in_scope. Later spread <= 0 -> contradicted.
A positive later spread also requires concentration:AB if residual excluding the best
week <= 0, and cost_stress:ABCD if stressed spread <= 0. Neither alters the outcome.
Only normal returns can establish notes. For relative_loss:AB require later A < 0,
later B < 0 AND later spread > 0. For reversal:AB require early spread < 0 AND
later spread > 0. Zero never counts as negative."""


def _difference(a: float, b: float, multiplier: int = 1) -> str:
    return format((Decimal(str(a)) - Decimal(str(b))) * multiplier, "+f")


def _rebuild(packet: dict) -> tuple[dict, str]:
    from forven.research_missions import assessments, declarations, experiments, strategy_checks

    if (len(journal.encode(packet).encode()) > assessments.MAX_PACKET_BYTES
            or packet["subject"] != "strategy" or packet["source"] != "local"
            or not re.fullmatch("[0-9a-f]{64}", packet["data_digest"])
            or type(packet["attempts"]) is not int or packet["attempts"] < 1
            or type(packet["prior_observations"]) is not int or packet["prior_observations"] < 0):
        raise ValueError
    conditions = packet["conditions"]
    for field in ("fee_bps", "slippage_bps"):
        if type(conditions[field]) not in (int, float) or conditions[field] < 0:
            raise ValueError
    dates = []
    for field in ("start", "later_start", "end"):
        value = conditions[field]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T(?:00|04|08|12|16|20):00:00\+00:00)?", value):
            raise ValueError
        dates.append(datetime.fromisoformat(value))
    if not dates[0] < dates[1] <= dates[2]:
        raise ValueError
    plan = {
        **experiments._scope(), "source": "local", "data_digest": packet["data_digest"], "include_funding": True,
        "prior_evidence_ids": range(packet["prior_observations"]),
        **{k: conditions[k] for k in ("start", "later_start", "end", "fee_bps", "slippage_bps")},
    }
    plan["declaration"] = declarations.declare(plan)
    previews, ids = packet["evidence"], []
    for row, pair in zip(previews, experiments.run_order(), strict=True):
        if (row["scenario"], row["leg"]) != pair or not re.fullmatch("[0-9a-f]{32}", row["id"]):
            raise ValueError
        ids.append(row["id"])
        for field in ("early", "later"):
            if experiments._slice(row[field])["net_pct"] is None:
                raise ValueError
        strategy_checks.validate(row["facts"], row["later"], normal=pair[0] == "normal")
        strategy_checks.check_window(row, plan)
    report = {**experiments.classify(previews[0]["later"], previews[1]["later"]), "previews": previews}
    outcome = "untested" if any(p["facts"]["first_affected_bar"] for p in previews) else report["conclusion"]
    checks = diagnostics.evaluate(plan, report, ids)
    trusted = assessments._packet(plan, checks, packet["attempts"], previews, report)
    if journal.encode(packet) != journal.encode(trusted):
        raise ValueError
    return trusted, outcome


def _messages(packet: dict) -> list[dict]:
    """Preserve field order and signed margin units across a canonical SQLite round trip."""
    evidence = {}
    for alias, row in zip(skeptic_judgment.ALIASES, packet["evidence"], strict=True):
        facts = row["facts"]
        evidence[alias] = {
            "early": row["early"], "later": row["later"],
            **{k: facts[k] for k in ("first_affected_bar", "exit_week_pp", "prefixes") if k in facts},
        }
    checks = []
    for row in packet["diagnostics"]:
        ref = skeptic_judgment.references(packet, row["evidence_ids"])
        checks.append([f"{row['code']}:{ref}", row["value"], row["threshold"], row["status"]])
    values = {row[0]: row[1] for row in checks}

    def net(alias: str, part: str = "later") -> float:
        return evidence[alias][part]["net_pct"]

    body = {
        "claim": packet["claim"], "control": packet["control"], "attempts": packet["attempts"],
        "conditions": packet["conditions"], "prior_observations": packet["prior_observations"],
        "minimum_gain": packet["primary"]["minimum_gain"], "evidence": evidence,
        "checks_name_value_threshold_optional_status": checks,
        "normal_net_percent": {
            part: {"proposed_A": net("A", part), "control_B": net("B", part)} for part in ("early", "later")
        },
        "signed_measurements": {
            "later_A_bp": _difference(net("A"), 0, 100),
            "later_B_bp": _difference(net("B"), 0, 100),
            "early_spread_A_minus_B_bp": _difference(net("A", "early"), net("B", "early"), 100),
            "later_spread_A_minus_B_bp": _difference(net("A"), net("B"), 100),
            "stressed_spread_C_minus_D_bp": _difference(net("C"), net("D"), 100),
            "residual_excluding_best_week_pct": values["concentration:AB"],
            "minimum_observed_closes": values["sample:AB"],
            "first_affected_bar_ABCD": [row["first_affected_bar"] for row in evidence.values()],
        },
    }
    return [
        {"role": "system", "content": _COMMON + _STRATEGY},
        {"role": "user", "content": json.dumps(body, ensure_ascii=True, allow_nan=False, separators=(",", ":"))},
    ]


def project(packet: dict) -> tuple[list[dict], str]:
    """The expected outcome stays with the verifier and is never in a model request."""
    try:
        trusted, outcome = _rebuild(packet)
        return _messages(trusted), outcome
    except (AttributeError, KeyError, IndexError, ValueError, TypeError, RecursionError, OverflowError, OSError) as exc:
        raise Blocked("invalid_review", "The comparison is outside the measured reviewer scope.") from exc
