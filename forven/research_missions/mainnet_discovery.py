"""Operator-granted background research. No exchange, strategy transition or publication rights."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import sqlite3
import uuid

from forven import db
from forven.research_missions import journal, mainnet, policy
from forven.research_missions.models import Blocked, MissionError

_MODEL = "gpt-6.2-sol"
_SIGNAL = "selection:btc_pullback"
_MESSAGES = {
    "waiting": "Waiting for a current daily report.",
    "planning": "Checking the permitted BTC/USDT 4h selection window.",
    "declared": "Comparing the volume filter with the unchanged rule at normal and doubled costs.",
    "measured": "Measurements saved. Checking review eligibility.",
    "reviewing": "One independent review reserved. An interrupted request is never resent.",
    "reviewed": "Usage recorded. Checking the review against the measurements.",
    "negative": "The filter did not beat the control. No idea submitted.",
    "inconclusive": "The evidence did not establish a result. No idea submitted.",
    "objection": "The comparison or review raised an unresolved issue. No idea submitted.",
    "invalid": "The response or its usage could not be verified. No idea submitted.",
    "uncertain": "Review usage is unresolved. Reconcile the original attempt before another call.",
    "budget": "Reviewer unavailable or the current spending policy requires a different route.",
    "queued": "Reviewed idea sent to Strategy Developer for ordinary validation.",
    "held": "The ordinary strategy creation checks withheld the idea.",
    "stale": "The source, grant or runtime changed. No idea submitted.",
    "data": "Waiting for complete local BTC/USDT 4h selection candles and funding.",
    "policy": "The current selection policy does not permit this comparison.",
    "repeat": "This selection was already studied. Waiting for a new sample.",
    "interrupted": "A comparison was interrupted. The recorded sample will not be repeated.",
    "drift": "The reviewer or research policy changed. Stop discovery and review the new terms.",
}


def grant(conn: sqlite3.Connection) -> sqlite3.Row | None:
    start, investigating = mainnet._period(conn)
    if not investigating:
        return None
    row = conn.execute("SELECT * FROM research_mainnet_grants WHERE start_id=? ORDER BY id DESC LIMIT 1", (start,)).fetchone()
    return row if row and row["enabled"] else None


def _identity() -> str:
    from forven.research_missions import experiments, sol_reviewer

    return journal.digest(["discovery-v1", sol_reviewer.identity(), experiments.rule_digest(), _SIGNAL, 7, 3264, 8064])


def permitted(conn: sqlite3.Connection, grant_id: int) -> bool:
    active = grant(conn)
    if not active or active["id"] != grant_id or not mainnet._enabled():
        return False
    try:
        view, _, _ = mainnet._authority(conn, mainnet._latest(conn), policy.now())
        return bool(view["investigating"] and not view["hold"] and active["identity_digest"] == _identity())
    except (Blocked, OSError, ValueError, RuntimeError, sqlite3.Error):
        return False


def _last(conn: sqlite3.Connection, grant_id: int) -> sqlite3.Row | None:
    return conn.execute("""SELECT * FROM research_mainnet_discovery WHERE grant_id=? ORDER BY id DESC LIMIT 1""",
                        (grant_id,)).fetchone()


def project(conn: sqlite3.Connection, view: dict) -> None:
    row = grant(conn)
    if not row and not view["investigating"]:
        return
    try:
        identity = _identity()
    except (Blocked, ValueError, RuntimeError, OSError):
        identity = ""
    event = mainnet._latest(conn)
    if not row:
        if identity and not view["hold"] and not view["pending"] and view["report"]:
            view["automation_context"] = journal.digest([identity, event["profile"], event["system_revision"],
                                                         event["id"], view["version"]])
        return
    if not event["expires_at"]:
        return
    enabled = bool(view["investigating"])
    latest = _last(conn, row["id"]) if enabled else None
    stage = latest["stage"] if latest else "waiting"
    if stage.startswith("preview_"):
        stage = "declared"
    details = json.loads(latest["payload"]) if latest else {}
    if row["identity_digest"] != identity:
        stage = "drift"
    receipt = conn.execute("""SELECT payload FROM research_mainnet_discovery
        WHERE grant_id=? AND stage='reviewed' ORDER BY id DESC LIMIT 1""", (row["id"],)).fetchone() if enabled else None
    usage = json.loads(receipt[0]) if receipt else {}
    from forven.research_missions import sol_reviewer

    reviewer_provider, reviewer_model = sol_reviewer.active_route()
    view["automation"] = dict(
        enabled=True, provider=reviewer_provider, model=reviewer_model, state=stage if enabled else "suspended",
        detail=_MESSAGES.get(stage, _MESSAGES["waiting"]) if enabled else "Discovery is suspended with this investigation.",
        expires_at=event["expires_at"], next_check=latest["due"] if latest else view.get("next_check"),
        tokens=usage.get("total_tokens"), estimated_microusd=usage.get("estimated_microusd"), task_id=details.get("task_id"),
    )


def change(conn: sqlite3.Connection, body: mainnet.Change, row: sqlite3.Row | None, now: str) -> None:
    active = grant(conn)
    enable = body.action == "automate"
    if not row or not row["expires_at"] or bool(active) == enable:
        raise MissionError("Refresh the current discovery grant.")
    if enable:
        context = mainnet._status(conn, now).get("automation_context")
        if not context or body.start_context != context:
            raise MissionError("Refresh and confirm discovery for this profile and reviewer.")
        identity = _identity()
    else:
        identity = active["identity_digest"]
    event = mainnet._append(conn, "check", now, dict(row, version=row["version"] + 1), now)
    conn.execute("""INSERT INTO research_mainnet_grants(start_id,event_id,enabled,identity_digest,created_at)
                    VALUES(?,?,?,?,?)""", (mainnet._period(conn)[0], event, int(enable), identity, now))


def _record(conn: sqlite3.Connection, gid: int, run: str, stage: str, data: dict | None = None, *,
            sample: str | None = None, call: str | None = None, hours: int | None = 168) -> None:
    now = policy.now()
    due = mainnet._after(now, hours=hours) if hours is not None else None
    conn.execute("""INSERT INTO research_mainnet_discovery(grant_id,run,stage,at,due,payload,sample,call_digest)
                    VALUES(?,?,?,?,?,?,?,?)""", (gid, run, stage, now, due, journal.encode(data or {}), sample, call))


def _ready(conn: sqlite3.Connection, gid: int, owner: Callable[[], bool]) -> bool:
    event = mainnet._latest(conn)
    now = policy.now()
    return bool(event and event["action"] == "completed" and event["window_end"][:10] == now[:10]
                and now < event["next_check"] and permitted(conn, gid) and owner())


def _guard(conn: sqlite3.Connection, gid: int, run: str, stage: str, owner: Callable[[], bool]) -> bool:
    last = _last(conn, gid)
    return bool(last and last["run"] == run and last["stage"] == stage and _ready(conn, gid, owner))


def _claim(owner: Callable[[], bool]) -> tuple[int, str] | None:
    with db.get_db_best_effort() as conn:
        conn.execute("BEGIN")
        active = grant(conn)
        if not active or not _ready(conn, active["id"], owner):
            return None
        gid = active["id"]
        last = _last(conn, gid)
        if last and (not last["due"] or last["due"] > policy.now()):
            return None
    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        if not _ready(conn, gid, owner):
            return None
        last, now = _last(conn, gid), policy.now()
        if last and (not last["due"] or last["due"] > now):
            return None
        run = uuid.uuid4().hex
        # A stop and re-enable must not reset a request quota or lose an uncertain send.
        dispatch = conn.execute("""SELECT a.at,b.stage FROM research_mainnet_discovery a
            LEFT JOIN research_mainnet_discovery b ON a.run=b.run AND b.stage='reviewed'
            WHERE a.stage='reviewing' ORDER BY a.id DESC LIMIT 1""").fetchone()
        if dispatch and not dispatch["stage"]:
            _record(conn, gid, run, "uncertain", hours=None)
            return None
        if dispatch and mainnet._after(dispatch["at"], days=7) > now:
            return None
        _record(conn, gid, run, "planning", hours=1)
        return gid, run


def _packet(plan: dict, report: dict) -> dict:
    from forven.research_missions import assessments, diagnostics

    ids = [journal.digest([item["preview_id"], i])[:32] for i, item in enumerate(report["previews"])]
    checks = diagnostics.evaluate(plan, report, ids)
    return assessments._packet(plan, checks, 1, [{"id": key} for key in ids], report)


def _compare(gid: int, run: str, owner: Callable[[], bool]) -> tuple[dict, dict, dict] | None:
    from forven.research_missions import declarations, experiments

    plan = experiments.prepare(market="BTC/USDT", timeframe="4h", source="local", as_of=policy.now())
    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        if not _guard(conn, gid, run, "planning", owner):
            return None
        sample = journal.digest([_SIGNAL, plan["cutoff"]])
        if conn.execute("SELECT 1 FROM research_mainnet_discovery WHERE sample=?", (sample,)).fetchone():
            _record(conn, gid, run, "repeat", hours=24)
            return None
        # Preserve previous exposures across new grants and runs, including incomplete previews.
        prior = [r[0] for r in conn.execute("""
            SELECT id FROM research_evidence WHERE kind='preview' AND experiment_id IN
              (SELECT id FROM research_experiments WHERE json_extract(plan_json,'$.source')='local'
               AND (json_extract(plan_json,'$.rule_digest')=? OR json_extract(plan_json,'$.data_digest')=?))
            ORDER BY rowid""", (plan["rule_digest"], plan["data_digest"]))]
        prior.extend(r[0] for r in conn.execute("""SELECT run FROM research_mainnet_discovery
            WHERE stage='declared' ORDER BY id"""))
        plan["prior_evidence_ids"] = prior
        plan["declaration"] = declarations.declare(plan)
        _record(conn, gid, run, "declared", plan, sample=sample, hours=1)

    def boundary() -> None:
        with db.get_db_best_effort() as conn:
            conn.execute("BEGIN")
            if not _guard(conn, gid, run, stages[-1], owner):
                raise Blocked("stale", "Discovery stopped.")

    def preview(item: dict) -> None:
        with db.get_db_immediate(timeout_seconds=0.5) as conn:
            if not _ready(conn, gid, owner):
                raise Blocked("stale", "Discovery stopped.")
            _record(conn, gid, run, "preview_" + item["scenario"] + "_" + item["leg"], item, hours=1)
            # The next simulation checks the latest journal entry, including this saved prefix.
            stages.append("preview_" + item["scenario"] + "_" + item["leg"])

    stages = ["declared"]
    digest = experiments.plan_digest(plan)
    report = experiments.execute(plan, expected_digest=digest, boundary=boundary, record_preview=preview)
    packet = _packet(plan, report)
    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        if not _guard(conn, gid, run, stages[-1], owner):
            return None
        saved = [json.loads(r[0]) for r in conn.execute("""SELECT payload FROM research_mainnet_discovery
            WHERE run=? AND stage LIKE 'preview_%' ORDER BY id""", (run,))]
        if experiments.report_from_receipts(plan, saved, digest) != report:
            raise Blocked("stale", "Receipt mismatch.")
        _record(conn, gid, run, "measured", {"packet": journal.digest(packet), "report": report}, hours=1)
        if report["conclusion"] not in ("supported_in_scope", "contradicted"):
            _record(conn, gid, run, "inconclusive")
            return None
    return plan, report, packet


def _record_if_run(
    gid: int, run: str, stage: str, data: dict | None = None, *, hours: int | None = 168,
) -> str:
    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        last = _last(conn, gid)
        if (last and last["run"] == run and last["stage"] != stage
                and not conn.execute(
                    "SELECT 1 FROM research_mainnet_discovery WHERE run=? AND stage=?", (run, stage),
                ).fetchone()):
            _record(conn, gid, run, stage, data, hours=hours)
    return stage


def _billing_allows_oauth(conn: sqlite3.Connection) -> bool:
    from forven import billing_guard

    try:
        with db.kv_read_scope(connection=conn):
            return billing_guard.get_daily_cost_cap() <= 0 and not billing_guard.planning_hold(conn)
    except Exception:
        return False


def _has_material_diagnostic(packet: dict) -> bool:
    from forven.research_missions import review_protocol

    return any(item["severity"] == "material" for item in review_protocol._expected(packet).values())


async def _oauth_ready() -> bool:
    from forven import codex_responses
    from forven.auth.store import get_token
    from forven.research_missions import sol_reviewer

    if not sol_reviewer.ready():
        return False
    provider, model = sol_reviewer.active_route()
    if sol_reviewer._is_default_oauth_route(provider, model):
        try:
            token = await asyncio.to_thread(get_token, "openai")
        except Exception:
            return False
        return bool(codex_responses.is_openai_oauth_token(token) and sol_reviewer.ready())
    return True


async def _review_and_commission(
    gid: int, run: str, plan: dict, report: dict, packet: dict, owner: Callable[[], bool],
) -> str:
    from forven.research_missions import experiments, mainnet_creation, sol_reviewer

    if report["conclusion"] == "contradicted":
        with db.get_db_immediate(timeout_seconds=0.5) as conn:
            if not _guard(conn, gid, run, "measured", owner):
                return "stale"
            _record(conn, gid, run, "negative")
            return "negative"
    if _has_material_diagnostic(packet):
        with db.get_db_immediate(timeout_seconds=0.5) as conn:
            if not _guard(conn, gid, run, "measured", owner):
                return "stale"
            _record(conn, gid, run, "objection")
            return "objection"

    digest = experiments.plan_digest(plan)
    try:
        experiments.revalidate(plan, expected_digest=digest)
    except Blocked:
        return _record_if_run(gid, run, "stale", hours=24)

    if not await _oauth_ready():
        return _record_if_run(gid, run, "budget", hours=24)

    request_id = f"mainnet:{run}"
    sol_id = sol_reviewer.identity()
    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        if not _guard(conn, gid, run, "measured", owner):
            return "stale"
        if not _billing_allows_oauth(conn):
            _record(conn, gid, run, "budget", hours=24)
            return "budget"
        now = policy.now()
        dispatch = conn.execute("""SELECT a.at,b.stage FROM research_mainnet_discovery a
            LEFT JOIN research_mainnet_discovery b ON a.run=b.run AND b.stage='reviewed'
            WHERE a.stage='reviewing' ORDER BY a.id DESC LIMIT 1""").fetchone()
        if dispatch and not dispatch["stage"]:
            _record(conn, gid, run, "uncertain", hours=None)
            return "uncertain"
        if dispatch and mainnet._after(dispatch["at"], days=7) > now:
            _record(conn, gid, run, "waiting", hours=24)
            return "waiting"
        _record(conn, gid, run, "reviewing", {
            "request_id": request_id, "identity_digest": sol_id, "packet_digest": journal.digest(packet),
        }, hours=None)

    def authorize() -> bool:
        if not owner():
            return False
        with db.get_db_best_effort(timeout_seconds=0.25) as conn:
            conn.execute("BEGIN")
            return _guard(conn, gid, run, "reviewing", owner)

    try:
        receipt = await sol_reviewer.dispatch(
            packet, request_id=request_id, identity_digest=sol_id, authorize=authorize,
        )
    except Blocked as exc:
        if exc.code == "usage_review":
            return _record_if_run(gid, run, "uncertain", hours=None)
        if exc.code == "route_unavailable":
            return _record_if_run(gid, run, "budget", hours=24)
        return _record_if_run(gid, run, "stale", hours=24)
    except Exception:
        return _record_if_run(gid, run, "uncertain", hours=None)

    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        last = _last(conn, gid)
        if last and last["run"] == run and last["stage"] == "reviewing":
            _record(conn, gid, run, "reviewed", receipt, call=receipt["call_digest"], hours=1)

    try:
        experiments.revalidate(plan, expected_digest=digest)
    except Blocked:
        return _record_if_run(gid, run, "stale")

    try:
        body = sol_reviewer.verify(
            packet, receipt, request_id=request_id, identity_digest=sol_id, conclusion=report["conclusion"],
        )
    except Blocked:
        return _record_if_run(gid, run, "invalid")

    if any(obj.get("severity") == "material" for obj in body.get("objections") or []):
        return _record_if_run(gid, run, "objection")

    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        if not _guard(conn, gid, run, "reviewed", owner):
            return _record_if_run(gid, run, "stale")
        outcome = mainnet_creation.enqueue(
            conn, grant_id=gid, plan=plan, report=report, signal=_SIGNAL,
            review_digest=receipt["receipt_digest"],
            authorize=lambda: _guard(conn, gid, run, "reviewed", owner),
        )
        if outcome["status"] in ("queued", "reused"):
            _record(conn, gid, run, "queued", {
                "task_id": outcome["task_id"], "review_digest": receipt["receipt_digest"],
            })
            return "queued"
        _record(conn, gid, run, "held", {"reason": outcome["reason"]})
        return "held"


async def tick(owner: Callable[[], bool]) -> str:
    """Run at most one bounded local comparison, Sol review and creation intake per week."""
    if not mainnet._enabled() or not owner():
        return "off"
    claimed = _claim(owner)
    if not claimed:
        return "waiting"
    gid, run = claimed
    try:
        measured = _compare(gid, run, owner)
    except Blocked as exc:
        stage = {
            "data_gap": "data",
            "policy_changed": "policy",
            "stale": "stale",
            "inputs_changed": "stale",
        }.get(exc.code, "interrupted")
        return _record_if_run(gid, run, stage, hours=24)
    except Exception:
        return _record_if_run(gid, run, "interrupted", hours=24)
    if measured is None:
        with db.get_db_best_effort(timeout_seconds=0.25) as conn:
            conn.execute("BEGIN")
            last = _last(conn, gid)
            return last["stage"] if last and last["run"] == run else "stale"
    plan, report, packet = measured
    return await _review_and_commission(gid, run, plan, report, packet, owner)
