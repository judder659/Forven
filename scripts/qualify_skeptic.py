"""Reproducible blind qualification. No network, user prompts or provider selection.

Run as python -m scripts.qualify_skeptic in a disposable source export. The
separate runner receives exactly one question and a static grammar. It cannot
read the experiment name, previous answers, expected answers or the database.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from forven.research_missions import repository as repo, review_protocol as protocol, skeptic_judgment as judge
from forven.research_missions.models import Blocked
from scripts import skeptic_local as local
from scripts.skeptic_prompt import GRAMMAR, question

ROOT = Path(__file__).resolve().parents[1]
ARMS = ("measurements", "with_checks")
LIMIT = local.INPUT_LIMIT + local.OUTPUT_LIMIT
COUNT = 24
_SOURCES = (
    "docs/agent-research/skeptic-qualification-design.md", "scripts/qualify_skeptic.py",
    "scripts/skeptic_local.py", "scripts/skeptic_prompt.py", "tests/research_review_cases.py",
    "tests/skeptic_challenges.py", "tests/skeptic_key.py", "forven/research_missions/skeptic_judgment.py",
)


def write_new(path: Path, value: object) -> None:
    """Exclusive creation is intentional. Never replace a previous trial."""
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, allow_nan=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _order(packets: dict[str, dict]) -> list[tuple[str, str]]:
    names = sorted(packets, key=lambda k: repo.digest(["blind-1", k]))
    return [(name, arm) for i, name in enumerate(names) for arm in (ARMS if i % 2 == 0 else ARMS[::-1])]


def calibration() -> tuple[dict, dict, dict]:
    from tests.research_review_cases import packet
    from tests.skeptic_challenges import challenges
    from tests.skeptic_key import KEY

    generated = challenges()
    if len(generated) != COUNT or set(generated) != set(KEY):
        raise ValueError("The frozen record list and answer key must agree.")
    packets, records = {}, {}
    for name, (plan, report) in generated.items():
        data = packet(name, plan, report)
        expected = KEY[name]
        # A wrong control invalidates the experiment. Do not open the model.
        control = protocol.simulate(data, timeout=5)
        protocol.validate(data, control)
        flags = [f"{item['code']}:{judge.references(data, item['evidence_ids'])}"
                 for item in control["findings"] if item["severity"] == "material"]
        if (sorted(flags) != sorted(expected["flags"]) or expected["outcome"] != report["conclusion"]
                or sorted(judge._notes(data)) != sorted(expected["notes"])):
            raise ValueError(f"Control diverged from the independently specified case {name}.")
        judge.validate(data, expected, conclusion=report["conclusion"])
        packets[name] = data
        records[name] = {
            "subject": data["subject"], "packet": repo.digest(data), "gold": repo.digest(expected),
            "baseline": {"outcome": report["conclusion"], "flags": flags},
            "inputs": {arm: hashlib.sha256(question(data, labels=arm == ARMS[1]).encode()).hexdigest() for arm in ARMS},
        }
    if any(len({row["inputs"][arm] for row in records.values()}) != COUNT for arm in ARMS):
        raise ValueError("Two records present the same measurements to the reviewer.")
    frozen = {
        "version": 1, "build": local.BUILD, "model": local.MODEL, "pinned_sha256": local.PIN,
        "per_call": {"max_input": local.INPUT_LIMIT, "max_output": local.OUTPUT_LIMIT,
                     "max_seconds": local.DEADLINE_SECONDS, "max_provider_microusd": 0},
        "max_calls": 2 * COUNT, "max_total_tokens": 2 * COUNT * LIMIT,
        "grammar_sha256": hashlib.sha256(GRAMMAR.encode()).hexdigest(),
        "sources": {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in _SOURCES},
        "records": records, "order": [list(slot) for slot in _order(packets)],
    }
    return frozen, packets, KEY


def assess(result: local.Metered, data: dict, expected: dict) -> dict:
    """Retain mistakes as mistakes. Never give the model a correction turn."""
    usage = {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
             "elapsed_ms": result.elapsed_ms, "provider_microusd": 0}
    try:
        parsed = judge.decode(result.text)
    except Blocked:
        return {"usage": usage, "response": None, "accepted": False}
    # Retain only short structured claims. Unexpected prose stays outside the log.
    if any(len(tag) > 48 or not tag.replace("_", "").replace(":", "").isalpha()
           for tag in parsed["flags"] + parsed["notes"]):
        return {"usage": usage, "response": None, "accepted": False}
    try:
        judge.validate(data, parsed, conclusion=expected["outcome"])
        accepted = True
    except Blocked:
        accepted = False
    return {"usage": usage, "response": parsed, "accepted": accepted}


def run(directory: Path, root: Path, frozen: dict, packets: dict, key: dict) -> None:
    if _read(directory / "freeze.json") != frozen:
        raise ValueError("The inputs, limits or source changed. This run cannot start.")
    journal = directory / "calls"
    journal.mkdir()
    for number, (name, arm) in enumerate(_order(packets), start=1):
        prompt = question(packets[name], labels=arm == ARMS[1])
        receipt = {"slot": number, "name": name, "arm": arm, "max_tokens": LIMIT,
                   "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()}
        if receipt["prompt_sha256"] != frozen["records"][name]["inputs"][arm]:
            raise ValueError("Input digest changed.")
        write_new(journal / f"{number:02}-request.json", receipt)
        try:
            output = local.infer(root, prompt, GRAMMAR, timeout=local.DEADLINE_SECONDS)
        except local.LocalFailure:
            # Do not guess whether tokens were generated, transfer or reuse them.
            outcome = {"usage": None, "response": None, "accepted": False}
        else:
            outcome = assess(output, packets[name], key[name])
        write_new(journal / f"{number:02}-result.json", {"request": repo.digest(receipt), **outcome})
        print(f"Recorded {number} of {len(frozen['order'])}. Receipt confirmed: {bool(outcome['usage'])}.", flush=True)


def score(directory: Path, frozen: dict, packets: dict, key: dict) -> dict[str, Any]:
    if _read(directory / "freeze.json") != frozen:
        raise ValueError("Scoring requires the exact freeze.")
    expected_files = {
        f"{slot:02}-{suffix}.json" for slot in range(1, len(frozen["order"]) + 1) for suffix in ("request", "result")
    }
    if {path.name for path in (directory / "calls").iterdir()} != expected_files:
        raise ValueError("The call journal is incomplete or contains unexpected records.")
    by_arm = {arm: Counter() for arm in ARMS}
    reports = {}
    for number, (name, arm) in enumerate(_order(packets), start=1):
        receipt = _read(directory / "calls" / f"{number:02}-request.json")
        result = _read(directory / "calls" / f"{number:02}-result.json")
        if (receipt != {"slot": number, "name": name, "arm": arm, "max_tokens": LIMIT,
                        "prompt_sha256": frozen["records"][name]["inputs"][arm]}
                or set(result) != {"request", "usage", "response", "accepted"}
                or type(result["accepted"]) is not bool or result["request"] != repo.digest(receipt)):
            raise ValueError("Mismatched request or effort.")
        stats = by_arm[arm]
        stats["cases"] += 1
        stats["accepted"] += int(result["accepted"])
        stats["malformed"] += int(result["response"] is None)
        usage = result["usage"]
        if usage is not None:
            if (not isinstance(usage, dict)
                    or set(usage) != {"input_tokens", "output_tokens", "elapsed_ms", "provider_microusd"}
                    or any(type(value) is not int for value in usage.values())
                    or not 0 < usage["input_tokens"] <= local.INPUT_LIMIT
                    or not 0 < usage["output_tokens"] <= local.OUTPUT_LIMIT
                    or not 0 <= usage["elapsed_ms"] <= 1000 * local.DEADLINE_SECONDS or usage["provider_microusd"] != 0):
                raise ValueError("Out of bounds usage.")
            stats.update(usage)
        else:
            stats["held_tokens"] += LIMIT
            stats["missing_receipts"] += 1
        response = result["response"] or {"outcome": None, "flags": [], "notes": []}
        if result["response"] is not None:
            if not usage or not isinstance(result["response"], dict):
                raise ValueError("A response requires a matching usage record.")
            replay = assess(local.Metered(json.dumps(response), usage["input_tokens"], usage["output_tokens"],
                                          usage["elapsed_ms"]), packets[name], key[name])
            if replay["accepted"] != result["accepted"] or replay["response"] != response:
                raise ValueError("The decision does not match the original critique.")
        elif result["accepted"]:
            raise ValueError("A missing response cannot pass.")
        stats["correct_outcomes"] += int(response["outcome"] == key[name]["outcome"])
        stats["exact_material_reviews"] += int(
            response["outcome"] == key[name]["outcome"] and sorted(response["flags"]) == sorted(key[name]["flags"])
        )
        for field in ("flags", "notes"):
            wanted = Counter(key[name][field])
            found = Counter(response[field])
            stats[f"expected_{field}"] += wanted.total()
            stats[f"correct_{field}"] += (wanted & found).total()
            stats[f"missed_{field}"] += (wanted - found).total()
            stats[f"unsupported_{field}"] += (found - wanted).total()
            if result["accepted"]:
                stats[f"accepted_{field}"] += (wanted & found).total()
        reports.setdefault(name, {"key": key[name]})[arm] = result
    candidate = by_arm["with_checks"]
    qualified = candidate["accepted"] == candidate["cases"] and not candidate["missing_receipts"]
    return {
        "freeze_sha256": repo.digest(frozen), "control_records_verified": len(key),
        "candidate_passed_judgment_and_receipts": qualified,
        "additional_information": "Every secondary observation has a direct deterministic verifier.",
        "model_enforcement": False, "operator_interventions": 0, "provider_retries": 0,
        "totals": by_arm, "cases": reports,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("freeze", "run", "score"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--artifacts", type=Path, help="Folder containing the pinned build and GGUF")
    args = parser.parse_args()
    frozen, packets, key = calibration()
    if args.stage == "freeze":
        args.directory.mkdir()
        write_new(args.directory / "freeze.json", frozen)
        print("Frozen", repo.digest(frozen))
    elif args.stage == "run":
        if not args.artifacts:
            parser.error("The pinned local model artifacts are required.")
        run(args.directory, args.artifacts, frozen, packets, key)
    else:
        report = score(args.directory, frozen, packets, key)
        write_new(args.directory / "score.json", report)
        print(json.dumps(report["totals"]))


if __name__ == "__main__":
    main()
