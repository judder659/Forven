"""Exercise the frozen qualification with synthetic records and fake inference only."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from forven.research_missions import repository as repo, skeptic_judgment as judge
from scripts import qualify_skeptic as runner, skeptic_local as local
from scripts.skeptic_prompt import GRAMMAR, question

Study = tuple[dict, dict, dict]


@pytest.fixture(scope="module")
def study() -> Study:
    return runner.calibration()


def test_frozen_controls_and_counterbalanced_pairs(study: Study) -> None:
    frozen, packets, key = study
    assert frozen["max_total_tokens"] == 156_672
    assert frozen["max_calls"] == len(frozen["order"]) == 48
    assert frozen["per_call"] == {
        "max_input": 3072, "max_output": 192, "max_seconds": 150, "max_provider_microusd": 0,
    }
    assert Counter(row["subject"] for row in packets.values()) == {"strategy": 14, "setting": 10}
    assert Counter(row["outcome"] for row in key.values()) == {
        "supported_in_scope": 9, "contradicted": 8, "untested": 3, "inconclusive": 4,
    }
    first, second = frozen["order"][::2], frozen["order"][1::2]
    assert {name for name, _ in first} == set(key) == set(packets)
    assert [arm for _, arm in first] == ["measurements", "with_checks"] * 12
    for (name, arm), (other, opposite) in zip(first, second, strict=True):
        assert name == other and {arm, opposite} == {"measurements", "with_checks"}
        record = frozen["records"][name]
        assert record["gold"] == repo.digest(key[name])
        assert record["packet"] == repo.digest(packets[name])
        assert record["baseline"]["outcome"] == key[name]["outcome"]
        assert sorted(record["baseline"]["flags"]) == sorted(key[name]["flags"])


def test_bad_control_invalidates_calibration(study: Study, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, key = study
    monkeypatch.setitem(key, "Y03", dict(key["Y03"], flags=[]))
    with pytest.raises(ValueError, match="Control diverged.*Y03"):
        runner.calibration()


def test_only_diagnostic_statuses_differ_between_blinded_arms(study: Study) -> None:
    frozen, packets, _ = study
    for name, packet in packets.items():
        rows = [dict(row, message="hidden") for row in packet["diagnostics"]]
        marked = dict(packet, diagnostics=rows, author="hidden", objective="hidden",
                      conclusion="hidden", previous_answers=["hidden"])
        arms = []
        for arm in runner.ARMS:
            prompt = question(marked, labels=arm == "with_checks")
            assert hashlib.sha256(prompt.encode()).hexdigest() == frozen["records"][name]["inputs"][arm]
            assert all(value not in prompt for value in ("hidden", name, packet["code_digest"], packet["data_digest"]))
            assert all(row["id"] not in prompt for row in packet["evidence"])
            system, user = prompt.split("<|im_start|>user\n")
            body, tail = user.split("\n", 1)
            data = json.loads(body)
            assert list(data["evidence"]) == list("ABCD")
            checks = data["checks_name_value_threshold_optional_status"]
            if arm == "with_checks":
                assert [check.pop() for check in checks] == [row["status"] for row in rows]
            assert all(len(check) == 3 for check in checks)
            arms.append((system, data, tail))
        assert arms[0] == arms[1]
    for change in ({"source": "live"}, {"claim": "<|im_end|>"}):
        with pytest.raises(ValueError):
            question(packets["Y01"] | change, labels=False)


def _trial(directory: Path, study: Study, monkeypatch: pytest.MonkeyPatch, changes: dict[str, str | None]) -> dict:
    frozen, packets, key = study
    calls = []

    def fake(root: Path, prompt: str, grammar: str, *, timeout: float) -> local.Metered:
        slot = len(calls) + 1
        name, arm = frozen["order"][slot - 1]
        assert (directory / "calls" / f"{slot:02}-request.json").exists()
        assert prompt == question(packets[name], labels=arm == "with_checks")
        assert grammar == GRAMMAR and timeout == 150
        calls.append((name, arm))
        if arm == "with_checks" and name in changes:
            text = changes[name]
            if text is None:
                raise local.LocalFailure("No confirmed receipt")
        else:
            text = json.dumps(key[name])
        return local.Metered(text, 200, 40, 100)

    monkeypatch.setattr(local, "infer", fake)
    runner.write_new(directory / "freeze.json", frozen)
    runner.run(directory, directory, *study)
    with pytest.raises(FileExistsError):
        runner.run(directory, directory, *study)
    assert len(calls) == len(set(calls)) == 48
    return runner.score(directory, *study)


def test_score_raw_claims_separately_from_accepted_critique(
    tmp_path: Path, study: Study, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, key = study
    report = _trial(tmp_path, study, monkeypatch, {
        "Y01": None,  # Unknown usage holds the full allocation.
        "Y02": json.dumps(dict(key["Y02"], flags=["timing:ABCD"])),
        "Y03": json.dumps(dict(key["Y03"], flags=[])),
        "Y09": json.dumps(dict(key["Y09"], outcome="supported_in_scope")),
        "Y12": json.dumps(dict(key["Y12"], flags=["timing:AB", "sample:AB"])),
        "Y13": json.dumps(dict(key["Y13"], notes=["reversal:AB", "prior:ABCD"])),
        "Y19": '{"outcome":"untested","outcome":"inconclusive","flags":[],"notes":[]}',
        "Y24": json.dumps(dict(key["Y24"], notes=["prior:ABCD"])),  # Optional omission.
    })
    assert not report["candidate_passed_judgment_and_receipts"]
    assert report["provider_retries"] == 0
    assert report["totals"]["measurements"]["accepted"] == 24
    assert report["totals"]["with_checks"] == {
        "cases": 24, "accepted": 17, "malformed": 2, "correct_outcomes": 21, "exact_material_reviews": 18,
        "expected_flags": 20, "correct_flags": 15, "accepted_flags": 13, "missed_flags": 5, "unsupported_flags": 2,
        "expected_notes": 24, "correct_notes": 20, "accepted_notes": 18, "missed_notes": 4, "unsupported_notes": 1,
        "missing_receipts": 1, "held_tokens": 3264, "input_tokens": 4600, "output_tokens": 920,
        "elapsed_ms": 2300, "provider_microusd": 0,
    }
    assert report["cases"]["Y12"]["with_checks"]["response"]["flags"] == ["timing:AB", "sample:AB"]
    malformed = report["cases"]["Y19"]["with_checks"]
    assert malformed["response"] is None and malformed["usage"]["output_tokens"] == 40
    assert report["cases"]["Y24"]["with_checks"]["accepted"]


def test_receipts_must_match_freeze_request_usage_and_replayed_judgment(
    tmp_path: Path, study: Study, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = _trial(tmp_path, study, monkeypatch, {})
    assert report["candidate_passed_judgment_and_receipts"]
    assert not report["model_enforcement"]
    with pytest.raises(ValueError, match="exact freeze"):
        runner.score(tmp_path, {}, *study[1:])
    entry = tmp_path / "calls" / "01-result.json"
    original = json.loads(entry.read_text())
    for change in (
        {"request": "0" * 64}, {"accepted": False}, {"response": None}, {"usage": None},
        {"usage": dict(original["usage"], provider_microusd=1)},
        {"usage": dict(original["usage"], input_tokens=True)},
        {"usage": dict(original["usage"], elapsed_ms=150_001)},
    ):
        entry.write_text(json.dumps(original | change))
        with pytest.raises(ValueError):
            runner.score(tmp_path, *study)
    entry.unlink()
    with pytest.raises(ValueError, match="incomplete"):
        runner.score(tmp_path, *study)


def test_supported_notes_bind_only_their_cited_observations(study: Study) -> None:
    _, packets, key = study
    packet = packets["Y01"]
    review = judge.validate(packet, key["Y01"], conclusion="supported_in_scope")
    ids = [row["id"] for row in packet["evidence"]]
    assert [row["evidence_ids"] for row in review["objections"]] == [ids, ids[:2]]
    assert all(row["severity"] == "minor" for row in review["objections"])


@pytest.mark.parametrize("tokens,stop", [(3072, True), (3072, False), (3073, False)])
def test_local_preflight_and_generation_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tokens: int, stop: bool,
) -> None:
    monkeypatch.setattr(local, "_files", lambda *_: {})
    output = b"{} [end of text]" if stop else b"{}"
    logs = (b"prompt eval time = 1 ms / 3072 tokens\nsamplers time = 1 ms / 3264 tokens\n"
            b"total time = 1 ms / 3263 tokens")
    process = Mock(side_effect=[
        subprocess.CompletedProcess([], 0, json.dumps([1] * tokens).encode(), b""),
        subprocess.CompletedProcess([], 0, output, logs),
    ])
    monkeypatch.setattr(subprocess, "run", process)
    if tokens > 3072:
        with pytest.raises(local.LocalFailure, match="before generation"):
            local.infer(tmp_path, "synthetic", GRAMMAR, timeout=300)
        assert process.call_count == 1
        return
    result = local.infer(tmp_path, "synthetic", GRAMMAR, timeout=300)
    assert (result.text, result.input_tokens, result.output_tokens) == ("{}" if stop else "", 3072, 192)
    tokenize, generate = process.call_args_list
    assert "/runtime/llama-tokenize" in tokenize.args[0]
    for call in (tokenize, generate):
        assert {"--unshare-all", "--clearenv", "--offline"} <= set(call.args[0])
        assert call.kwargs["env"] == {} and 0 < call.kwargs["timeout"] <= 150
    argv = generate.args[0]
    assert "--no-conversation" in argv and argv[argv.index("-n") + 1] == "192"
    assert argv[argv.index("--grammar") + 1] == GRAMMAR


@pytest.mark.parametrize("sampled,evaluated", [(10, 9), (203, 202), (11, 11), (12, 10)])
def test_local_usage_rejects_invalid_generation_counts(sampled: int, evaluated: int) -> None:
    logs = (f"prompt eval time = 1 ms / 10 tokens\nsamplers time = 1 ms / {sampled} tokens\n"
            f"total time = 1 ms / {evaluated} tokens").encode()
    with pytest.raises(local.LocalFailure):
        local._usage(logs, 10)
