"""Fixed prompt and output structure for the two qualification arms."""

from __future__ import annotations

import json

from forven.research_missions import skeptic_judgment as judgment

# Grammar is constant across cases, subjects and arms. It deliberately admits
# incorrect combinations so an invented concern or citation will be counted.
GRAMMAR = r'''root ::= "{\"outcome\":\"" outcome "\",\"flags\":" flags ",\"notes\":" notes "}"
outcome ::= "supported_in_scope" | "contradicted" | "inconclusive" | "untested"
flags ::= "[]" | "[" flag ("," flag){0,11} "]"
notes ::= "[]" | "[" note ("," note){0,4} "]"
flag ::= "\"" ("pairing"|"timing"|"breadth"|"sample"|"comparator"|"cost_stress"|"concentration"|"matched_pairs"|"effective_settings"|"throughput"|"confirmation"|"cost"|"failures"|"duplicates"|"scan_delay"|"rollback") ":" refs "\""
note ::= "\"" ("prior"|"relative_loss"|"reversal"|"equal_volume"|"near_limit") ":" refs "\""
refs ::= "ABCD" | "AB" | "CD" | "A" | "B" | "C" | "D"
'''
_SYSTEM = """You are a blind evidence reviewer. Judge the scoped claim only. Return one JSON object.
outcome is supported_in_scope, contradicted, inconclusive for inadequate evidence, or untested for invalid execution.
flags lists every material check with defect, concern or unavailable, exactly once. Do not flag pass or not_applicable.
Use each check's exact name and cited letters, e.g. "sample:AB". An adequate negative is valid.
Default to "flags":[] and "notes":[] unless the numbers prove a listed condition.
Use a note only when ALL its conditions hold. Never change the verdict for notes.
Use "prior:ABCD" only when prior_observations is positive."""
_STRATEGY = """A and B are proposed and control at normal cost, C and D at doubled cost.
Flag timing when any first affected bar is present. Flag sample when either later normal count of closes is below minimum.
Flag both if both occur. A timing defect always makes the test untested. Otherwise insufficient sample makes it inconclusive.
Otherwise a strictly positive later A minus B supports the change, zero or negative contradicts.
For a positive difference flag cost_stress if C minus D is nonpositive and concentration if residual without best week is nonpositive.
Those concerns do not change the primary sign. comparator is availability, not a desirability test.
Include "relative_loss:AB" only if A and B BOTH have negative later returns AND A loses less.
Include "reversal:AB" only if proposed A strictly trails B early AND beats B later.
Example: an early win and a later win with positive returns and no prior observations means notes is []."""
_SETTING = """Four paired queues. Each needs enough valid results and an exercised change or the comparison is inconclusive.
For any queue below the valid minimum flag matched_pairs plus its group (throughput for A/B, confirmation for C/D).
A numeric gain for that group does not count with too few results. Always flag any breached limits as well.
For valid data, any breached cost, duplicate, failure or delay limit, or any throughput gain below minimum contradicts the claim.
Otherwise it is supported. Throughput and confirmation check whether gain was measurable. A measured miss alone is not a flag.
Notes: equal_volume:ABCD if every pair has equal counts of valid results and faster variant rates.
near_limit:ABCD if the worst scan delay is from 90% to 100% inclusive of the allowed maximum."""


def question(packet: dict, *, labels: bool) -> str:
    """Both arms see the same raw measurements and named, cited check values."""
    if packet["source"] != "synthetic" or packet["subject"] not in {"strategy", "setting"}:
        raise ValueError("The qualification accepts synthetic study records only.")
    strategy = packet["subject"] == "strategy"
    checks = []
    for row in packet["diagnostics"]:
        ref = judgment.references(packet, row["evidence_ids"])
        label = f"{row['code']}:{ref}"
        data = [label, row.get("value"), row.get("threshold")]
        if labels:
            data.append(row["status"])
        checks.append(data)
    measurements = {}
    fields = ["effective_limit", "attempts", "valid", "valid_rejections", "elapsed_min", "valid_per_hour",
              "cost_per_valid_microusd", "failures", "duplicates", "scan_p95_ms", "peak_in_flight",
              "peak_running", "peak_queued", "max_queue_wait_min", "claims"]
    for alias, row in zip(judgment.ALIASES, packet["evidence"], strict=True):
        if strategy:
            facts = row.get("facts", {})
            measurements[alias] = {
                "early": row["early"], "later": row["later"],
                **{k: facts[k] for k in ("first_affected_bar", "exit_week_pp", "prefixes") if k in facts},
            }
        else:
            measurements[alias] = [row["scenario"], row["leg"],
                                   *[[row[side][key] for key in fields] for side in ("baseline", "variant")]]
    evidence = {
        "claim": packet["claim"], "control": packet["control"], "attempts": packet["attempts"],
        "conditions": packet["conditions"], "prior_observations": packet["prior_observations"],
        "minimum_gain": packet["primary"]["minimum_gain"], "evidence": measurements,
        "checks_name_value_threshold_optional_status": checks,
    }
    if strategy:
        a, b = packet["evidence"][:2]
        evidence["normal_net_percent"] = {
            part: {"proposed_A": a[part]["net_pct"], "control_B": b[part]["net_pct"]} for part in ("early", "later")
        }
    else:
        evidence["queue_columns"] = ["scenario", "order", "baseline", "variant"]
        evidence["columns_for_each_side"] = fields
    body = json.dumps(evidence, allow_nan=False, ensure_ascii=True, separators=(",", ":"))
    if "<|" in body or "|>" in body:
        raise ValueError("Unexpected special token.")
    instruction = _STRATEGY if strategy else _SETTING
    return (
        "<|im_start|>system\n" + _SYSTEM + "\n" + instruction + "<|im_end|>\n"
        "<|im_start|>user\n" + body + "\nUse only proven flags and notes. Use [] for each empty list. /no_think<|im_end|>\n"
        "<|im_start|>assistant\n<think>\n\n</think>\n\n"
    ).rstrip("\n")
