"""Artificial evidence only. Never use test records as operational evidence."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
from typing import Callable

import pytest

from scripts import run_paper_pilot as launcher, verify_paper_pilot as verifier

SHA = "a" * 40
RUN = "b" * 32
STAMP = datetime(2020, 1, 1, 23, 55, tzinfo=timezone.utc)
WORKLOAD = "scripts/paper_pilot_workload.py"
BODY = b"# Verifier test only"


@pytest.fixture
def candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """A disposable local object database, separate from the application repository."""
    repo = tmp_path / "candidate"
    (repo / "scripts").mkdir(parents=True)
    (repo / WORKLOAD).write_bytes(BODY)
    monkeypatch.setattr(verifier, "ROOT", repo)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(key, raising=False)

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args], cwd=repo, text=True,
        ).strip()

    git("init", "--quiet")
    git("add", WORKLOAD)
    return git("commit-tree", git("write-tree"), "-m", "test fixture")


def _fixture(folder: Path, *, revision: str = SHA, change: Callable[[dict], None] | None = None) -> dict:
    sustained = revision != SHA
    source = folder / f"work-{RUN}" / "source"
    (source / "scripts").mkdir(parents=True)
    (source / WORKLOAD).write_bytes(BODY)
    identity = {"run_id": RUN, "revision": revision, "mode": "sustained" if sustained else "smoke"}
    count = 7 * 24 * 60 + 6 if sustained else 2
    step = 60 if sustained else 1
    path = folder / "pilot.jsonl"
    with path.open("wb") as stream:
        for seq in range(count):
            last = seq + 1 == count
            elapsed = seq * step
            released = STAMP.timestamp() + elapsed
            hour, remainder = divmod(int(released) % 86400, 3600)
            days = 21 + (elapsed + 86100) // 86400
            closes = sum(hour >= h for h in (4, 4, 16, 16)) + sum(
                hour > h or (hour == h and remainder >= 1200) for h in (4, 16))
            sample = {
                **identity, "seq": seq, "at": released, "elapsed_s": elapsed,
                "event": "handback" if last else "sample", "runner": "completed" if seq % 5 == 0 else "waiting",
                "released_at": released, "checked_at": released - elapsed % 300,
                "tape_start": STAMP.replace(hour=0, minute=0).timestamp() - 21 * 86400,
                "restored": last or seq == 0 or seq % 1440 == 5, "outcome": "persisted" if sustained and last else "pending",
                "paper_id": "c" * 32, "comparison_id": "d" * 32, "created_at": STAMP.isoformat(),
                "rss": 123, "cpu_s": seq, "read_ms": 45, "db_bytes": 1234, "wal_bytes": 0,
                "calls": 1, "tokens": 16, "microusd": 0, "active": int(not last), "debits": 2,
                "ticks": days * 72 + 3 * (hour + 1), "trades": days * 6 + closes,
            }
            if change:
                change(sample)
            stream.write(json.dumps(sample).encode() + b"\n")
    state = {
        **identity, "started": STAMP.timestamp() - 10, "ended": STAMP.timestamp() + (count - 1) * step + 1,
        "duration_s": (count - 1) * step + 11, "exit_code": 0, "status": "recorded",
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "source_sha256": verifier.source_digest(source),
    }
    (folder / "report.json").write_text(json.dumps(state))
    return state


def test_smoke_never_counts_as_sustained(tmp_path: Path) -> None:
    _fixture(tmp_path)
    report = verifier.verify(tmp_path, SHA, smoke=True)
    assert report["review_required"] and report["outcome"] == "pending"
    with pytest.raises(ValueError, match="mode"):
        verifier.verify(tmp_path, SHA)
    with pytest.raises(ValueError, match="revision"):
        verifier.verify(tmp_path, "e" * 40, smoke=True)


def test_sustained_format_still_requires_review(tmp_path: Path, candidate: str) -> None:
    _fixture(tmp_path, revision=candidate)
    report = verifier.verify(tmp_path, candidate)
    assert report["samples"] == 10086
    assert report["startup_s"] == 10
    assert report["review_required"] and report["elapsed_s"] > verifier.WEEK
    assert report["outcome"] == "persisted" and report["peak_rss"] == 123


@pytest.mark.parametrize("bad", [
    {"runner": "failed"}, {"seq": 3}, {"microusd": 1}, {"microusd": False}, {"active": 1},
    {"tokens": 0}, {"calls": 2}, {"ticks": 1}, {"trades": 125}, {"restored": False}, {"event": "sample"},
    {"run_id": "d" * 32}, {"comparison_id": "e" * 32}, {"paper_id": "f" * 32}, {"elapsed_s": 100},
    {"elapsed_s": 0}, {"at": STAMP.timestamp() + 100}, {"read_ms": float("nan")}, {"outcome": "persisted"},
])
def test_rehashed_invalid_sample_is_rejected(tmp_path: Path, bad: dict) -> None:
    _fixture(tmp_path, change=lambda row: row.update(bad) if row["seq"] else None)
    with pytest.raises(ValueError):
        verifier.verify(tmp_path, SHA, smoke=True)


@pytest.mark.parametrize("bad", [
    {"exit_code": False}, {"exit_code": 1}, {"duration_s": 500}, {"status": "incomplete"}, {"sha256": "0" * 64},
])
def test_apparent_completion_cannot_mask_failed_launch(tmp_path: Path, bad: dict) -> None:
    report = _fixture(tmp_path)
    (tmp_path / "report.json").write_text(json.dumps({**report, **bad}))
    with pytest.raises(ValueError):
        verifier.verify(tmp_path, SHA, smoke=True)


def test_monitoring_gap_fails_even_if_elapsed_matches(tmp_path: Path, candidate: str) -> None:
    def gap(row: dict) -> None:
        if row["seq"] == 2:
            row["at"] += 1
            row["elapsed_s"] += 1

    _fixture(tmp_path, revision=candidate, change=gap)
    with pytest.raises(ValueError, match="interruption"):
        verifier.verify(tmp_path, candidate)


def test_source_change_rejects_otherwise_valid_log(tmp_path: Path) -> None:
    _fixture(tmp_path)
    (tmp_path / f"work-{RUN}" / "source" / "extra.py").write_text("# changed")
    with pytest.raises(ValueError, match="source"):
        verifier.verify(tmp_path, SHA, smoke=True)


def test_sustained_sources_bound_to_commit_even_when_rehashed(tmp_path: Path, candidate: str) -> None:
    (verifier.ROOT / WORKLOAD).write_bytes(b"# uncommitted")
    snapshot = tmp_path / "copy"
    launcher._snapshot(verifier.ROOT, snapshot, False, candidate)
    assert (snapshot / WORKLOAD).read_bytes() == BODY
    report = _fixture(tmp_path, revision=candidate)
    source = tmp_path / f"work-{RUN}" / "source"
    (source / WORKLOAD).write_bytes(b"# modified")
    report["source_sha256"] = verifier.source_digest(source)
    (tmp_path / "report.json").write_text(json.dumps(report))
    with pytest.raises(ValueError, match="candidate commit"):
        verifier.verify(tmp_path, candidate)


def test_excessive_unobserved_startup_rejected(tmp_path: Path) -> None:
    report = _fixture(tmp_path)
    report["started"] -= 3600
    report["duration_s"] += 3600
    (tmp_path / "report.json").write_text(json.dumps(report))
    with pytest.raises(ValueError, match="startup"):
        verifier.verify(tmp_path, SHA, smoke=True)


@pytest.mark.parametrize(("key", "seq", "delta"), [
    ("ticks", 5, -3), ("ticks", 4, 3), ("trades", 245, -2), ("trades", 264, 1),
    ("released_at", 3, -120), ("released_at", 3, 1),
])
def test_replay_progress_checked_each_release(
    tmp_path: Path, candidate: str, key: str, seq: int, delta: int,
) -> None:
    def corrupt(row: dict) -> None:
        if row["seq"] == seq:
            row[key] += delta

    _fixture(tmp_path, revision=candidate, change=corrupt)
    with pytest.raises(ValueError, match="replay"):
        verifier.verify(tmp_path, candidate)


@pytest.mark.parametrize(("seq", "runner", "lag"), [(1, "completed", 0), (2, "waiting", 1), (5, "waiting", 300)])
def test_cadence_requires_the_actual_five_minute_receipt(
    tmp_path: Path, candidate: str, seq: int, runner: str, lag: int,
) -> None:
    def corrupt(row: dict) -> None:
        if row["seq"] == seq:
            row.update(runner=runner, checked_at=row["at"] - lag)

    _fixture(tmp_path, revision=candidate, change=corrupt)
    with pytest.raises(ValueError, match="coordinator"):
        verifier.verify(tmp_path, candidate)


def test_missing_utc_restore_rejected(tmp_path: Path, candidate: str) -> None:
    _fixture(tmp_path, revision=candidate, change=lambda row: row.update(restored=False) if row["seq"] == 5 else None)
    with pytest.raises(ValueError, match="UTC daily"):
        verifier.verify(tmp_path, candidate)


def test_truncated_sample_rejected(tmp_path: Path) -> None:
    _fixture(tmp_path)
    path = tmp_path / "pilot.jsonl"
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError, match="sample"):
        verifier.verify(tmp_path, SHA, smoke=True)


def test_never_start_on_known_profile_or_dirty_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_HOME", str(tmp_path))
    with pytest.raises(ValueError, match="outside"):
        launcher.run(tmp_path / "operator", SHA, smoke=True)
    monkeypatch.delenv("FORVEN_HOME")
    monkeypatch.setattr(launcher.subprocess, "check_output", lambda cmd, **kwargs: SHA if "rev-parse" in cmd else b"?? new")
    with pytest.raises(ValueError, match="clean"):
        launcher.run(tmp_path / "evidence", SHA)
    assert not (tmp_path / "operator").exists() and not (tmp_path / "evidence").exists()


def test_only_isolated_environment_passed_to_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_HOME", "unused")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "never-copy")
    monkeypatch.setenv("OPENAI_API_KEY", "never-copy")
    monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", "never-copy")
    env = launcher._environment(tmp_path)
    assert not any("KEY" in key or "never-copy" in value for key, value in env.items())
    assert env["FORVEN_EXECUTION_MODE"] == "paper"
    assert env["FORVEN_ALLOW_MAINNET"] == env["FORVEN_ALLOW_PROPR_LIVE"] == "0"
    assert env["FORVEN_HOME"] == str(tmp_path / "profile")
    assert env["HOME"] != env["FORVEN_HOME"]


def test_paper_feed_releases_only_mature_events_and_respects_frozen_week(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This test clock checks replay logic. No launcher and no qualifying evidence."""
    from datetime import timedelta

    from forven import db, system_pause
    from forven.research_missions import policy, research_pilot as pilot, research_policy as grants
    from scripts.paper_pilot_workload import Tape
    from tests.test_research_policy import FLAGS

    for flag in FLAGS:
        monkeypatch.setenv(flag, "1")
    for flag in ("FORVEN_ALLOW_MAINNET", "FORVEN_ALLOW_PROPR_LIVE", "FORVEN_RESEARCH_RUNTIME"):
        monkeypatch.setenv(flag, "0")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    day = STAMP.replace(hour=0, minute=0)
    at = STAMP
    monkeypatch.setattr(policy, "now", lambda: at.isoformat(timespec="microseconds"))
    with db.get_db_immediate() as conn:
        tape = Tape(conn, day)
        conn.execute("INSERT INTO agents(id,name,role,enabled) VALUES ('quant-researcher','Paper','Research',1)")
        assert not conn.execute("SELECT 1 FROM trades").fetchone()
        tape.release(conn, at)
        before = tape.counts.copy()
        tape.release(conn, at)
        assert before == tape.counts
        assert not conn.execute("SELECT 1 FROM trades WHERE closed_at>?", (at.isoformat(),)).fetchone()
    system_pause.set_system_mode("auto")
    pilot.change(grants.Change(expected_version=0, mode="autonomous", grant={
        "expires_at": (at + timedelta(days=10)).isoformat(), "scopes": ["paper_gap"],
        "max_experiments": 1, "concurrency": 1,
    }))
    key = pilot.cycle(pilot.Cycle(expected_version=1))["id"]
    assert key
    for at in [day + timedelta(days=8, seconds=-30), day + timedelta(days=8)]:
        with db.get_db_immediate() as conn:
            tape.release(conn, at)
        assert not pilot.cycle(pilot.Cycle(expected_version=1))["id"]
        detail = pilot.detail(key)
        if at.hour:
            assert detail["state"] == "dispatched"
        else:
            assert detail["outcome"] == "persisted" and len(detail["alternatives"]["options"]) == 3
    assert tape.counts["trades"] - before["trades"] == 42
    assert tape.counts["scanner_signal_results"] - before["scanner_signal_results"] >= 7 * 24 * 3


def test_block_ipv6_probe_and_record_outbound_attempts_without_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import paper_pilot_workload as child

    monkeypatch.setattr(child, "_NETWORK_ATTEMPTS", [])
    with pytest.raises(OSError):
        child._offline("socket.bind", (None, ("::1", 0)))
    assert not child._NETWORK_ATTEMPTS
    for event in ("socket.connect", "socket.getaddrinfo", "socket.bind", "socket.sendto", "socket.sendmsg"):
        with pytest.raises(RuntimeError):
            child._offline(event, (None, ("127.0.0.1", 1)))
        assert child._NETWORK_ATTEMPTS[-1] == event
