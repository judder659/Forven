"""Check confirmation inputs and the private key without exporting any reviewer requests or results."""

from collections import Counter
import json

import pytest

from forven.research_missions import repository as repo, review_protocol as protocol, skeptic_judgment as judge
from scripts.reviewer_qualification import _messages
from tests import research_review_cases, reviewer_cases, reviewer_confirm_cases, reviewer_confirm_key, skeptic_challenges


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network call"))


def test_confirmation_has_fresh_projected_inputs() -> None:
    earlier = (research_review_cases.cases(), skeptic_challenges.challenges(), reviewer_cases.cases())
    seen = set()
    measurements = set()
    collisions = 0
    for index, cases in enumerate((*earlier, reviewer_confirm_cases.cases())):
        for name, pair in cases.items():
            packet = research_review_cases.packet(name, *pair)
            for labels in (False, True):
                messages = _messages(packet, labels)
                digest = repo.digest(messages)
                if index == len(earlier):
                    collisions += int(digest in seen)
                seen.add(digest)
                if not labels:
                    evidence = json.loads(messages[1]["content"].splitlines()[0])["evidence"]
                    fingerprint = repo.digest(evidence)
                    if index == len(earlier):
                        collisions += int(fingerprint in measurements)
                    measurements.add(fingerprint)
    assert collisions == 0


def test_confirmation_agrees_with_original_control_and_grader() -> None:
    cases = reviewer_confirm_cases.cases()
    key = reviewer_confirm_key.EXPECTED
    assert len(cases) == 24 and cases.keys() == key.keys()
    subjects, outcomes = Counter(), Counter()
    notes = set()
    mismatches = 0
    for name, (plan, report) in cases.items():
        packet = research_review_cases.packet(name, plan, report)
        subjects[packet["subject"]] += 1
        control = protocol.simulate(packet, timeout=5)
        protocol.validate(packet, control)
        citations = [f"{item['code']}:{judge.references(packet, item['evidence_ids'])}"
                     for item in control["findings"] if item["severity"] == "material"]
        outcome, flags, observations = key[name]
        outcomes[outcome] += 1
        notes.update(ref.split(":")[0] for ref in observations)
        if (report["conclusion"] != outcome or sorted(citations) != sorted(flags)
                or sorted(observations) != sorted(judge._notes(packet))):
            mismatches += 1
            continue
        answer = {"outcome": outcome, "flags": flags, "notes": observations}
        judge.validate(packet, judge.decode(repo.encode(answer)), conclusion=report["conclusion"])
    assert mismatches == 0
    assert subjects == {"strategy": 12, "setting": 12}
    assert set(outcomes) == {"supported_in_scope", "contradicted", "inconclusive", "untested"}
    assert notes == set(judge.NOTES)
