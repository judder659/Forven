"""Inspect a local paper staging candidate without starting Forven or granting authority.

Run python -B -m scripts.paper_runtime_preflight --revision FULL_SHA from the source
checkout. Optional evidence paths are read only. Exit 1 for invalid revisions or 2
for an incomplete handoff. Independent decisions remain outside this script.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess

from scripts import verify_paper_pilot, verify_release_frontend, verify_release_soak

ROOT = Path(__file__).resolve().parents[1]


def _source(root: Path, revision: str) -> str | None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "--no-optional-locks", *args], cwd=root, stderr=subprocess.DEVNULL, text=True,
        ).strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != root.resolve():
        return "Run from the candidate checkout, outside any nested source copy."
    if git("rev-parse", "HEAD") != revision:
        return "The checkout does not match the requested commit."
    if git("status", "--porcelain", "--untracked-files=all"):
        return "Freeze the combined candidate. Tracked or untracked changes remain."
    return None


def _soak(directory: Path, revision: str) -> str | None:
    """Check the launcher's report against the independently verified sample stream."""
    log, report = directory / "soak.jsonl", directory / "report.json"
    if not all(p.is_file() and not p.is_symlink() for p in (log, report)):
        return "Supply the official launcher directory containing report.json and soak.jsonl."
    saved = json.loads(report.read_text(encoding="utf-8"))
    if not isinstance(saved, dict) or saved.get("revision") != revision:
        return "The soak report does not identify the requested revision."
    metrics = verify_release_soak.verify(log, revision)
    if not metrics["complete"] or saved.get("status") != "complete":
        return "The official 24-hour run is incomplete. Retain its evidence and follow the release guide."
    if type(saved.get("exit_code")) is not int or saved["exit_code"] != 0 or saved.get("metrics") != metrics:
        return "The launcher exit or metrics disagree with the verified soak."
    with log.open("rb") as stream:
        if saved.get("sha256") != hashlib.file_digest(stream, "sha256").hexdigest():
            return "The soak log digest differs from the launcher's report."
    times = [saved.get(key) for key in ("process_started", "process_ended", "process_duration_s")]
    if any(type(t) not in (int, float) or not math.isfinite(t) for t in times):
        return "The launcher did not record a valid process lifetime."
    start, end, duration = times
    if (duration < verify_release_soak.DURATION or metrics["elapsed_s"] > duration + 0.005
            or not start <= metrics["start"] <= metrics["last_sample"] <= end):
        return "The verified samples do not fit a complete uninterrupted launcher run."
    return None


def inspect(
    revision: str, *, soak: Path | None = None, frontend: Path | None = None, paper_pilot: Path | None = None,
) -> dict:
    """Report evidence boundaries. No operator profile or release approval is inferred."""
    blocked: dict[str, str] = {}
    checked: dict[str, str] = {}
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("A full lowercase revision is required.")
    try:
        reason = _source(ROOT, revision)
        if reason:
            blocked["source"] = reason
        else:
            checked["source"] = "Clean checkout at the requested commit."
    except (OSError, subprocess.CalledProcessError, ValueError):
        blocked["source"] = "Could not verify the local Git checkout."
    if soak is None:
        blocked["soak"] = "No official uninterrupted 24-hour launcher evidence supplied."
    else:
        try:
            reason = _soak(soak, revision)
            if reason:
                blocked["soak"] = reason
            else:
                checked["soak"] = "Official verifier, revision, launcher lifetime, exit, metrics and log digest agree."
        except (OSError, ValueError, OverflowError, RecursionError):
            blocked["soak"] = "Invalid stability evidence. Run scripts/verify_release_soak.py on the original log."
    if frontend is None:
        blocked["frontend"] = "No packaged frontend supplied for static asset verification."
    else:
        try:
            pages, scripts, assets = verify_release_frontend.verify(frontend)
            checked["frontend"] = f"Packaged content only. Checked {pages} pages, {scripts} scripts and {assets} assets."
        except (OSError, ValueError, OverflowError, RecursionError):
            blocked["frontend"] = "Packaged asset verification failed. Review scripts/verify_release_frontend.py."
    try:
        if paper_pilot is None or not paper_pilot.is_dir() or not any(paper_pilot.iterdir()):
            blocked["pilot"] = "No separate seven-day integrated paper exercise supplied."
        elif paper_pilot.is_symlink():
            blocked["pilot"] = "Supply the original integrated exercise directory."
        elif soak and soak.exists() and paper_pilot.samefile(soak):
            blocked["pilot"] = "The release soak cannot double as the seven-day paper exercise."
        else:
            run = verify_paper_pilot.verify(paper_pilot, revision)
            if run["mode"] != "sustained" or run["revision"] != revision or run["elapsed_s"] < 7 * 86400:
                raise ValueError("Incomplete paper exercise")
            checked["pilot"] = "Seven-day runtime evidence verified. Independently review workload, faults and handback."
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError):
        blocked["pilot"] = "Invalid or incomplete seven-day evidence. Check the original run with scripts.verify_paper_pilot."
    return {
        "revision": revision, "decision": "hold", "checked": checked, "blocked": blocked,
        "independent_review_required": {
            "freeze": "Confirm D, phase demonstrations, build and dependency hashes, CI and Windows results on this commit.",
            "soak": "Review stderr, memory trend and filter latency against the base build.",
            "pilot": "Verify seven days on this commit and a separate profile, fault evidence, weekly outcomes and reconciled receipts.",
            "reviewer": "Verify S6 for the effective route, independent value, usage and service rehearsal. Scores alone cannot qualify it.",
            "handback": "Independently verify Stop, owner handback, pending effects, backup, restore and Directed restart.",
            "ui": "Bind artifacts to this commit and verify Svelte, frontend tests, both Playwright projects and operator readbacks.",
            "decision": "Record gate R for the proposed scope. Local opt-in remains a separate operator decision.",
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--soak", type=Path)
    parser.add_argument("--frontend", type=Path)
    parser.add_argument("--paper-pilot", type=Path, help="Original seven-day integrated paper exercise directory")
    args = parser.parse_args(argv)
    try:
        result = inspect(**vars(args))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, indent=2))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
