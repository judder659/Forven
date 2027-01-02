"""The server declares the complete experiment before exposing the first observation."""

from __future__ import annotations

import json
import sqlite3
from types import ModuleType

from pydantic import Field

from forven.research_missions import repository as repo
from forven.research_missions.models import Blocked, Declaration, Request, SettingsStudy


class PlannedRun(Request):
    scenario: str
    leg: str


class DirectedDeclaration(Declaration):
    runs: list[PlannedRun] = Field(min_length=4, max_length=4)


def engine(mission: sqlite3.Row) -> ModuleType:
    if mission["subject"] == "setting":
        from forven.research_missions import settings_study

        return settings_study
    if mission["subject"] == "strategy":
        from forven.research_missions import experiments

        return experiments
    raise Blocked("scope_changed", "Only an approved experiment can run a comparison.")


def declare(plan: dict) -> dict:
    """Build exclusively from approved templates and the locally resolved manifest."""
    sources = [plan["data_digest"], plan["code_digest"]]
    if "feed_digest" in plan:
        sources.append(plan["feed_digest"])
    sources.extend(item["revision"] for item in plan.get("registered_sources", []))
    common = {"sources": sources}
    if plan.get("subject") == "setting":
        return DirectedDeclaration(
            subject="setting", **common,
            runs=[PlannedRun(scenario=w["scenario"], leg=w["leg"]) for w in plan["workloads"]],
            alternative="Apparent throughput may come from order effects, duplicate ideas or delayed scans.",
            primary_outcome="Gain in distinct, valid investigations per active hour until each simulated queue drains.",
            metric=plan["metric"], units="percent", minimum_gain=plan["minimum_gain_pct"],
            sample=(f"{plan['repeats']} primary queues and {plan['repeats']} separate confirmation queues. "
                    "Run both settings once per queue, alternating order. "
                    f"Require at least {plan['minimum_valid']} valid investigations per side on each queue."),
            tradeoffs="Hold cost per valid result, failure rate, duplicates and scan delay within declared limits.",
            disproof="With adequate evidence, any missed gain or breached workload limit rejects the change.",
            stop="Stop after the four paired queues. Never tune on the confirmation queues.",
            variants=["baseline", "variant"],
            diagnostics=["matched_pairs", "effective_settings", "throughput", "cost", "failures",
                         "duplicates", "scan_delay", "confirmation", "rollback"],
        ).model_dump()
    from forven.research_missions.experiments import run_order

    return DirectedDeclaration(
        subject="strategy", **common,
        runs=[PlannedRun(scenario=scenario, leg=leg) for scenario, leg in run_order()],
        alternative="The same pullback rule may explain the result without the volume filter.",
        primary_outcome=plan["primary"], metric=plan["metric"], units=plan["units"], minimum_gain=0.0,
        sample=(f"At least {plan['minimum_trades']} closed trades per later leg at normal costs. "
                "Positions still open at the end count toward net return only."),
        tradeoffs=("Reconstruct both rules from completed bars and verify each next-open entry in both periods. "
                   "Check signal prefixes at 50%, 70% and 90% of the input bars. "
                   "Report the sign at doubled costs and after removing the strongest UTC week of exits "
                   "and end-of-period valuations. "
                   "These checks cannot replace the primary result."),
        disproof=plan["disproof"], stop=plan["stop"], variants=plan["variants"],
        diagnostics=["pairing", "timing", "breadth", "sample", "comparator", "cost_stress", "concentration"],
    ).model_dump()


def matches(mission: sqlite3.Row, plan: dict) -> bool:
    if (plan["source"] != mission["source"] or plan["rule_digest"] != mission["rule_digest"]):
        return False
    if mission["schema_version"] == 2:
        if repo.encode(plan.get("declaration")) != repo.encode(declare(plan)):
            return False
    elif "declaration" in plan:
        return False
    if mission["subject"] == "setting":
        study = SettingsStudy.model_validate(json.loads(mission["study_json"]))
        return (plan.get("subject") == "setting" and plan["source"] == "synthetic"
                and not any(k in plan for k in ("market", "timeframe", "minimum_trades"))
                and repo.encode({k: plan[k] for k in study.model_dump()}) == repo.encode(study.model_dump()))
    return (mission["subject"] == "strategy" and "setting" not in plan
            and all(plan[k] == mission[k] for k in ("market", "timeframe")))
