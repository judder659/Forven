"""Verify the archived blind comparison offline. Never call a model or change its result."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from forven.research_missions import repository as repo
from scripts import qualify_skeptic as trial
from scripts.skeptic_prompt import question
from scripts.skeptic_service_probe import render_question

ARCHIVE = trial.ROOT / "docs" / "agent-research" / "phase-2-audit"
FREEZE = "4a723e18b3758250232d4724d68cc734b009f50f4a89ba46cb427e86824091ab"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def journal_digest(path: Path) -> str:
    manifest = "".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  calls/{p.name}\n" for p in sorted(path.iterdir())
    )
    return hashlib.sha256(manifest.encode()).hexdigest()


def verify(archive: Path = ARCHIVE) -> dict:
    frozen = json.loads((archive / "freeze.json").read_text(encoding="utf-8"))
    scored = json.loads((archive / "score.json").read_text(encoding="utf-8"))
    _require(repo.digest(frozen) == FREEZE == scored["freeze_sha256"], "The protocol or score references changed.")
    current, packets, key = trial.calibration()
    measured = {}
    for line in (archive / "packets.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        name, evidence = record["name"], record["evidence"]
        _require(name not in measured and name in packets, "Unexpected or duplicate evidence.")
        measured[name] = evidence
        # Repairs to the actual scheduler and receipt checks changed the code
        # fingerprints after the trial started. Those fingerprints were never
        # model inputs. Retain the original packet bytes and check every fact.
        fingerprint = repo.digest(evidence)
        _require(fingerprint == frozen["records"][name]["packet"], "A measured evidence packet changed.")
        _require(evidence == {**packets[name], "code_digest": evidence["code_digest"]},
                 "The current exercise no longer reproduces the measured facts.")
        for arm in trial.ARMS:
            prompt = question(evidence, labels=arm == "with_checks")
            _require(hashlib.sha256(prompt.encode()).hexdigest() == frozen["records"][name]["inputs"][arm],
                     "A model input changed.")
            if arm == "with_checks":
                _require(render_question(json.loads(repo.encode(packets[name]))) == prompt,
                         "The service does not reproduce the candidate input.")
        current["records"][name]["packet"] = fingerprint
    _require(current == frozen and set(measured) == set(key), "The test sources, control, order or evidence changed.")

    with TemporaryDirectory(prefix="verify-skeptic-") as name:
        scratch = Path(name)
        calls = scratch / "calls"
        calls.mkdir()
        trial.write_new(scratch / "freeze.json", frozen)
        for i, (case, arm) in enumerate(frozen["order"], 1):
            request = {"slot": i, "name": case, "arm": arm, "max_tokens": trial.LIMIT,
                       "prompt_sha256": frozen["records"][case]["inputs"][arm]}
            trial.write_new(calls / f"{i:02}-request.json", request)
            trial.write_new(calls / f"{i:02}-result.json", scored["cases"][case][arm])
        trusted = (archive / "journal.sha256").read_text(encoding="utf-8").strip()
        _require(journal_digest(calls) == trusted, "The archived request or receipt bytes differ from the journal.")
        replay = trial.score(scratch, frozen, measured, key)
        _require(repo.encode(scored) == repo.encode(replay), "The score does not follow from the archived answers.")
    return replay["totals"]


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
