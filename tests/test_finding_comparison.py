"""Pure comparison checks. Authorization and version selection happen upstream."""

from __future__ import annotations

import json

import pytest

from forven.research_missions.finding_comparison import compare


def _study(
    key: str, outcome: str = "contradicted", *, data: str = "sample", subject: str = "strategy",
    source: str = "synthetic", **changes: object,
) -> tuple[dict, dict]:
    finding = {
        "id": key, "experiment_id": key, "subject": subject, "source": source,
        "conclusion": outcome, "trusted": False,
    }
    scope = (
        {"market": "BTC/USDT", "timeframe": "4h", "fee_bps": 4.5, "slippage_bps": 2, "include_funding": True}
        if subject == "strategy" else
        {"setting": "queue", "baseline": 2, "variant": 4, "resources": {"host_slots": 4},
         "worker_policy": {"execution_slots": 1}}
    )
    return finding, {
        "data_digest": f"private-{data}", "rule_digest": f"private-{subject}",
        "registered_sources": [{"revision": "private-marker"}], **scope, **changes,
    }


def test_no_candidates_or_only_unrelated_work_does_not_imply_consensus() -> None:
    anchor = _study("selected")
    result = compare(anchor, [_study("other", "supported_in_scope", subject="setting"), anchor])
    assert result == compare(anchor, [])
    assert result["input_count"] == result["study_count"] == 1
    assert not result["conflict"] and not result["related"]
    assert "Only the selected" in result["explanation"]


def test_replays_and_extra_artifacts_count_separately_from_inputs() -> None:
    anchor = _study("a", subject="setting")
    repeats = [_study(str(i), subject="setting", as_of=str(i)) for i in range(12)]
    extra = ({**repeats[0][0], "id": "older"}, repeats[0][1])
    result = compare(anchor, [*repeats, extra, repeats[1], anchor])
    assert (result["study_count"], result["input_count"], result["conflict"]) == (13, 1, False)
    row, = result["related"]
    assert row["finding"] == repeats[0][0]
    assert row["shared_input"] and row["relationship"] == "supports"
    assert "same conclusion" in row["reason"] and "same frozen inputs" in row["reason"]
    assert "independent confirmation" in result["explanation"]


def test_older_opposite_result_is_visible_before_many_recent_agreements() -> None:
    recent = [_study(str(i), data=str(i), source="local") for i in range(10)]
    opposite = _study("old", "supported_in_scope")
    result = compare(_study("a", data="anchor", source="local"), [*recent, opposite])
    assert (result["study_count"], result["input_count"], result["conflict"]) == (12, 12, True)
    assert [row["finding"]["id"] for row in result["related"]] == ["old", "0", "1", "2", "3"]
    row = result["related"][0]
    assert row["relationship"] == "contradicts" and not row["shared_input"]
    assert "synthetic" in row["reason"] and "local" in row["reason"]
    assert "overlap" in result["related"][1]["reason"]
    assert "private-" not in json.dumps(result)


def test_inconclusive_anchor_preserves_both_decisive_outcomes() -> None:
    anchor = _study("a", "inconclusive")
    recent = [_study(str(i), data=str(i)) for i in range(8)]
    assert not compare(anchor, recent)["conflict"]
    result = compare(anchor, [*recent, _study("old", "supported_in_scope", data="other")])
    assert result["conflict"]
    assert [row["finding"]["id"] for row in result["related"][:2]] == ["0", "old"]
    assert {row["relationship"] for row in result["related"]} == {"inconclusive"}


def test_disagreement_on_shared_data_is_flagged_without_counting_a_second_input() -> None:
    result = compare(_study("a"), [_study("b"), _study("c", "supported_in_scope")])
    assert (result["study_count"], result["input_count"], result["conflict"]) == (3, 1, True)
    assert [row["relationship"] for row in result["related"]] == ["contradicts", "supports"]
    assert "discrepancy" in result["related"][0]["reason"]


def test_correction_warning_survives_collapsed_repeats_and_respects_scope() -> None:
    first = _study("new")
    flagged = _study("old")
    flagged[0]["correction_reason"] = "measurement"
    result = compare(_study("selected"), [first, flagged])
    assert result["study_count"] == 3 and "correction request" in result["explanation"]
    assert [row["finding"] for row in result["related"]] == [first[0]]
    assert "correction request" in compare(flagged, [])["explanation"]
    flagged[1]["fee_bps"] = 8.0
    assert "correction request" not in compare(first, [flagged])["explanation"]


@pytest.mark.parametrize(("subject", "changes", "reason"), [
    ("strategy", {"market": "ETH/USDT"}, "market"),
    ("strategy", {"timeframe": "1h"}, "interval"),
    ("strategy", {"slippage_bps": 5}, "cost"),
    ("strategy", {"include_funding": False}, "cost"),
    ("strategy", {"rule_digest": "private-new"}, "implementation"),
    ("setting", {"variant": 6}, "limits"),
    ("setting", {"resources": {"host_slots": 8}}, "resources"),
    ("setting", {"worker_policy": {"execution_slots": 2}}, "worker"),
])
def test_scope_changes_cannot_create_a_conflict(subject: str, changes: dict, reason: str) -> None:
    other = _study("b", "supported_in_scope", data="another", subject=subject, **changes)
    result = compare(_study("a", subject=subject), [other])
    assert (result["study_count"], result["input_count"], result["conflict"]) == (1, 1, False)
    row, = result["related"]
    assert row["relationship"] == "different_scope"
    assert reason in row["reason"] and "Excluded" in row["reason"]
    assert "private-" not in json.dumps(result)


def test_review_coverage_counts_all_in_scope_once_even_when_an_example_is_hidden() -> None:
    anchor = _study("selected", "inconclusive")
    candidate = _study("tested", "supported_in_scope")
    candidate[0]["review_state"] = "reviewed"
    flagged = _study("repeat", "supported_in_scope")
    flagged[0].update(review_state="blocked", correction_reason="scope")
    outside = _study("other_market", "contradicted", market="ETH/USDT")
    outside[0].update(review_state="reviewed", correction_reason="source")
    result = compare(anchor, [candidate, flagged, outside, candidate, _study("negative")])
    assert result["coverage"] == [
        {"outcome": "supported_in_scope", "studies": 2, "reviewed": 1, "flagged": 1},
        {"outcome": "contradicted", "studies": 1, "reviewed": 0, "flagged": 0},
        {"outcome": "inconclusive", "studies": 1, "reviewed": 0, "flagged": 0},
    ]
    assert result["study_count"] == 4 and result["input_count"] == 1
    assert all(row["finding"]["id"] != "repeat" for row in result["related"])
