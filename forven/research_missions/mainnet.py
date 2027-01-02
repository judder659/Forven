"""Opt-in observations on an existing mainnet host. No mission or execution authority."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Literal

from pydantic import Field

from forven import config, db
from forven.research_missions import availability, journal, policy, research_policy
from forven.research_missions.mainnet_studies import Study
from forven.research_missions.models import MissionError, Request
from forven.sim.clock import is_sim_active


class Change(Request):
    action: Literal["start", "investigate", "stop", "check", "automate", "disarm"]
    expected_version: int = Field(ge=0, le=2_147_483_647)
    start_context: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class Finding(Request):
    key: str = Field(min_length=1, max_length=180, pattern=r"^[A-Za-z0-9:_.-]+$")
    title: str = Field(min_length=1, max_length=180)
    evidence: str = Field(min_length=1, max_length=240)
    action: str = Field(min_length=1, max_length=180)
    repeated: bool


class Report(Request):
    start: str
    end: str
    live_verified: int | None = Field(ge=0)
    live_unverified: int | None = Field(ge=0)
    paper_members: int | None = Field(ge=0)
    findings: list[Finding] = Field(max_length=10)


class PublishedReport(Report):
    study: Study | None = None


def _enabled() -> bool:
    return (availability.mainnet_requested(config.FORVEN_HOME) and not is_sim_active()
            and all(os.getenv(flag, "0") == "0" for flag in (
                "FORVEN_API_CONTROL_PLANE_ONLY", "FORVEN_RESEARCH_RUNTIME", "FORVEN_RESEARCH_RUNNER",
                "FORVEN_SUPERVISED_PAPER", "FORVEN_RESEARCH_SHADOW_CLOCK",
            )))


def _public_scope(conn: sqlite3.Connection) -> str:
    """Match daemon.account_scope(False) using only public routing fields in this snapshot."""
    from forven import receipt_archive
    from forven.exchange import books

    master, testnet, _ = receipt_archive.identity(conn)
    if testnet:
        raise ValueError
    row = conn.execute("""
        SELECT json_extract(value,'$.live_books_enabled','$.live_equity_include_master',
          '$.hyperliquid_long_book_address','$.hyperliquid_short_book_address','$.hyperliquid_named_wallets')
        FROM kv WHERE key='forven:settings'
    """).fetchone()
    enabled, include, long_book, short_book, named = json.loads(row[0])
    settings = {"live_books_enabled": enabled, "hyperliquid_long_book_address": long_book,
                "hyperliquid_short_book_address": short_book, books.NAMED_WALLETS_SETTINGS_KEY: named}
    routes = sorted((label.strip().lower(), (addr or master).strip().lower())
                    for label, addr in books.active_book_addresses(settings))
    return journal.digest([False, master, bool(enabled), bool(enabled and include), routes])


def _profile(conn: sqlite3.Connection) -> tuple[str, str | None]:
    from forven.research_missions.mainnet_recovery import mainnet_recovery_scope

    try:
        # The exchange arming snapshot can persist an arming timestamp. Never call it here.
        if (not _enabled() or config.get_execution_mode() != "live"
                or not config._parse_bool(os.getenv("FORVEN_ALLOW_MAINNET"))):
            return "", "Checks require an existing mainnet runtime."
        path = Path(db.FORVEN_DB)
        if (path != config.FORVEN_DB or path != config.FORVEN_HOME / "forven.db"
                or path.is_symlink() or path.stat().st_nlink != 1):
            raise ValueError
        stat = path.stat()
        scope = _public_scope(conn)
        if mainnet_recovery_scope(conn) != scope:
            return "", "Waiting for current mainnet reconciliation for this account."
        return journal.digest([str(path.resolve()), stat.st_dev, stat.st_ino, scope]), None
    except (OSError, RuntimeError, TypeError, ValueError, AttributeError, sqlite3.Error):
        return "", "The mainnet profile could not be verified."


def _empty(enabled: bool) -> dict:
    return dict(enabled=enabled, version=0, active=False, investigating=False, pending=False, expires_at=None, next_check=None,
                last_check=None, report=None, previous=None, hold=None, start_context=None,
                automation_context=None, automation=None)


def _latest(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM research_mainnet_events ORDER BY id DESC LIMIT 1").fetchone()


def _period(conn: sqlite3.Connection) -> tuple[int, bool]:
    row = conn.execute("""
        SELECT e.id, i.scope FROM research_mainnet_events e
        LEFT JOIN research_mainnet_investigations i ON i.start_id=e.id
        WHERE e.action='start' ORDER BY e.id DESC LIMIT 1
    """).fetchone()
    return (row[0], row[1] == "forward_and_brief_v1") if row else (0, False)


def _authority(conn: sqlite3.Connection, row: sqlite3.Row | None, now: str) -> tuple[dict, str, str]:
    view = _empty(True)
    profile, hold = _profile(conn)
    _, reason, revision = research_policy._system(conn)
    view["hold"] = hold or reason
    if row:
        view.update(version=row["version"], expires_at=row["expires_at"])
        if row["expires_at"] and now < row["expires_at"]:
            if row["profile"] != profile or row["system_revision"] != revision or now < row["at"]:
                view["hold"] = view["hold"] or "Profile, system or clock changed. Stop and start a new check period."
            if not view["hold"]:
                view.update(active=True, investigating=_period(conn)[1], next_check=row["next_check"],
                            pending=row["action"] in ("start", "check", "claimed"))
                if now > _after(row["next_check"], minutes=2):
                    view["hold"] = "Check overdue. Verify the runtime owner has mainnet research enabled."
                elif row["action"] == "failed":
                    view["hold"] = "The last check failed. A retry is scheduled."
    if not view["hold"] and not view["active"]:
        # Command versions alone coincide on two new profiles. Bind an open
        # confirmation dialog to exactly the account and mode the operator saw.
        view["start_context"] = journal.digest(["observe-v1", profile, revision, view["version"]])
    return view, profile, revision


def _status(conn: sqlite3.Connection, now: str) -> dict:
    view, profile, _ = _authority(conn, _latest(conn), now)
    if profile:
        start_id = _period(conn)[0] if view["active"] else 0
        for field in ("report", "previous"):
            row = conn.execute("""
                SELECT at,report_json,window_end FROM research_mainnet_events
                WHERE profile=? AND id>? AND action='completed' AND at<=? AND window_end<?
                ORDER BY id DESC LIMIT 1
            """, (profile, start_id, now, now if field == "report" else view["report"]["end"])).fetchone()
            if not row:
                break
            try:
                view[field] = PublishedReport.model_validate_json(row["report_json"]).model_dump()
            except ValueError:
                view["hold"] = view["hold"] or "A saved report could not be verified."
                break
            if field == "report":
                view["last_check"] = row["at"]
    from forven.research_missions import mainnet_discovery

    mainnet_discovery.project(conn, view)
    return view


def status() -> dict:
    if not _enabled():
        return _empty(False)
    with db.get_db_best_effort() as conn:
        conn.execute("BEGIN")
        return _status(conn, policy.now())


def brief_report() -> dict | None:
    """Only the latest completed daily check in an active investigation may inform Brain."""
    if not _enabled():
        return None
    with db.get_db_best_effort(timeout_seconds=0.05) as conn:
        conn.execute("BEGIN")
        row, now = _latest(conn), policy.now()
        if not row or row["action"] != "completed" or row["window_end"][:10] != now[:10]:
            return None
        view, _, _ = _authority(conn, row, now)
        if not view["investigating"] or view["hold"] or now >= row["next_check"]:
            return None
        return PublishedReport.model_validate_json(row["report_json"]).model_dump()


def _append(conn: sqlite3.Connection, action: str, now: str, grant: dict | sqlite3.Row,
            due: str | None, report: Report | None = None) -> int:
    cur = conn.execute("""
        INSERT INTO research_mainnet_events
            (version,action,at,profile,system_revision,expires_at,next_check,window_end,report_json)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (grant["version"], action, now, grant["profile"], grant["system_revision"], grant["expires_at"],
          due, report.end if report else None, report.model_dump_json() if report else None))
    return cur.lastrowid


def _after(now: str, **delta: int) -> str:
    return (datetime.fromisoformat(now) + timedelta(**delta)).isoformat(timespec="microseconds")


def command(body: Change) -> dict:
    if not _enabled():
        raise MissionError("Mainnet observations are off.", 403)
    if body.action not in ("start", "investigate", "automate") and body.start_context is not None:
        raise MissionError("Only Start accepts a confirmation context.", 422)
    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        row, now = _latest(conn), policy.now()
        version = row["version"] if row else 0
        if version != body.expected_version:
            raise MissionError("The check period changed. Refresh and try again.")
        if body.action in ("automate", "disarm"):
            from forven.research_missions import mainnet_discovery

            mainnet_discovery.change(conn, body, row, now)
        elif body.action == "stop":
            if not row or not row["expires_at"]:
                raise MissionError("There is no check period to stop.")
            _append(conn, "stop", now, dict(row, version=version + 1, expires_at=None), None)
        else:
            view, profile, revision = _authority(conn, row, now)
            if body.action in ("start", "investigate"):
                if view["hold"] or view["active"]:
                    raise MissionError(view["hold"] or "Checks are already active.")
                if not body.start_context or body.start_context != view["start_context"]:
                    raise MissionError("Refresh and confirm the current mainnet profile.")
                expires = _after(now, days=14)
            else:
                if not view["active"]:
                    raise MissionError("A current check period is required.")
                if view["pending"]:
                    raise MissionError("A check is already pending.")
                expires = row["expires_at"]
            grant = dict(version=version + 1, profile=profile, system_revision=revision, expires_at=expires)
            event = _append(conn, "check" if body.action == "check" else "start", now, grant, now)
            if body.action == "investigate":
                conn.execute("""INSERT INTO research_mainnet_investigations(start_id,scope)
                                VALUES(?,'forward_and_brief_v1')""", (event,))
        return _status(conn, now)


def _due(row: sqlite3.Row | None, now: str) -> bool:
    return bool(row and row["next_check"] and row["next_check"] <= now < row["expires_at"])


def _current(conn: sqlite3.Connection, claim: int, now: str, owner: Callable[[], bool]) -> bool:
    row = _latest(conn)
    return bool(row and row["id"] == claim and now < row["next_check"]
                and _authority(conn, row, now)[0]["active"] and owner())


def _investigate(conn: sqlite3.Connection, report: Report, now: str, start_id: int) -> PublishedReport:
    from forven.research_missions import mainnet_studies

    last = conn.execute("""
        SELECT report_json FROM research_mainnet_events
        WHERE id>? AND action='completed' ORDER BY id DESC LIMIT 1
    """, (start_id,)).fetchone()
    prior = PublishedReport.model_validate_json(last[0]).study if last else None
    data = report.model_dump()
    study = mainnet_studies.advance(conn, now, data, prior)
    if study and not prior and study["due_at"] >= _latest(conn)["expires_at"]:
        data["findings"] = data["findings"][:9] + [dict(
            key="study:term", title="A full follow-up week no longer fits",
            evidence="This check period ends before seven new complete UTC days are available.",
            action="Review the evidence when the period ends before starting another investigation.",
            repeated=False,
        )]
        study = None
    return PublishedReport(**data, study=study)


def _measure(claim: int, owner: Callable[[], bool]) -> Report | None:
    from forven.research_missions import mainnet_evidence, portfolio

    with db.get_db_best_effort() as conn, portfolio._budget():
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        deadline = time.monotonic() + 8
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
        now = policy.now()
        if not _current(conn, claim, now, owner):
            return None
        result = Report.model_validate(mainnet_evidence.measure(conn, now))
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
        if result.end != portfolio._day(now) or result.start != portfolio._day(now, -7):
            raise ValueError("Unexpected window")
        start_id, investigate = _period(conn)
        return _investigate(conn, result, now, start_id) if investigate else result


def tick(owner: Callable[[], bool]) -> str:
    """Only the current runtime owner may claim, read or publish. A stop fences ongoing reads."""
    if not _enabled() or not owner():
        return "off"
    with db.get_db_best_effort() as conn:
        conn.execute("BEGIN")
        row, now = _latest(conn), policy.now()
        if not _due(row, now):
            return "waiting"
        if not _authority(conn, row, now)[0]["active"]:
            return "inactive"
    with db.get_db_immediate(timeout_seconds=0.25) as conn:
        row, now = _latest(conn), policy.now()
        if not _due(row, now) or not _authority(conn, row, now)[0]["active"] or not owner():
            return "inactive"
        claim = _append(conn, "claimed", now, row, _after(now, minutes=5))
    try:
        report = _measure(claim, owner)
        if report is None:
            return "superseded"
    except Exception:
        # A failed measurement never contributes partial findings or private error text.
        report = None
    with db.get_db_immediate(timeout_seconds=0.25) as conn:
        now = policy.now()
        if not _current(conn, claim, now, owner):
            return "superseded"
        if report is None:
            _append(conn, "failed", now, row, _after(now, minutes=30))
            return "failed"
        _append(conn, "completed", now, row, _after(report.end, days=1), report)
        return "completed"
