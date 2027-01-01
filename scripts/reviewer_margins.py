"""Present signed differences and units alongside the unabridged blinded measurements."""

from __future__ import annotations

from decimal import Decimal
import json

from scripts.skeptic_prompt import question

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
_SETTING = """A,B are primary. C,D are confirmation. Use the final table. Apply in this order:
1. Any pair below minimum valid count -> inconclusive EVEN IF limits were breached.
Flag matched_pairs:ABCD plus throughput:AB for too few in A or B, confirmation:CD
for too few in C or D. Both groups can be missing. Unexercised settings are inconclusive.
2. Otherwise ANY limit breached or either gain margin below 0 -> contradicted.
3. Otherwise supported_in_scope.
Always flag limit breaches (cost:ABCD, failures:ABCD, duplicates:ABCD, scan_delay:ABCD).
A measured gain below target is a valid negative and never itself adds a flag.
equal_volume:ABCD requires equal valid counts and positive rate change in ALL four pairs.
near_limit:ABCD requires worst scan delay between 90% and 100% inclusive of limit."""


def _difference(a: float, b: float, multiplier: int = 1) -> str:
    return format((Decimal(str(a)) - Decimal(str(b))) * multiplier, "+f")


def messages(packet: dict, labels: bool) -> list[dict]:
    # Keep the exact projection shared by both arms, including raw inputs and
    # cited diagnostics. Only the optional status column differs between arms.
    raw = question(packet, labels=labels).split("<|im_start|>user\n")[1].splitlines()[0]
    data = json.loads(raw)
    measurements = data["evidence"]
    checks = {row[0]: row[1] for row in data["checks_name_value_threshold_optional_status"]}
    strategy = packet["subject"] == "strategy"
    if strategy:
        def net(alias: str, period: str) -> float:
            return measurements[alias][period]["net_pct"]

        table = {
            "later_A_bp": _difference(net("A", "later"), 0, 100),
            "later_B_bp": _difference(net("B", "later"), 0, 100),
            "early_spread_A_minus_B_bp": _difference(net("A", "early"), net("B", "early"), 100),
            "later_spread_A_minus_B_bp": _difference(net("A", "later"), net("B", "later"), 100),
            "stressed_spread_C_minus_D_bp": _difference(net("C", "later"), net("D", "later"), 100),
            "residual_excluding_best_week_pct": checks["concentration:AB"],
            "minimum_observed_closes": checks["sample:AB"],
            "first_affected_bar_ABCD": [row.get("first_affected_bar") for row in measurements.values()],
        }
    else:
        cap = data["conditions"]["limits"]["max_scan_p95_ms"]
        pairs = [(row["baseline"], row["variant"]) for row in packet["evidence"]]
        table = {
            "valid_counts_baseline_variant_ABCD": [[b["valid"], v["valid"]] for b, v in pairs],
            "rate_changes_per_hour_ABCD": [_difference(v["valid_per_hour"], b["valid_per_hour"]) for b, v in pairs],
            "gain_margins_vs_minimum_pp_AB_CD": [
                _difference(checks[key], data["minimum_gain"]) for key in ("throughput:AB", "confirmation:CD")
            ],
            "worst_scan_delay_percent_of_limit": checks["scan_delay:ABCD"] * 100 / cap,
            "maximum_observed_failures": checks["failures:ABCD"],
            "maximum_observed_duplicates": checks["duplicates:ABCD"],
            "maximum_observed_cost": checks["cost:ABCD"],
        }
    data["signed_measurements"] = table
    return [
        {"role": "system", "content": _COMMON + (_STRATEGY if strategy else _SETTING)},
        {"role": "user", "content": json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":"))},
    ]
