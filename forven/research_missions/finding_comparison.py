"""Compare already authorized finding versions. Plans stay private to the caller."""

from __future__ import annotations

_MAX_RELATED = 5
_Study = tuple[dict, dict]


def _scope_difference(subject: str, anchor: dict, other: dict) -> str | None:
    # The verified rule digest binds the template, both legs, implementation,
    # decision metric and sample requirements. Strategy costs are resolved later.
    if subject == "strategy":
        if any(anchor[k] != other[k] for k in ("market", "timeframe")):
            return "The market or bar interval differs."
        if any(anchor[k] != other[k] for k in ("fee_bps", "slippage_bps", "include_funding")):
            return "The cost assumptions differ."
    else:
        if any(anchor[k] != other[k] for k in ("setting", "baseline", "variant")):
            return "The setting or the tested limits differ."
        if any(anchor[k] != other[k] for k in ("resources", "worker_policy")):
            return "The replay resources or worker policy differ."
    if anchor["rule_digest"] != other["rule_digest"]:
        return "The frozen comparison or its implementation differs."
    return None


def _relationship(anchor: _Study, other: _Study, shared: bool) -> tuple[str, str]:
    selected, plan = anchor
    finding, inputs = other
    difference = _scope_difference(selected["subject"], plan, inputs)
    if difference:
        return "different_scope", f"{difference} Excluded from the counts and conflict check."
    if "inconclusive" in (selected["conclusion"], finding["conclusion"]):
        relation = "inconclusive"
        reason = "At least one study could not settle the claim."
    elif selected["conclusion"] == finding["conclusion"]:
        relation = "supports"
        reason = "Both studies reached the same conclusion about the claim."
    else:
        relation = "contradicts"
        reason = "The studies reached opposite conclusions about the claim."

    if shared:
        scope = "Both used the same frozen inputs."
        if relation == "contradicts":
            scope += " Check the original evidence for a discrepancy."
    elif selected["source"] != finding["source"]:
        scope = "One used synthetic bars and the other used local data. Synthetic bars cannot confirm local performance."
    elif selected["subject"] == "strategy":
        scope = "The rule and costs match. The market samples differ and may overlap."
    else:
        scope = "The tested limits match. The replay workloads differ."
    return relation, f"{reason} {scope}"


def compare(anchor: _Study, candidates: list[_Study]) -> dict:
    """Summarize current, verified studies in newest-first order, including the selected study.

    A single experiment can have many artifacts and review versions. Repeating it
    in a separate mission is another experiment, but may use exactly the same
    inputs. Neither count measures the number of independent confirmations.
    """
    selected, plan = anchor
    seen = {selected["experiment_id"]}
    inputs = {plan["data_digest"]}
    # Count the whole eligible cohort before selecting examples. A recorded
    # critique is evidence of review coverage only, never of independence.
    coverage = {
        outcome: {"outcome": outcome, "studies": 0, "reviewed": 0, "flagged": 0}
        for outcome in ("supported_in_scope", "contradicted", "inconclusive")
    }

    def include(item: dict) -> None:
        counts = coverage[item["conclusion"]]
        counts["studies"] += 1
        counts["reviewed"] += int(item.get("review_state") == "reviewed")
        counts["flagged"] += int(bool(item.get("correction_reason")))

    include(selected)
    examples: dict[tuple[str, str, str], dict] = {}
    for other in candidates:
        finding, candidate = other
        if finding["subject"] != selected["subject"] or finding["experiment_id"] in seen:
            continue
        seen.add(finding["experiment_id"])
        data = candidate["data_digest"]
        shared = data == plan["data_digest"]
        relation, reason = _relationship(anchor, other, shared)
        if relation != "different_scope":
            include(finding)
            inputs.add(data)
        # Preserve opposite readings of identical inputs. One representative
        # per outcome and input prevents repeated runs occupying all five slots.
        key = (relation, finding["conclusion"], data)
        examples.setdefault(key, {
            "finding": finding, "relationship": relation, "shared_input": shared, "reason": reason,
        })

    # Reserve a place for both decisive outcomes even when the selected
    # study was inconclusive. Preserve recency within each priority.
    ranked = sorted(examples.values(), key=lambda row: (
        row["relationship"] == "different_scope",
        row["relationship"] != "contradicts",
        row["finding"]["conclusion"] == "inconclusive",
        row["shared_input"],
    ))
    first: dict[str, dict] = {}
    rest = []
    for row in ranked:
        outcome = row["finding"]["conclusion"]
        if row["relationship"] == "different_scope" or outcome in first:
            rest.append(row)
        else:
            first[outcome] = row

    studies = sum(row["studies"] for row in coverage.values())
    explanation = (
        "Counts include the selected study. Repeated experiments on identical inputs count as one input set. "
        "Different sets may overlap and cannot establish independent confirmation."
        if studies > 1 else
        "Only the selected study qualifies in this view. No comparison is available on the same terms."
    )
    if any(row["flagged"] for row in coverage.values()):
        # A flagged repeat can be absent from the representative examples.
        explanation += " The counts include at least one study with a correction request."
    return {
        "study_count": studies, "input_count": len(inputs),
        "conflict": bool(coverage["supported_in_scope"]["studies"] and coverage["contradicted"]["studies"]),
        "coverage": list(coverage.values()),
        "explanation": explanation, "related": [*first.values(), *rest][:_MAX_RELATED],
    }
