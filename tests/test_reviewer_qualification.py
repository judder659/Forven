"""Fake receipts verify grading and containment. No inference, operational data or activation."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import shutil

import pytest

from forven.research_missions import repository as repo
from scripts import reviewer_qualification as trial
from tests.reviewer_key import EXPECTED


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network call"))


@pytest.fixture(scope="module")
def route() -> trial.Route:
    return trial.Route(
        author="author", reviewer="test-skeptic-account", provider="recorder", model="test-only-001",
        author_model_sha256="deterministic", model_sha256="1" * 64, adapter_sha256="2" * 64,
        inference_sha256="3" * 64, destination="local", price_sha256="4" * 64, max_microusd=100,
    )


@pytest.fixture
def frozen(tmp_path: Path, route: trial.Route) -> str:
    return trial.freeze(tmp_path, route)


def _journal(vault: Path, *, errors: bool = False) -> None:
    root = vault / trial.PANEL
    manifest = trial._read(root / "freeze.json")
    for slot, (name, arm) in enumerate(manifest["order"], 1):
        outcome, flags, notes = EXPECTED[name]
        answer = json.dumps(dict(outcome=outcome, flags=flags, notes=notes))
        record = {
            "call_id": f"recording-{slot}", "route_sha256": repo.digest(manifest["route"]),
            "request_sha256": manifest["requests"][slot - 1], "input_tokens": 501, "output_tokens": 71,
            "elapsed_ms": 1300, "provider_microusd": 24, "response": answer,
        }
        if errors and arm == "with_checks":
            if name == "A01":
                record.update(response="private free text", provider_microusd=101)
            elif name == "A05":
                record.update(response=json.dumps(dict(outcome=outcome, flags=["sample:ABCD"], notes=notes)))
            elif name == "A06":
                record.update(response=json.dumps(dict(outcome=outcome, flags=[], notes=[])), input_tokens=3073)
            elif name == "A07":
                record.update(response=None, output_tokens=0)
            elif name == "B06":
                record.update(response=json.dumps(dict(outcome=outcome, flags=flags, notes=["prior:ABCD"])))
            elif name == "B08":
                record.update(elapsed_ms=150_001)
            elif name == "B09":
                record.update(output_tokens=193)
        trial.write_new(root / "receipts" / f"{slot:02}.json", record)


def test_blinded_inputs_are_fresh_counterbalanced_and_route_bound(tmp_path: Path, route: trial.Route, frozen: str) -> None:
    root = tmp_path / trial.PANEL
    manifest = trial._read(root / "freeze.json")
    assert repo.digest(manifest) == frozen
    assert manifest["max_tokens"] == 156_672 and manifest["max_microusd"] == 4800
    assert manifest["max_calls"] == len(set(manifest["requests"])) == 48
    assert Counter(name[0] for name in manifest["records"]) == {"A": 12, "B": 12}
    assert Counter(entry[0] for entry in EXPECTED.values())["untested"] >= 3
    assert [arm for _, arm in manifest["order"][::2]] == ["measurements", "with_checks"] * 12
    pairs = {}
    for slot, (name, arm) in enumerate(manifest["order"], 1):
        request = trial._read(root / "requests" / f"{slot:02}.json")
        assert repo.digest(request) == manifest["requests"][slot - 1]
        assert request["route_sha256"] == repo.digest(route.model_dump())
        system, user = request["messages"]
        assert system["role"] == "system" and user["role"] == "user"
        visible = repo.encode(request["messages"])
        for token in (name, "<|", "/no_think", "test-only-001", "test-skeptic-account", "gold", "conclusion"):
            assert token not in visible
        data = json.loads(user["content"].splitlines()[0])
        assert list(data["evidence"]) == list("ABCD")
        for row in data["checks_name_value_threshold_optional_status"]:
            if arm == "with_checks":
                assert len(row) == 4
                row.pop()
            assert len(row) == 3
        assert pairs.setdefault(name, (system, data)) == (system, data)
    replacement = trial.Route.model_validate({**route.model_dump(), "model": "another"})
    with pytest.raises(FileExistsError):
        trial.freeze(tmp_path, replacement)
    with pytest.raises(ValueError, match="changed"):
        trial.score(tmp_path, replacement, frozen)


def test_bad_control_and_reused_evidence_cannot_freeze(
    tmp_path: Path, route: trial.Route, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as patch:
        patch.setitem(EXPECTED, "A06", ("untested", [], []))
        with pytest.raises(ValueError, match="A06"):
            trial.freeze(tmp_path, route)
    cases = trial.reviewer_cases.cases()
    cases["A01"] = trial.skeptic_challenges.challenges()["Y01"]
    monkeypatch.setattr(trial.reviewer_cases, "cases", lambda: cases)
    with pytest.raises(ValueError, match="repeats"):
        trial.freeze(tmp_path, route)
    assert not (tmp_path / trial.PANEL).exists()


def test_no_shared_identity_malformed_pin_or_unknown_route_field(route: trial.Route) -> None:
    for override in (
        {"reviewer": route.author}, {"author_model_sha256": route.model_sha256}, {"model_sha256": ""},
        {"provider": ""}, {"fallback": "quiet"}, {"max_microusd": False}, {"author_model_sha256": None},
    ):
        with pytest.raises(ValueError):
            trial.Route.model_validate(route.model_dump() | override)


def test_known_answers_cannot_certify_any_route(tmp_path: Path, route: trial.Route, frozen: str) -> None:
    _journal(tmp_path)
    result = trial.score(tmp_path, route, frozen)
    assert not any(result[key] for key in ("qualified", "model_enforcement", "trusted_publication"))
    assert result["holds"] == [
        "external_receipts_unverified", "incremental_value_unproved", "service_rehearsal_required",
        "operator_activation_required",
    ]
    assert result["secondary_records"] >= 2 and len(result["secondary_categories"]) == 5
    for stats in result["totals"].values():
        assert stats["accepted"] == stats["correct_outcomes"] == 24
        assert stats["provider_microusd"] == 24 * 24
    (tmp_path / trial.PANEL / "receipts" / "01.json").unlink()
    pending = trial.score(tmp_path, route, frozen)
    assert pending["journal_sha256"] != result["journal_sha256"]
    assert pending["missing_slots"] == [1] and "unresolved_receipts" in pending["holds"]
    control = pending["totals"]["measurements"]
    assert control["held_tokens"] == 3264 and control["held_microusd"] == 100


def test_count_expense_of_rejected_and_overspent_calls(tmp_path: Path, route: trial.Route, frozen: str) -> None:
    _journal(tmp_path, errors=True)
    result = trial.score(tmp_path, route, frozen)
    assert "private free text" not in repo.encode(result)
    candidate = result["totals"]["with_checks"]
    assert candidate["accepted"] == 19 and len(result["invalid_reviews"]) == 5
    assert candidate["malformed"] == 2 and candidate["provider_microusd"] == 23 * 24 + 101
    assert candidate["missed_flags"] == 2 and candidate["unsupported_flags"] == 1
    assert candidate["unsupported_notes"] == 1
    assert {"exceeded_caps", "mandatory_judgments_incomplete"} <= set(result["holds"])
    assert len(result["overrun_slots"]) == 4


def test_conflicting_or_extra_receipts_fail_before_grading(tmp_path: Path, route: trial.Route, frozen: str) -> None:
    _journal(tmp_path)
    root = tmp_path / trial.PANEL
    path = root / "receipts" / "01.json"
    first = trial._read(path)
    for change in (
        {"request_sha256": "a" * 64}, {"route_sha256": "c" * 64}, {"call_id": "recording-2"},
        {"input_tokens": True}, {"output_tokens": 0}, {"provider_microusd": -1}, {"accepted": True},
    ):
        path.write_text(json.dumps(first | change))
        with pytest.raises(ValueError):
            trial.score(tmp_path, route, frozen)
    path.write_text(json.dumps(first))
    shutil.copyfile(path, path.with_name("49.json"))
    with pytest.raises(ValueError, match="Unexpected"):
        trial.score(tmp_path, route, frozen)
    path.with_name("49.json").unlink()
    (root / "requests" / "01.json").write_text("{}")
    with pytest.raises(ValueError, match="Blinded"):
        trial.score(tmp_path, route, frozen)
