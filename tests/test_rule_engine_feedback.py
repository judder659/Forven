"""A declarative strategy's design lives in the frozen rule tree."""

from __future__ import annotations

import json
from copy import deepcopy

from forven import strategy_diversity as diversity
from forven.db import get_db
from forven.strategies.builtin.rule_engine import RuleEngineStrategy
from forven.strategies.identity import source_identity
from tests.test_agent_parent_strategy_lineage import _hypothesis
from tests.test_edge_feedback_loop import _admit, _closes, _insert_strategy


def _design(column: str) -> dict:
    return {
        "indicators": [{"id": "band", "kind": "bollinger", "params": {"length": 20}}],
        "entry_long": {"conditions": [
            {"left": column, "op": ">", "right": "band_lower"},
            {"left": "volume", "op": ">", "right": 20},
        ]},
        "exit_long": {"conditions": [{"left": "close", "op": "<", "right": "open"}]},
    }


def test_aliases_metadata_and_numeric_sweeps_do_not_create_another_vote() -> None:
    spec = _design("open")
    edited = deepcopy(spec)
    edited.update(description="new wording", params={"threshold": 40})
    edited["indicators"] = [{"id": "b", "kind": "bollinger", "params": {"length": 35}, "color": "blue"},
                            {"id": "unused", "kind": "ema"}]
    edited["entry_long"] = {"logic": "AND", "conditions": [
        {"left": {"param": "threshold"}, "op": "<", "right": {"series": "volume"}},
        {"left": "open", "op": ">", "right": {"indicator": "b_lower"}},
    ]}
    key = diversity._rule_design(spec)
    assert diversity._rule_design(edited) == key
    for change in ("or", "upper", "exit"):
        changed = deepcopy(spec)
        if change == "or":
            changed["entry_long"]["logic"] = "or"
        elif change == "upper":
            changed["entry_long"]["conditions"][0]["right"] = "band_upper"
        else:
            changed["exit_long"]["conditions"][0]["op"] = ">"
        assert diversity._rule_design(changed) != key
    legacy = {"runtime_type": "rule_engine", "execution_identity": {"source_sha256": "legacy"}}
    assert diversity._code_key(legacy) == "legacy"
    assert diversity._code_key({**legacy, "params": {"spec": "invalid"}}) == "legacy"


def test_fast_over_slow_and_slow_over_fast_remain_distinct() -> None:
    spec = {
        "indicators": [{"id": "a", "kind": "ema", "params": {"length": 10}},
                       {"id": "b", "kind": "ema", "params": {"length": 40}}],
        "entry_long": {"conditions": [{"left": "a", "op": "crosses_above", "right": "b"}]},
    }
    key = diversity._rule_design(spec)
    spec["indicators"][0]["params"]["length"] = 15
    assert diversity._rule_design(spec) == key
    spec["indicators"][0]["params"]["length"] = 50
    assert diversity._rule_design(spec) != key
    spec["entry_long"]["conditions"][0]["op"] = "crosses_below"
    assert diversity._rule_design(spec) == key


def test_three_ideas_sharing_one_interpreter_keep_separate_paper_outcomes(forven_db: object) -> None:
    digest = source_identity("rule_engine", RuleEngineStrategy)["source_sha256"]
    # The fourth strategy repeats the first design in a new task. The fifth
    # uses a new design in the second task. Neither earns a second vote.
    for i, (column, task, net) in enumerate((
        ("open", "T0", .01), ("low", "T1", -.01), ("close", "T2", -.01),
        ("open", "T3", .01), ("high", "T1", -.01),
    )):
        sid = f"S{i}"
        params = {"spec": _design(column)}
        _insert_strategy(sid, "rule_engine")
        _admit(sid, digest=digest)
        _closes(sid, [net] * 5)
        idea = _hypothesis(f"idea {i}")
        with get_db() as conn:
            if i < 4:
                payload = {"origin_mode": "autonomous_creation", "discovery": {"mechanism_id": "risk_transfer"}}
                conn.execute(
                    """INSERT INTO agent_tasks(display_id, type, input_data, agent_id, source, status, strategy_id)
                       VALUES (?, 'generate_strategies', ?, 'strategy-developer', 'system', 'done', ?)""",
                    (task, json.dumps(payload), sid),
                )
            conn.execute("UPDATE strategies SET params=?, origin_task_id=?, hypothesis_id=? WHERE id=?",
                         (json.dumps(params), task, idea, sid))
            conn.execute(
                """UPDATE strategy_events SET details_json=json_set(details_json,
                       '$.execution_validation.contract.params_hash', ?, '$.execution_validation.contract.params', json(?))
                   WHERE strategy_id=?""",
                (diversity.parameter_identity("rule_engine", params), json.dumps(params), sid),
            )
    for counts in (diversity.mechanism_outcome_stats()["risk_transfer"], diversity.family_outcome_stats()["other"]):
        assert counts["measured"] == 3 and counts["survivors"] == 1 and counts["losses"] == 2
        assert counts["mixed"] == 0
