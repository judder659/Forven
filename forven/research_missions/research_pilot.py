"""Bounded, offline coordination. No operator prompt or model output is executable."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import sqlite3
from typing import Literal

from pydantic import Field

from forven import brain_decisions, db
from forven.research_missions import (
    assignments, coordination, creation_owner, experiments, ledger, mandates, overlap_study, policy, portfolio, repository as repo,
    research_policy as grants, research_routes, research_runner, settings_study, shadow_backlog, shadow_readiness, shadow_signals,
)
from forven.research_missions.models import Blocked, MissionError, Request
from forven.work_budget import check_work_budget

_CHANGED = "The cited evidence, worker or grant changed. Refresh the decision."
_LIMIT = 10


class Decision(Request):
    expected_version: int = Field(ge=1)
    policy_version: int = Field(ge=1)
    evidence_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["accept", "reject"]


class Binding(Request):
    expected_version: int = Field(ge=0)
    identity: str = Field(pattern=r"^[a-f0-9]{32}$")
    enabled: bool
    preference: int = Field(default=100, ge=0, le=1000)


class Cycle(Request):
    expected_version: int = Field(ge=1)


def _one(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute(mandates.CURRENT + " AND d.id=?", (key,)).fetchone()
    if not row:
        raise MissionError("No research decision on this profile.", 404)
    return row


def _active(row: sqlite3.Row) -> bool:
    return (row["state"] == "pending" and row["mode"] == "assisted"
            and row["created_at"] <= policy.now() < row["expires_at"])


def _worker(conn: sqlite3.Connection, scope: str) -> dict | None:
    result = assignments.inspect(conn, "research" if scope == "paper_gap" else "comparison")
    return next(({k: c[k] for k in ("agent_id", "identity", "configuration_digest", "binding_version")}
                 for c in result["candidates"] if c["agent_id"] == result["selected"]), None)


def _requested_study(key: str, observation: dict, scopes: list[str]) -> str | None:
    """Rank matching evidence only. Dispatch still verifies all three weeks."""
    if key == "gap:BTC:RANGE_BOUND" and "btc_range_gap" in scopes:
        return "btc_range_gap"
    parts = key.split(":")
    if "btc_overlap" in scopes and len(parts) == 3 and parts[0] == "overlap":
        coverage = observation["metrics"]["coverage"]
        if all(coverage.get(sid, {}).get("market") == "BTC" for sid in parts[1:]):
            return "btc_overlap"
    return None


def _inputs(
    conn: sqlite3.Connection, grant: dict, scope: str, source_id: str, *, selecting: bool = True,
    cache: dict[str, dict], source_version: int = 1,
) -> dict:
    """Derive the entire decision from one snapshot. Never accept a client-supplied plan."""
    now = policy.now()
    baseline = None
    follow_up = None
    until = grant["grant"]["expires_at"]
    if scope == "paper_gap":
        item = portfolio._get(conn, source_id)
        if item["state"] != "open" or not item["created_at"] <= now < item["expires_at"]:
            raise MissionError(_CHANGED)
        issue = portfolio._verify(conn, item, cache)
        portfolio._check_current(conn, issue)
        follow_up = _requested_study(issue["key"], cache[issue["end"]], grant["grant"]["scopes"])
        digest = rule = item["evidence_digest"]
        version, stamp = item["version"], item["created_at"]
        until = min(until, item["expires_at"])
        title, question = issue["title"], issue["prediction"]
        control, stop = issue["control"], "One fresh week, then stop. No allocation or retirement."
        alternative = issue["alternative"]
        why = "The issue repeated in two complete paper windows. Waiting alone would leave the prediction unmeasured."
    elif scope in ("btc_overlap", "btc_range_gap"):
        if selecting and shadow_readiness._credential_store_present(conn):
            raise MissionError("Use a credential-free paper profile for the local comparison.")
        rule = experiments.rule_digest()
        parent = _one(conn, source_id)
        digest, stamp, deadline, issue = overlap_study.source(conn, parent, grant, cache, rule, scope)
        until = min(until, deadline)
        if now >= until:
            raise MissionError("The confirmed paper issue is too old for a new comparison.")
        version = 1
        title, question = "Local BTC/USDT 4h volume study", experiments.CLAIM
        control = experiments.CONTROL
        alternative = "Keep the existing book. A shared market move may explain the overlap."
        why = (f"{issue}. The overlap persisted. Test a selective entry rule on local selection data. "
               "This comparison alone cannot establish portfolio diversification.")
        if scope == "btc_range_gap":
            alternative = "Keep the existing book. Selective trading can explain a quiet range."
            why = (f"{issue}. Test a sideways pullback entry on local BTC data. A relative gain alone "
                   "does not establish new coverage or justify replacing an incumbent.")
        stop = "One matched comparison and its cost stress. Independent review required before any submission."
    elif scope == "queue_replay":
        item = conn.execute("""SELECT * FROM research_shadow_signals WHERE sequence=? AND subject='creation'
                            AND code='queue_replay'""", (source_id,)).fetchone()
        if not item or not shadow_backlog.replay_ready(conn, now, item):
            raise MissionError("The delay must still be verifiable and one original creation slot must be free.")
        until = min(until, (datetime.fromisoformat(shadow_backlog.confirmed_at(conn, item)) + shadow_signals.MAX_GAP).isoformat(
            timespec="microseconds"))
        baseline = shadow_backlog.baseline(conn)
        if not baseline:
            raise MissionError(_CHANGED)
        rule = settings_study.rule_digest()
        version, stamp = 1, item["created_at"]
        digest = repo.digest([rule, item["sequence"], item["fingerprint"]])
        title, question = "Creation queue delay", settings_study.CLAIM
        control, stop = settings_study.CONTROL, "Four fixed queues. Leave the effective limit unchanged."
        alternative = "Keep the current limit and monitor waiting time."
        why = "Two matching checks found waiting tasks. The replay measures a possible tradeoff, not causation."
    else:
        if selecting and shadow_readiness._credential_store_present(conn):
            raise MissionError("Use a disposable profile without saved credentials for the synthetic comparison.")
        rule = experiments.rule_digest()
        if scope != "synthetic" or source_id != rule:
            raise MissionError(_CHANGED)
        version, stamp = source_version, grant["starts_at"]
        digest = repo.digest(["synthetic", rule])
        title, question = "Synthetic volume comparison", experiments.CLAIM
        control, stop = experiments.CONTROL, "One paired comparison. No registration or promotion."
        alternative = "Skip the offline exercise."
        why = "The grant explicitly includes one reproducible check of the comparison path."
    grants.require(conn, grant["version"], mode=grant["mode"], scope=scope, source_at=stamp)
    if selecting:
        if scope == "paper_gap" and portfolio._day(now, 8) >= grant["grant"]["expires_at"]:
            raise MissionError("The grant ends before a complete forward week can be observed.")
        grants.check_capacity(conn, grant, scope, grants._utc(now), source_id=source_id)
    worker = _worker(conn, scope) if selecting else None
    if selecting and not worker:
        raise MissionError("No eligible worker or shared slot. Check the assignment requirements.")
    return dict(scope=scope, source_id=source_id, source_version=version, source_at=stamp, expires_at=until,
                evidence_digest=digest, rule_digest=rule,
                content_json=repo.encode(dict(title=title, question=question, control=control, reason=why,
                    owner_version=creation_owner.status(conn)["version"] if scope != "paper_gap" else None,
                    alternative=alternative, stop=stop, worker=worker,
                    **({"follow_up_scope": follow_up} if follow_up else {}),
                    **({"queue_baseline": baseline} if baseline else {}),
                    max_tokens=0 if scope == "paper_gap" else ledger.FIXTURE_TOKENS, max_microusd=0)))


def _verify(conn: sqlite3.Connection, row: sqlite3.Row, cache: dict[str, dict], *, accepting: bool = True) -> None:
    grant = mandates.check(conn, row)
    expected = _inputs(conn, grant, row["scope"], row["source_id"], selecting=accepting,
                       cache=cache, source_version=row["source_version"])
    if any(row[k] != v for k, v in expected.items() if accepting or k != "content_json"):
        raise MissionError(_CHANGED)


def _accept(conn: sqlite3.Connection, key: str, cache: dict[str, dict]) -> None:
    mandates.event(conn, key, "accepted", "Accepted for admission checks.")
    conn.execute("SAVEPOINT research_admit")
    try:
        mandates.dispatch(conn, _one(conn, key), cache=cache)
        selection = json.loads(_one(conn, key)["content_json"])["worker"]
        actual = assignments.snapshot(conn, key)
        if any(actual[k] != v for k, v in selection.items()):
            raise MissionError(_CHANGED)
        check_work_budget()
    except (Blocked, MissionError) as exc:
        conn.execute("ROLLBACK TO research_admit")
        mandates.event(conn, key, "held", str(exc))
    finally:
        conn.execute("RELEASE research_admit")


def _propose(
    conn: sqlite3.Connection, current: dict, item: dict, considered: list[dict], cache: dict[str, dict],
) -> str:
    key = repo.new_id()
    summary = json.loads(item["content_json"])
    brain_id = brain_decisions.record_decision(connection=conn, cycle_id="research-" + key,
        situation_summary=summary["title"], decision_json={
            "decision_id": key, "mode": current["mode"], "scope": item["scope"], "stop": summary["stop"],
            "considered": considered, "max_tokens": summary["max_tokens"],
            "priority": "Confirmed local follow-up first, then matching paper issues before other observations by expiry. "
                        "A verified queue delay takes precedence over a demonstration.",
            "max_microusd": 0, "decision": "request_review" if current["mode"] == "assisted" else "admit",
        })
    item.update(id=key, mode=current["mode"], grant_id=current["grant_id"], policy_version=current["version"],
                policy_digest=current["digest"], created_at=policy.now(), brain_id=brain_id)
    conn.execute("""INSERT INTO research_decisions
        (id,scope,source_id,source_version,source_at,evidence_digest,rule_digest,content_json,mode,policy_version,
         policy_digest,grant_id,created_at,expires_at,brain_id)
        VALUES(:id,:scope,:source_id,:source_version,:source_at,:evidence_digest,:rule_digest,:content_json,:mode,
               :policy_version,:policy_digest,:grant_id,:created_at,:expires_at,:brain_id)""", item)
    mandates.event(conn, key, "pending", "Review this exact scope before the deadline.")
    if current["mode"] == "autonomous":
        _accept(conn, key, cache)
    return key


def _expire(conn: sqlite3.Connection, current: dict) -> None:
    now = policy.now()
    pending = conn.execute(mandates.CURRENT + " AND e.state='pending' AND (d.policy_version<>? OR d.expires_at<=? OR ?)",
                           (current["version"], now, bool(current["reason"]))).fetchall()
    for row in pending:
        mandates.event(conn, row["id"], "expired", "This authority ended. No work started.")


def _sources(
    conn: sqlite3.Connection, current: dict, *, queue_available: bool, scan: dict | None,
    cache: dict[str, dict],
) -> list[tuple[str, str]]:
    options = []
    scopes = current["grant"]["scopes"]
    local = [name for name in ("btc_range_gap", "btc_overlap") if name in scopes]
    if scan and local:
        # A single fixed mechanism per grant, including a decline or failed
        # attempt. Proof of another pair does not buy a second look.
        rows = conn.execute(mandates.CURRENT + """
            AND d.scope='paper_gap' AND d.policy_version=? AND e.state='completed'
            AND e.created_at>=? AND e.created_at<=?
            AND EXISTS (SELECT 1 FROM research_proposal_outcomes f WHERE f.mission_id=x.mission_id
                        AND f.outcome='persisted')
            AND NOT EXISTS (SELECT 1 FROM research_decisions seen
                WHERE seen.policy_version=d.policy_version AND seen.scope IN ('btc_overlap','btc_range_gap'))
            ORDER BY e.sequence DESC LIMIT 4""",
            (current["version"], portfolio._day(policy.now(), -2), policy.now()))
        options.extend((name, r["id"]) for r in rows for name in local)
    if scan and "paper_gap" in scopes:
        preferred = []
        if local and scan["previous_id"]:
            current_week = portfolio._load(conn, scan["id"], cache)
            prior_week = portfolio._load(conn, scan["previous_id"], cache)
            preferred = [
                identity for identity, issue in portfolio._pairs(prior_week, current_week).items()
                if _requested_study(issue["key"], current_week, scopes)
            ]
        # A decline applies to the underlying issue across overlapping rolling
        # windows, even if a later proposal has a different digest or grant.
        rows = conn.execute(portfolio._LATEST + """ AND p.state='open' AND p.created_at>=? AND p.expires_at>?
            AND p.prior_id=? AND p.current_id=?
            AND NOT EXISTS (
                SELECT 1 FROM research_decisions old JOIN research_decision_events e ON e.decision_id=old.id
                JOIN research_proposals original ON original.id=old.source_id AND original.version=old.source_version
                JOIN research_portfolio_observations recent ON recent.id=p.current_id
                WHERE old.scope='paper_gap' AND e.state='rejected' AND original.issue_key=p.issue_key
                  AND date(recent.window_end)<date(e.created_at,'+15 days'))
            AND NOT EXISTS (SELECT 1 FROM research_decisions d WHERE d.scope='paper_gap' AND d.source_id=p.id
                AND d.source_version=p.version)
            ORDER BY p.issue_key IN (SELECT value FROM json_each(?)) DESC,p.expires_at,p.sequence LIMIT 4""",
                            (current["starts_at"], policy.now(), scan["previous_id"], scan["id"], repo.encode(preferred)))
        options.extend(("paper_gap", r["id"]) for r in rows)
    if queue_available and "queue_replay" in scopes:
        item = conn.execute("""SELECT sequence,code FROM research_shadow_signals WHERE subject='creation'
            AND created_at>=? ORDER BY sequence DESC LIMIT 1""", (current["starts_at"],)).fetchone()
        if item and item["code"] == "queue_replay":
            options.append(("queue_replay", str(item["sequence"])))
    if "synthetic" in scopes:
        options.append(("synthetic", ""))
    return options


def change(request: grants.Change) -> dict:
    with coordination._errors(), db.get_db_immediate(timeout_seconds=1) as conn, db.kv_read_scope(connection=conn):
        current = grants.change(conn, request)
        if request.mode != "stopped":
            _expire(conn, current)
            mandates.settle(conn)
            return grants.status(conn)
    # Revocation is durable before any attempt to release or reconcile
    # work. A mismatched receipt must never restore the previous authority.
    try:
        with coordination._errors(), db.get_db_immediate(timeout_seconds=1) as conn, db.kv_read_scope(connection=conn):
            latest = grants.status(conn)
            if latest["version"] != current["version"]:
                return latest
            _expire(conn, latest)
            mandates.settle(conn)
            return grants.status(conn)
    except (Blocked, MissionError):
        return {**current, "reason": "Research stopped. Cleanup is incomplete. Review outstanding assignments."}


def bind(agent_id: str, request: Binding) -> dict:
    with coordination._errors(), db.get_db_immediate(timeout_seconds=1) as conn:
        grants.status(conn)
        result = assignments.bind(conn, agent_id, **request.model_dump())
        mandates.settle(conn)
        return result


def _revision(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA data_version").fetchone()[0]


def decide(key: str, request: Decision) -> dict:
    stamp = repo.digest(request.model_dump())
    cache: dict[str, dict] = {}
    with coordination._errors(), db.get_db() as conn, db.kv_read_scope(connection=conn), portfolio._budget(30):
        conn.execute("BEGIN")
        revision = _revision(conn)
        grants.status(conn)
        row = _one(conn, key)
        if _active(row) and row["scope"] in ("paper_gap", "btc_overlap", "btc_range_gap"):
            # Measurement never runs with the writer held. Identical tabs
            # still converge on one receipt if another writer wins.
            _verify(conn, row, cache, accepting=request.action == "accept")
        portfolio._begin_write(conn)
        prior = conn.execute("SELECT * FROM research_acceptance_receipts WHERE decision_id=?", (key,)).fetchone()
        if prior and prior["request_digest"] == stamp:
            return json.loads(prior["response_json"])
        row = _one(conn, key)
        if (prior or not _active(row) or request.expected_version != row["version"]
                or (row["scope"] in ("paper_gap", "btc_overlap", "btc_range_gap") and (not cache or revision != _revision(conn)))
                or request.evidence_digest != row["evidence_digest"] or request.policy_version != row["policy_version"]):
            raise MissionError(_CHANGED)
        _verify(conn, row, cache, accepting=request.action == "accept")
        if request.action == "reject":
            mandates.event(conn, key, "rejected", "The operator declined this version.")
        else:
            _accept(conn, key, cache)
        result = _view(conn, _one(conn, key), cache)
        conn.execute("INSERT INTO research_acceptance_receipts VALUES(?,?,?)", (key, stamp, repo.encode(result)))
        return result


def _sample_queue(current: dict, runner_token: str | None = None) -> None:
    """A queue grant does not authorize file inspection or replay of the shadow inbox."""
    with coordination._errors(), db.get_db_immediate(timeout_seconds=1) as conn, db.kv_read_scope(connection=conn):
        research_runner.require_current(conn, runner_token)
        grants.require(conn, current["version"], mode=current["mode"], scope="queue_replay")
        now = policy.now()
        shadow_signals.record_pressure(conn, shadow_backlog.sample(conn, now), now)
        grants.require(conn, current["version"], mode=current["mode"], scope="queue_replay")


def _next_version(conn: sqlite3.Connection, scope: str, key: str, current: dict) -> int | None:
    """Only the synthetic fixture can be reissued under new authority.
    A preflight hold on an older build is retryable only if every earlier
    attempt rolled back before any debit, command or assignment.
    """
    if scope == "paper_gap":
        return 1  # _inputs derives the actual proposal version.
    rows = conn.execute(mandates.CURRENT + " AND d.scope=? AND d.source_id=? ORDER BY d.source_version", (scope, key))
    version = 1
    for old in rows:
        if (scope != "synthetic" or old["state"] != "held" or old["mission_id"]
                or old["policy_version"] >= current["version"] or old["source_version"] != version
                or conn.execute("""
                    SELECT 1 FROM research_grant_usage WHERE decision_id=:id
                    UNION ALL SELECT 1 FROM research_worker_assignments WHERE decision_id=:id
                    UNION ALL SELECT 1 FROM research_events WHERE command_id=:id
                    UNION ALL SELECT 1 FROM research_decision_events WHERE decision_id=:id AND state='dispatched'
                    UNION ALL SELECT 1 FROM agent_tasks WHERE brain_decision_id=:brain LIMIT 1
                """, {"id": old["id"], "brain": old["brain_id"]}).fetchone()):
            return None
        version += 1
    return version


def _select(
    conn: sqlite3.Connection, current: dict, runner_token: str | None, queue_available: bool,
    scan: dict | None, cache: dict[str, dict], reason: str,
) -> dict:
    revision = _revision(conn)
    research_runner.require_current(conn, runner_token)
    current = grants.require(conn, current["version"], mode=current["mode"])
    if current["used_experiments"] >= current["grant"]["max_experiments"]:
        return {"id": None, "reason": "The grant has no experiments remaining."}
    if current["active_experiments"] >= current["grant"]["concurrency"]:
        return {"id": None, "reason": "Waiting for already funded research to finish."}
    selected = None
    considered = []
    for scope, key in _sources(conn, current, queue_available=queue_available, scan=scan, cache=cache):
        check_work_budget()
        try:
            if scope == "synthetic":
                key = experiments.rule_digest()
            version = _next_version(conn, scope, key, current)
            if version is None:
                continue
            item = _inputs(conn, current, scope, key, cache=cache, source_version=version)
        except (MissionError, Blocked) as exc:
            reason = str(exc)
            considered.append({"scope": scope, "result": "unavailable"})
            continue
        considered.append({"scope": scope, "result": "selected" if selected is None else "deferred"})
        if selected is None:
            selected = item
    if selected is None:
        return {"id": None, "reason": reason}
    if scan:
        portfolio._begin_write(conn)
        research_runner.require_current(conn, runner_token)
        current = grants.require(conn, current["version"], mode=current["mode"])
        if revision != _revision(conn):
            raise MissionError(_CHANGED)
        if selected != _inputs(conn, current, selected["scope"], selected["source_id"],
                               cache=cache, source_version=selected["source_version"]):
            raise MissionError(_CHANGED)
    result = _propose(conn, current, selected, considered, cache)
    grants.require(conn, current["version"], mode=current["mode"], scope=selected["scope"])
    return {"id": result, "reason": _one(conn, result)["reason"]}


def cycle(request: Cycle, *, runner_token: str | None = None) -> dict:
    """One fresh proposal at most. Scheduled effects also require ownership of the current slot."""
    with coordination._errors(), db.get_db() as conn, db.kv_read_scope(connection=conn), portfolio._budget(30):
        conn.execute("BEGIN")
        research_runner.require_current(conn, runner_token)
        if grants.status(conn)["version"] != request.expected_version:
            raise MissionError(_CHANGED)
        prepared = mandates.prepare(conn)
        portfolio._begin_write(conn)
        research_runner.require_current(conn, runner_token)
        current = grants.status(conn)
        if current["version"] != request.expected_version:
            raise MissionError(_CHANGED)
        if not current["coordinator_matches"]:
            return {"id": None, "reason": current["reason"]}
        _expire(conn, current)
        mandates.settle(conn, finish_week=True, prepared=prepared)
    if current["effective_mode"] not in ("assisted", "autonomous"):
        return {"id": None, "reason": current["reason"] or "Directed research waits for an operator."}
    reason = "No new evidence warrants another comparison."
    scopes = current["grant"]["scopes"]
    if scopes == ["research"]:
        reason = "General research alone has no runnable study. Select a specific comparison or paper follow-up."
    queue_available = False
    if "queue_replay" in scopes:
        try:
            _sample_queue(current, runner_token)
            queue_available = True
        except MissionError as exc:
            reason = str(exc)

    def guard(connection: sqlite3.Connection) -> None:
        research_runner.require_current(connection, runner_token)
        grants.require(connection, current["version"], mode=current["mode"], scope="paper_gap")

    with coordination._errors(), db.get_db() as conn, db.kv_read_scope(connection=conn):
        scan = None
        cache: dict[str, dict] = {}
        if "paper_gap" in scopes:
            try:
                with portfolio._budget(20):
                    saved = portfolio._scan(conn, portfolio.Scan(include_previous=True), guard, cache)
                    revision = _revision(conn)
                conn.commit()
                scan = saved
            except MissionError as exc:
                conn.rollback()
                cache.clear()
                reason = str(exc)
        try:
            with coordination._errors(), portfolio._budget():
                if scan:
                    conn.execute("BEGIN")
                    guard(conn)
                    if revision != _revision(conn):
                        raise MissionError(_CHANGED)
                else:
                    portfolio._begin_write(conn)
                return _select(conn, current, runner_token, queue_available, scan, cache, reason)
        except MissionError as exc:
            if scan:
                raise MissionError("The paper scan was saved. Selection did not finish. Refresh before retrying.",
                                   exc.status, current={"paper_scan_saved": True, "selection_completed": False}) from exc
            raise


def _view(conn: sqlite3.Connection, row: sqlite3.Row, cache: dict[str, dict]) -> dict:
    from forven.research_missions import research_reports

    item = {k: row[k] for k in (
        "id", "scope", "source_id", "source_version", "source_at", "evidence_digest", "mode", "policy_version",
        "created_at", "expires_at", "brain_id", "version", "state", "reason", "changed_at", "mission_id")}
    item.update(plan=json.loads(row["content_json"]), task_display_id=None, outcome=None, actionable=False, declinable=False, receipt_hold=False)
    if _active(row):
        try:
            _verify(conn, row, cache, accepting=False)
            item["declinable"] = True
            _verify(conn, row, cache)
        except (Blocked, MissionError) as exc:
            item["reason"] = str(exc)
        else:
            item["actionable"] = True
    elif row["state"] == "pending":
        item["reason"] = "This decision expired. No work is authorized."
    if row["mission_id"]:
        attempt = conn.execute("""SELECT task_display_id FROM research_attempts WHERE mission_id=?
            ORDER BY rowid DESC LIMIT 1""", (row["mission_id"],)).fetchone()
        if attempt:
            item["task_display_id"] = attempt[0]
        mission = repo.get(conn, row["mission_id"])
        if mission["state"] == "completed" and row["scope"] == "paper_gap":
            try:
                linked = portfolio._proposal_for(conn, mission)
                item["outcome"] = portfolio._follow_up(conn, linked, cache)[0]
                if item["outcome"] == "persisted":
                    issue, weeks = overlap_study.evidence(conn, linked, cache)
                    item["alternatives"] = overlap_study.alternatives(issue["key"], weeks)
            except MissionError:
                item["outcome"] = "unverified"
        elif row["scope"] != "paper_gap":
            item["outcome"], item["receipt_hold"] = research_reports.comparison(conn, mission)
            if row["scope"] in ("btc_overlap", "btc_range_gap"):
                try:
                    item["parent_mission_id"] = overlap_study.verify_link(conn, row, cache)
                except MissionError:
                    item["outcome"] = "unverified"
                if item["outcome"] == "supported_in_scope":
                    item["reason"] = "Hold for independent review. No qualified reviewer is active. No strategy was submitted."
                elif item["outcome"] == "contradicted":
                    item["reason"] = "Stop. The filtered rule did not beat the control. Keep the paper book unchanged."
        else:
            item["outcome"] = mission["state"]
    return item


def _week(conn: sqlite3.Connection, *, cache: dict[str, dict], now: str | None = None, items: list[dict] | None = None) -> dict:
    """Keep the admission cohort and the week of mature paper results separate."""
    from forven.research_missions import research_reports

    now = now or policy.now()
    since = (datetime.fromisoformat(now) - timedelta(days=7)).isoformat(timespec="microseconds")
    page = {i["id"]: i for i in items or []}
    cohort = mandates.CURRENT + " AND d.created_at BETWEEN ? AND ? AND e.created_at<=?"
    bounds = (since, now, now)
    result = conn.execute("""WITH cohort AS (""" + cohort + """)
        SELECT COUNT(*) decisions,COUNT(mission_id) started,COUNT(*) FILTER(WHERE state='completed') completed,
               COUNT(*) FILTER(WHERE state='held') held
        FROM cohort""", bounds).fetchone()
    costs = dict(conn.execute("""WITH cohort AS (""" + cohort + """)
        SELECT COALESCE(SUM(settled_microusd),0) settled_microusd, COALESCE(SUM(settled_tokens),0) tokens,
               COALESCE(SUM(CASE WHEN r.state IN ('reserved','dispatched','held','conflict')
                 THEN max(0,max_cost_microusd-COALESCE(settled_microusd,0)) ELSE 0 END),0) reserved_microusd,
               COUNT(DISTINCT CASE WHEN r.state='dispatched' THEN r.mission_id END) unresolved
        FROM research_reservations r JOIN cohort c ON c.mission_id=r.mission_id
        WHERE r.requested_at<=?""", (*bounds, now)).fetchone())
    rows = conn.execute(cohort + """ AND d.scope!='paper_gap' AND x.mission_id IS NOT NULL
        ORDER BY d.sequence DESC LIMIT ?""", (*bounds, research_reports.MAX_CHECKS + 1)).fetchall()
    truncated = len(rows) > research_reports.MAX_CHECKS
    verified = unverified = inconclusive = receipt_holds = 0
    checked = {}
    for row in rows[:research_reports.MAX_CHECKS]:
        item = page.get(row["id"]) or _view(conn, row, cache)
        checked[row["id"]] = item
        receipt_holds += int(item["receipt_hold"])
        if row["state"] == "completed":
            if item["outcome"] in ("supported_in_scope", "contradicted"):
                verified += 1
            elif item["outcome"] == "inconclusive":
                inconclusive += 1
            else:
                unverified += 1
    if receipt_holds or truncated:
        costs.update(settled_microusd=None, tokens=None)
    costs["unresolved"] += receipt_holds
    # A forward week matures strictly after seven days. Count those results
    # by arrival, separately from the newly commissioned cohort.
    forward = dict(persisted=0, not_repeated=0, unresolved=0, unverified=0)
    rows = conn.execute(mandates.CURRENT + """ AND d.scope='paper_gap' AND e.state='completed'
                        AND e.created_at BETWEEN ? AND ? AND d.created_at<=? ORDER BY e.sequence DESC LIMIT 11""",
                        (since, now, now)).fetchall()
    for row in rows[:10]:
        outcome = (page.get(row["id"]) or _view(conn, row, cache))["outcome"]
        forward[outcome if outcome in forward else "unverified"] += 1
    return {"since": since, **dict(result), **costs, "verified": verified, "unverified": unverified,
            "inconclusive": inconclusive, "truncated": truncated, "receipt_holds": receipt_holds,
            "contributions": research_reports.contributions(conn, cohort, bounds, checked, result["started"]),
            "forward": {**forward, "truncated": len(rows) > 10}}


def status() -> dict:
    """Stay available for revocation even if the evidence report cannot be loaded."""
    with coordination._errors(), db.get_db() as conn:
        conn.execute("BEGIN")
        return grants.status(conn)


def overview(cursor: int = 0) -> dict:
    with coordination._errors(), db.get_db() as conn, db.kv_read_scope(connection=conn), portfolio._budget(30):
        conn.execute("BEGIN")
        current = grants.status(conn)
        rows = conn.execute(mandates.CURRENT + """ AND (?=0 OR d.sequence<?)
                             ORDER BY d.sequence DESC LIMIT ?""", (cursor, cursor, _LIMIT + 1)).fetchall()
        now = policy.now()
        cache: dict[str, dict] = {}
        items = [_view(conn, row, cache) for row in rows[:_LIMIT]]
        last = conn.execute("SELECT version,checked_at,result,reason FROM research_runner_slots WHERE singleton=1").fetchone()
        result = {"policy": current, "allowance": grants.allowance(conn, current, now),
                  "last_check": dict(last) if last else None, "comparison": assignments.inspect(conn, "comparison"),
                  "research": assignments.inspect(conn, "research"), "route": research_routes.dry_run(conn),
                  "planning": research_routes.usage(conn), "calls": research_routes.history(conn), "week": _week(conn, cache=cache, now=now, items=items),
                  "items": items,
                  "next_cursor": str(rows[_LIMIT - 1]["sequence"]) if len(rows) > _LIMIT else None}
        if not grants.enabled():
            raise MissionError("The rehearsal has been disabled.", 503)
        return result


def detail(key: str) -> dict:
    from forven.research_missions import commission, research_reports

    with coordination._errors(), db.get_db() as conn, db.kv_read_scope(connection=conn), portfolio._budget(30):
        conn.execute("BEGIN")
        grants.status(conn)
        row = _one(conn, key)
        trail = conn.execute("""SELECT version,state,reason,created_at FROM research_decision_events
                                WHERE decision_id=? ORDER BY version""", (key,))
        cache: dict[str, dict] = {}
        view = _view(conn, row, cache)
        commission.annotate(conn, row, view, cache)
        usage = ledger.totals(conn, row["mission_id"]) if row["mission_id"] and not view["receipt_hold"] else None
        return {**view, "history": [dict(event) for event in trail],
                "assignment": assignments.snapshot(conn, key),
                "setting_diff": research_reports.setting_diff(
                    view["outcome"], conn=conn, baseline=view["plan"].get("queue_baseline"),
                ) if row["scope"] == "queue_replay" else None,
                "usage": usage}
