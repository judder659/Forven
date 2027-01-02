"""Grants and settlement on a temporary mainnet-shaped ledger with no venue or models."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forven import config, db
from forven.research_missions import availability, mainnet, mainnet_studies
from forven.research_missions.models import MissionError
from tests.mission_paper_helpers import seed_book
from tests.test_research_mainnet import _command, _sync, clock as clock


def _start() -> dict:
    view = mainnet.status()
    return mainnet.command(mainnet.Change(action="investigate", expected_version=view["version"],
                                         start_context=view["start_context"]))


def _book() -> None:
    with db.get_db_immediate() as conn:
        seed_book(conn, datetime(2027, 1, 20, tzinfo=timezone.utc).isoformat(), windows=6)


def test_investigate_separate_permission_and_fresh_forward_week(clock: list[int]) -> None:
    _book()
    assert mainnet.brief_report() is None
    grant = _start()
    assert grant["investigating"] and grant["active"] and grant["pending"]
    assert mainnet.tick(lambda: True) == "completed"
    report = mainnet.brief_report()
    assert report and report["study"]["state"] == "waiting"
    assert report["study"]["due_at"].startswith("2027-01-07T00:00:00")
    _command("check", 1)
    assert mainnet.brief_report() is None
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet.brief_report() == report
    clock[0] += int(timedelta(days=8).total_seconds())
    assert mainnet.brief_report() is None
    _sync()
    assert mainnet.tick(lambda: True) == "completed"
    study = mainnet.brief_report()["study"]
    assert study["state"] == "persisted" and len(study["options"]) == 3
    assert mainnet.status()["previous"] == report
    assert not _command("stop", 2)["investigating"]
    assert mainnet.brief_report() is None
    assert _command("start", 3)["report"] is None
    assert mainnet.tick(lambda: True) == "completed"
    view = mainnet.status()
    assert not view["investigating"] and view["report"]["study"] is None
    assert mainnet.brief_report() is None
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM research_mainnet_investigations").fetchone()[0] == 1
        for table in ("research_missions", "research_proposals", "agent_tasks"):
            assert not conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()


def test_observation_grant_never_widens(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    _book()
    view = mainnet.status()
    _command("start", 0)
    with pytest.raises(MissionError):
        mainnet.command(mainnet.Change(action="investigate", expected_version=0, start_context=view["start_context"]))
    monkeypatch.setattr(mainnet_studies, "advance", lambda *a: pytest.fail("No permission for studies"))
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet.brief_report() is None
    assert not mainnet.status()["investigating"]


def test_no_study_beyond_grant(clock: list[int]) -> None:
    _book()
    _start()
    clock[0] = 7 * 86400
    assert mainnet.tick(lambda: True) == "completed"
    report = mainnet.status()["report"]
    assert not report["study"] and report["findings"][-1]["key"] == "study:term"


def test_stop_during_study_discards_results(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    _book()
    _start()
    advance = mainnet_studies.advance

    def stop(*args: object) -> dict | None:
        result = advance(*args)
        _command("stop", 1)
        return result

    monkeypatch.setattr(mainnet_studies, "advance", stop)
    assert mainnet.tick(lambda: True) == "superseded"
    assert mainnet.brief_report() is None
    assert mainnet.status()["report"] is None


def test_private_installation_switch_requires_opt_in(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FORVEN_RESEARCH_MAINNET", raising=False)
    home = config.FORVEN_HOME
    marker = home / "mainnet-research.enabled"
    assert not availability.mainnet_requested(home)
    marker.write_text("true")
    marker.chmod(0o600)
    assert not availability.mainnet_requested(home)
    marker.write_bytes(b"1\n")
    assert availability.mainnet_requested(home)
    monkeypatch.setenv("FORVEN_RESEARCH_MAINNET", "0")
    assert not availability.mainnet_requested(home)
