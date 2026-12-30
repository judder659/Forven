"""Precommitted answer key for synthetic, selection-only review exercises."""

from __future__ import annotations

from copy import deepcopy
import json

import pandas as pd
import pytest

from forven.research_missions import (
    declarations, diagnostics, experiment_inputs, experiments, repository as repo, review_protocol as protocol,
    review_state, strategy_checks,
)
from forven.research_missions.models import Blocked
from forven.strategies.base import DirectionalSignals
from forven.strategies.builtin.rule_engine import RuleEngineStrategy
from tests.research_review_cases import AS_OF, cases, packet, strategy

# (scientific result, material diagnostic, severity of the machine finding).
KEY = {
    "K": ("supported_in_scope", None, None),
    "L": ("contradicted", "scan_delay", "concern"),
    "M": ("contradicted", None, None),
    "N": ("untested", "timing", "defect"),
    "P": ("supported_in_scope", "concentration", "concern"),
    "Q": ("inconclusive", "sample", "unavailable"),
    "R": ("supported_in_scope", None, None),
    "S": ("supported_in_scope", "cost_stress", "concern"),
}


def test_blinded_case_outcomes_and_offline_limits() -> None:
    generated = cases()
    assert KEY.keys() == generated.keys()
    for case, (expected, issue, status) in KEY.items():
        plan, report = generated[case]
        assert report["conclusion"] == expected, case
        assert plan["declaration"]["sources"] == [plan["data_digest"], plan["code_digest"]]
        evidence = packet(case, plan, report)
        assert all(field not in evidence for field in ("conclusion", "objective", "author", "review", "expected"))
        actual = [(d["code"], d["status"]) for d in evidence["diagnostics"]
                  if d["status"] not in {"pass", "not_applicable"}]
        assert actual == ([(issue, status)] if issue else []), case
        simulated = protocol.simulate(evidence, timeout=5.)
        verified = protocol.validate(evidence, simulated)
        assert len([o for o in verified["objections"] if o["severity"] == "material"]) == int(bool(issue))
        assert len([o for o in verified["objections"] if o["severity"] == "minor"]) == int("setting" in plan)
        assert len(repo.encode(evidence)) <= 16_384
        for d in evidence["diagnostics"]:
            assert set(d["evidence_ids"]) <= {e["id"] for e in evidence["evidence"]}
    assert generated["M"][1]["difference_pp"] == -.3
    assert generated["P"][1]["difference_pp"] == 1.3
    sensitivity = next(d for d in packet("P", *generated["P"])["diagnostics"] if d["code"] == "concentration")
    assert sensitivity["value"] == -.8 and "2021-01-04" in sensitivity["message"]
    assert generated["L"][1]["confirmation"]["variant"]["scan_p95_ms"] == 108


def test_opposing_author_narratives_are_not_review_inputs() -> None:
    plan, report = cases()["P"]
    left = packet("P", plan, {**report, "summary": "This winner must be adopted."})
    other = deepcopy(plan)
    other.update(objective="The losing rule is a personal embarrassment.", memory="private", user="operator")
    other["declaration"]["author"] = "someone-else"
    right = packet("P", other, {**report, "summary": "Reject immediately."})
    assert left == right and repo.digest(left) == repo.digest(right)
    serialized = json.dumps(right)
    for excluded in ("private", "operator", "someone-else", "losing", "winner", "Reject immediately"):
        assert excluded not in serialized


def test_doubling_explicit_zero_costs_cannot_pass_a_required_stress() -> None:
    plan, report = cases()["K"]
    plan.update(fee_bps=0, slippage_bps=0)
    stress = next(row for row in packet("K", plan, report)["diagnostics"] if row["code"] == "cost_stress")
    assert stress["status"] == "unavailable" and stress["required"] and stress["value"] is None


@pytest.mark.parametrize("defect", ["unsupported", "action", "missing", "repeat", "citation", "no_finding", "label"])
def test_structured_reviewer_cannot_invent_pass_facts_actions_or_numbers(defect: str) -> None:
    context = packet("Q", *cases()["Q"])
    result = protocol.simulate(context, timeout=5.)
    item = result["findings"][0]
    if defect == "unsupported":
        item["claim"] = "Actual sample was 1000."
    elif defect == "action":
        item["tool"] = "place_order"
    elif defect == "missing":
        item["code"] = "pass"
    elif defect == "repeat":
        result["findings"].append(item)
    elif defect == "citation":
        item["evidence_ids"] = ["f" * 32]
    elif defect == "label":
        item["severity"] = "minor"
    else:
        result["findings"] = []
    with pytest.raises(Blocked, match="first review"):
        protocol.validate(context, result)


def test_publication_requires_verified_independent_review_and_disposition() -> None:
    negative = packet("M", *cases()["M"])
    valid = {
        "current": True, "reviewed": True, "independent": True, "rows": negative["diagnostics"],
        "declared": cases()["M"][0]["declaration"]["diagnostics"],
        "objections": [], "conclusion": "contradicted", "observation": False, "author": "simulation-agent",
    }
    assert not protocol.holds(**valid)
    for change in ({"current": False}, {"independent": False}, {"reviewed": False}, {"observation": True},
                   {"author": None}, {"author": "@skeptic"}, {"author": "unknown"},
                   {"rows": []}, {"rows": negative["diagnostics"][1:]}, {"rows": 2 * negative["diagnostics"]},
                   {"conclusion": "inconclusive"}, {"conclusion": "untested"}, {"conclusion": "unknown"},
                   {"rows": packet("P", *cases()["P"])["diagnostics"]},
                   {"rows": packet("N", *cases()["N"])["diagnostics"]},
                   {"rows": packet("Q", *cases()["Q"])["diagnostics"]}):
        assert protocol.holds(**{**valid, **change})
    for action in ("respond", "escalated", "accepted_risk", "resolved", "refuted"):
        issue = {"kind": "defect", "severity": "material", "responses": [{"action": action}]}
        assert protocol.holds(**{**valid, "objections": [issue]})  # A material defect always blocks.
    study = packet("P", *cases()["P"])
    row = next(item for item in study["diagnostics"] if item["code"] == "concentration")
    limited = {**valid, "rows": study["diagnostics"], "conclusion": "supported_in_scope", "author": "simulation-agent"}
    decision = {"actor": "operator", "action": "resolved", "evidence_ids": row["evidence_ids"][:1]}
    issue = {"kind": "concern", "severity": "material", "responses": [decision], "code": row["code"]}
    assert protocol.holds(**{**limited, "objections": [{**issue, "evidence_ids": ["unrelated"]}]})
    assert not protocol.holds(**{**limited, "objections": [{**issue, "evidence_ids": row["evidence_ids"]}]})
    linked = {**issue, "evidence_ids": row["evidence_ids"]}
    for change in ({"actor": "simulation-agent"}, {"actor": "@skeptic"}, {"actor": None},
                   {"action": "respond"}, {"action": "accepted_risk"}, {"action": "escalated"},
                   {"evidence_ids": []}, {"evidence_ids": ["wrong"]}):
        assert protocol.holds(
            **{**limited, "objections": [{**linked, "responses": [{**decision, **change}]}]},
        )
    assert protocol.holds(**{**limited, "author": "operator", "objections": [linked]})
    assert protocol.holds(**{**limited, "objections": [{**linked, "responses": [decision, decision]}]})
    for actor in ("role:skeptic", "role:@skeptic", " @SKEPTIC ", "unrelated"):
        assert not review_state._actions(actor, "simulation-agent", {"responses": []})
    second = {**row, "code": "other_concern"}
    simultaneous = {**limited, "rows": [*limited["rows"], second], "declared": [*limited["declared"], second["code"]]}
    assert protocol.holds(**{**simultaneous, "objections": [linked, linked]})
    assert not protocol.holds(**{**simultaneous, "objections": [linked, {**linked, "code": second["code"]}]})
    assert "resolved" not in review_state._actions("operator", "operator", {"responses": []})
    assert "refuted" not in review_state._actions("simulation-agent", "simulation-agent", {"responses": []})
    assert not review_state._actions("@skeptic", "simulation-agent", {"responses": []})


def test_prefix_signal_change_and_weekly_facts_are_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    candles = experiment_inputs._synthetic(pd.date_range("2020-01-01", periods=800, freq="4h", tz="UTC"), AS_OF)
    original = RuleEngineStrategy.generate_signals

    def future_dependent(self: RuleEngineStrategy, df: pd.DataFrame) -> DirectionalSignals:
        series = original(self, df)
        if len(df) > 700:
            series.long_entries.iloc[310] = not series.long_entries.iloc[310]
        return series

    monkeypatch.setattr(RuleEngineStrategy, "generate_signals", future_dependent)
    fact = strategy_checks.timing(candles, experiments._rules()[0])
    assert fact["first_affected_bar"] == candles.index[310].isoformat()
    _, report = strategy((0.0, 0.1, 2.3, 0.0))
    normal = report["previews"][0]
    for modified in (
        {**normal["facts"], "exit_week_pp": {"2020-12-21": 1000}},
        {**normal["facts"], "exit_week_pp": {"2020-12-22": 2.4}},
        {**normal["facts"], "prefixes": [100]},
    ):
        with pytest.raises(Blocked):
            strategy_checks.validate(modified, normal["later"])


def test_missing_required_diagnostic_or_duplicate_evidence_is_not_a_pass() -> None:
    plan, report = strategy((0.1, 0.2, 0.3, 0.4))
    plan["declaration"] = declarations.declare(plan)
    with pytest.raises(Blocked, match="incomplete"):
        diagnostics.evaluate(plan, report, ["a"] * 4)
    plan["declaration"]["diagnostics"].remove("sample")
    with pytest.raises(Blocked, match="checks"):
        diagnostics.evaluate(plan, report, ["a", "b", "c", "d"])


@pytest.mark.parametrize("start,end", [
    ("2020-12-16T00:00Z", "2019-11-25T00:00Z"),
    ("2020-12-12T00:00Z", "2020-12-17T00:00Z"),
    ("2020-12-17T00:01Z", "2020-12-17T04:00Z"),
    ("2020-12-17T04:00Z", "2020-12-17T00:00Z"),
    ("2020-12-17T00:00Z", "2021-05-19T00:00Z"),
])
def test_shifted_fill_and_out_of_window_attribution_fail(start: str, end: str) -> None:
    plan = {"start": "2020-01-01T00:00Z", "later_start": "2020-12-16T00:00Z", "end": "2021-05-14T20:00Z"}
    with pytest.raises(Blocked, match="declared bars"):
        strategy_checks.trade_dates({"is_trades": [], "trades": [{"entry_time": start, "exit_time": end}]}, plan)
    strategy_checks.check_weeks({"exit_week_pp": {"2020-12-14": 1.3}}, plan)
    with pytest.raises(Blocked, match="outside"):
        strategy_checks.check_weeks({"exit_week_pp": {"2019-11-25": 1.3}}, plan)
