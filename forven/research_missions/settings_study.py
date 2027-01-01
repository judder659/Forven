"""One fixed, operator-directed settings study. No access to the operator's profile."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from forven.creation_trials import preview_fingerprint
from forven.research_missions import repository as repo
from forven.research_missions import settings_study_replay as replay
from forven.research_missions.models import Blocked, SettingsStudy
from forven.work_budget import WorkDeadlineExceeded, check_work_budget, remaining_time

CLAIM = ("Raising the limit to four queued or running ideas improves throughput by at least 10% "
         "with one Strategy Developer, within workload limits.")
CONTROL = "The same headless worker and workload with a limit of two queued or running ideas."
SETTING = "research_settings.strategy_creation_max_in_flight"
_PACKAGE = Path(__file__).resolve().parents[1]
_WORKER = "research_missions/settings_study_worker.py"
_SOURCES = (
    "research_missions/settings_study.py", "research_missions/settings_study_replay.py", _WORKER,
    "research_missions/declarations.py", "research_missions/models.py", "research_missions/creation_status.py",
    "api_core.py", "settings_apply.py", "research_contract.py", "strategy_creation.py", "creation_markets.py",
    "creation_research.py", "system_mode_policy.py", "brain.py", "db.py", "agent_claims.py", "creation_trials.py",
    "runtime_worker.py", "agents/runner.py", "agent_context.py", "agent_queue.py", "roster.py", "system_pause.py",
    "config.py", "strategies/candidate_checks.py", "discovery.py", "strategy_diversity.py",
)


def _code_digest(root: Path) -> str:
    try:
        return repo.digest({name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in _SOURCES})
    except OSError as exc:
        raise Blocked("inputs_changed", "The installed settings replay code cannot be verified.") from exc


def _scope(code_digest: str) -> dict:
    tapes = [replay.workload(i) for i in range(len(replay.ORDER))]
    return {
        "subject": "setting", "source": "synthetic", **SettingsStudy().model_dump(), "claim": CLAIM, "control": CONTROL,
        "control_params": {SETTING: 2}, "params": {SETTING: 4}, "metric": "distinct_valid_per_hour",
        "minimum_gain_pct": replay.MIN_GAIN_PCT, "minimum_valid": replay.MIN_VALID, "repeats": 2,
        "limits": dict(replay.LIMITS), "code_digest": code_digest, "data_digest": repo.digest(tapes),
        "worker_policy": dict(replay.WORKER_POLICY),
        "resources": {"host_slots": replay.HOST_SLOTS, "daily_budget": replay.DAILY,
                      "spend_cap_microusd": replay.SPEND_CAP, "tick_minutes": replay.TICK_MIN,
                      "scan_minutes": replay.SCAN_MIN, "outside_idea_share_pct": 0},
        "workloads": [
            {"scenario": t["scenario"], "leg": t["leg"], "digest": repo.digest(t),
             "attempts": len(t["queue"]), "writer_ms_per_claim": t["writer_ms_per_claim"]}
            for t in tapes
        ],
        "quality": "Count each distinct supported or rejected idea with at least 10 paired observations once.",
        "simulation": ("One Strategy Developer runs one idea at a time on a four-slot host. "
                       "The scheduler admits ideas every 15 minutes. The worker takes the oldest waiting idea "
                       "at each tick or completion. Replies, service times and costs are synthetic. "
                       "Scans every five minutes wait for simultaneous claims on a shared writer."),
        "primary": "Require at least 10% more valid results per active hour on every queue, including confirmation.",
        "rollback": "Restore two in the disposable profile and check the effective limit after restart.",
        "stop": ("Stop after two primary and two confirmation pairs. All four queues were seen during development. "
                 "No tuning or extra attempts."),
    }


def rule_digest() -> str:
    return repo.digest(_scope(_code_digest(_PACKAGE)))


def _timestamp(as_of: str) -> None:
    try:
        if datetime.fromisoformat(as_of).tzinfo is None:
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise Blocked("inputs_changed", "The replay needs a declaration time with an offset.") from exc


def build_plan(*, as_of: str, study: SettingsStudy | None = None) -> dict:
    """Bind the complete permitted workload before running either scheduler."""
    if study is not None and (not isinstance(study, SettingsStudy) or study != SettingsStudy()):
        raise Blocked("scope_changed", "Only the two-to-four replay is supported.")
    _timestamp(as_of)
    scope = _scope(_code_digest(_PACKAGE))
    return {**scope, "rule_digest": repo.digest(scope), "as_of": as_of, "cutoff": as_of, "prior_evidence_ids": []}


def _digest(value: object) -> str:
    try:
        return repo.digest(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise Blocked("inputs_changed", "The saved settings evidence is malformed.") from exc


def _verify_plan(plan: dict, digest: str, code_digest: str) -> None:
    invalid = Blocked("inputs_changed", "The settings declaration, code or replay inputs changed.")
    if (not isinstance(plan, dict) or _digest(plan) != digest
            or not isinstance(code_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", code_digest)):
        raise invalid
    _timestamp(plan.get("as_of"))
    prior = plan.get("prior_evidence_ids")
    if not isinstance(prior, list) or not all(isinstance(item, str) for item in prior):
        raise invalid
    scope = _scope(code_digest)
    expected = {**scope, "rule_digest": repo.digest(scope), "as_of": plan.get("as_of"),
                "cutoff": plan.get("as_of"), "prior_evidence_ids": prior}
    if "declaration" in plan:
        from forven.research_missions.declarations import declare

        expected["declaration"] = declare(expected)
    if _digest(expected) != digest:
        raise invalid


def verify_policy(plan: dict) -> None:
    revalidate(plan, expected_digest=_digest(plan))


def revalidate(plan: dict, *, expected_digest: str) -> None:
    _verify_plan(plan, expected_digest, _code_digest(_PACKAGE))


def _receipt(index: int, digest: str, pair: dict | None = None) -> dict:
    scenario, leg = replay.ORDER[index]
    identity = {"plan_digest": digest, "scenario": scenario, "leg": leg}
    tape = replay.workload(index)
    expected = {"baseline": replay.replay(tape, 2), "variant": replay.replay(tape, 4), "restored_limit": 2}
    if pair is not None and _digest(pair) != _digest(expected):
        raise Blocked("implementation_defect", "The worker evidence does not match the paired replay and rollback.")
    body = {"preview_id": preview_fingerprint("mission_settings", identity), **identity,
            "workload_digest": repo.digest(tape), **(expected if pair is None else pair)}
    return {**body, "receipt_digest": repo.digest(body)}


def verify_previews(completed: list[dict], digest: str) -> None:
    """Validate every metric and rollback as well as the ordered, digest-bound prefix."""
    if (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or not isinstance(completed, list) or len(completed) > len(replay.ORDER)
            or any(_digest(row) != _digest(_receipt(i, digest)) for i, row in enumerate(completed))):
        raise Blocked("inputs_changed", "The saved replays do not match the declared queues, order or observations.")


def report_from_receipts(plan: dict, completed: list[dict], digest: str) -> dict:
    """Pure verification and classification. Never rerun the scheduler to publish evidence."""
    _verify_plan(plan, digest, plan.get("code_digest") if isinstance(plan, dict) else "")
    verify_previews(completed, digest)
    if len(completed) != len(replay.ORDER):
        raise Blocked("preview_unknown", "All four matched settings replays are required.")
    return {
        **replay.classify(completed), "subject": "setting", "source": "synthetic", "simulated": True,
        "worker_policy": dict(plan["worker_policy"]), "resources": dict(plan["resources"]),
        "previews": deepcopy(completed), "preview_trials": 2, "simulation_count": 2 * len(completed),
        "rollback_verified": True,
    }


def _copy_package(source: Path, target: Path) -> None:
    """Copy only package code. Never traverse personal strategy trees or copy local data."""
    check_work_budget()
    target.mkdir()
    for item in source.iterdir():
        if item.name in {"custom", "imported"} or item.is_symlink():
            continue
        if item.suffix == ".py" and item.is_file():
            shutil.copyfile(item, target / item.name)
        elif item.is_dir() and (item / "__init__.py").is_file():
            _copy_package(item, target / item.name)


def _invoke(root: Path, index: int, restart: bool, check: Callable[[], None]) -> dict:
    work = root / f"pair-{index}"
    home = work / ("restored" if restart else "profile")
    env = {
        **{k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
        **{k: str(work) for k in ("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "APPDATA", "LOCALAPPDATA",
                                   "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")},
        **{k: "1" for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")},
        "FORVEN_HOME": str(home), "FORVEN_DATA_DIR": str(home / "data"),
        "FORVEN_REPO_RESULTS_DIR": str(home / "results"), "FORVEN_DEFAULT_SEED_DATA": "",
        "FORVEN_EXECUTION_MODE": "paper", "FORVEN_ALLOW_MAINNET": "0", "FORVEN_ALLOW_PROPR_LIVE": "0",
        "FORVEN_PROPR_ENABLED": "0", "FORVEN_API_CONTROL_PLANE_ONLY": "1", "FORVEN_SUPERVISED_PAPER": "1",
        "LANG": "C.UTF-8", "TZ": "UTC",
    }
    command = [sys.executable, "-I", "-B", str(root / "forven" / _WORKER), str(index), "restart" if restart else "run"]
    check()
    end = time.monotonic() + 60
    with subprocess.Popen(
        command, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            while True:
                try:
                    output, _ = process.communicate(timeout=remaining_time(.5))
                    break
                except subprocess.TimeoutExpired:
                    check()
                    if time.monotonic() >= end:
                        raise WorkDeadlineExceeded()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    check()
    if not process.returncode:
        try:
            result = json.loads(output)
            if isinstance(result, dict):
                return result
        except (ValueError, RecursionError):
            pass
    raise Blocked("implementation_defect", "Could not verify the disposable worker's settings, claims or rollback.")


def execute(
    plan: dict, *, expected_digest: str, boundary: Callable[[], None],
    record_preview: Callable[[dict], None] | None = None, completed: list[dict] | None = None,
    check_active: Callable[[], None] | None = None,
) -> dict:
    """Start only missing pairs. A fresh interpreter verifies each rolled-back variant."""
    def check() -> None:
        check_work_budget()
        if check_active:
            check_active()

    check()
    revalidate(plan, expected_digest=expected_digest)
    saved = [] if completed is None else deepcopy(completed)
    verify_previews(saved, expected_digest)
    if len(saved) < len(replay.ORDER):
        with tempfile.TemporaryDirectory(prefix="forven-settings-") as directory:
            root = Path(directory).resolve()
            if getattr(sys, "frozen", False):
                raise Blocked("unavailable", "This installation cannot launch an isolated Python replay.")
            try:
                _copy_package(_PACKAGE, root / "forven")
            except WorkDeadlineExceeded:
                raise
            except OSError as exc:
                raise Blocked("unavailable", "Cannot prepare the disposable replay code.") from exc
            if _code_digest(root / "forven") != plan["code_digest"]:
                raise Blocked("inputs_changed", "The disposable worker code has changed.")
            for index in range(len(saved), len(replay.ORDER)):
                (root / f"pair-{index}").mkdir()
                check()
                revalidate(plan, expected_digest=expected_digest)
                boundary()
                pair = _invoke(root, index, False, check)
                restored = _invoke(root, index, True, check)
                if set(pair) != {"baseline", "variant"} or set(restored) != {"restored_limit"}:
                    raise Blocked("implementation_defect", "The worker returned incomplete replay evidence.")
                row = _receipt(index, expected_digest, {**pair, **restored})
                saved.append(row)
                if record_preview is not None:
                    record_preview(deepcopy(row))
    check()
    revalidate(plan, expected_digest=expected_digest)
    return report_from_receipts(plan, saved, expected_digest)
