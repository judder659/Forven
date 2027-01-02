"""Read verified Phase 2 measurements into operator history.

This is deliberately narrower than the mission and review views. No prompts,
operator notes, source text, approval actions or provider details are returned.
The version describes retained observations only. It cannot authorize guidance.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3

from forven.research_missions import (
    assessments, budgets, ledger, policy, repository as repo, review_protocol as protocol,
    review_route, review_sources, review_state,
)
from forven.research_missions.models import Blocked, MissionError, OPERATOR
from forven.roster import SKEPTIC_ID


class Unavailable(Exception):
    """A missing, restricted, stale or otherwise unverifiable comparison."""

    def __init__(self) -> None:
        super().__init__("The original comparison and its evidence cannot be verified.")


def _strategy(plan: dict, report: dict) -> tuple[str, str, list[str]]:
    def leg(label: str, item: dict) -> str:
        net = "unavailable" if item["net_pct"] is None else f"{item['net_pct']:+g}%"
        return f"{label} had {item['trades']} closed trades and {item['marked_open']} still open, with net return {net}."

    scope = (
        f"{plan['market']} on {plan['timeframe']} bars, later 30% of the selection sample. "
        f"Fees were {plan['fee_bps']:g} basis points and slippage {plan['slippage_bps']:g} basis points. "
        "Both sides include funding."
    )
    delta = report["difference_pp"]
    difference = "The net difference was unavailable." if delta is None else (
        f"Filtered minus control was {delta:+g} percentage points."
    )
    summary = " ".join((leg("The filtered rule", report["proposed"]), leg("The control", report["control"]), difference))
    limitations = [
        f"Each side needs {plan['minimum_trades']} closed trades. Open positions affect return only.",
        "This selection comparison does not measure forward performance.",
    ]
    if plan["source"] == "synthetic":
        limitations.append("The market data are synthetic.")
    return summary, scope, limitations


def _setting(plan: dict, report: dict) -> tuple[str, str, list[str]]:
    resources, worker = plan["resources"], plan["worker_policy"]
    scope = (
        f"Strategy creation admission limit {plan['baseline']} versus {plan['variant']}. "
        f"The replay allowed one Strategy Developer to run {worker['execution_slots']} idea at a time "
        f"on a {resources['host_slots']}-slot host. "
        f"The scheduler checked for room every {resources['tick_minutes']} minutes."
    )
    legs = [row[side] for row in report["previews"] for side in ("baseline", "variant")]
    durations = [leg["elapsed_min"] for leg in legs]
    scope += (
        f" Settings declaration v{plan['declaration']['schema_version']}. "
        f"The simulated queues ran for {min(durations):g} to {max(durations):g} minutes."
    )
    counts = {(leg["valid"], leg["attempts"]) for leg in legs}
    if len(counts) == 1:
        valid, attempts = counts.pop()
        sample = f"Both limits produced {valid} valid investigations from {attempts} attempts per queue, including rejections."
    else:
        sample = f"The smallest sample was {min(leg['valid'] for leg in legs)} valid investigations per queue."
    for side in ("baseline", "variant"):
        rows = [row[side] for row in report["previews"]]
        sample += (
            f" At limit {plan[side]}, the {len(rows)} queues recorded "
            f"{sum(row['valid_rejections'] for row in rows)} valid rejections, "
            f"{sum(row['failures'] for row in rows)} failures and "
            f"{sum(row['duplicates'] for row in rows)} duplicates."
        )
    # Each repeat must meet the target. A pooled average would mask failed repeats.
    gains = [gain for part in ("primary", "confirmation") for gain in report[part]["repeat_gains_pct"]]
    result = "A throughput comparison was unavailable on at least one queue."
    if None not in gains:
        result = (
            f"Valid investigations per active hour changed by {min(gains):+.2f}% to {max(gains):+.2f}% "
            f"across {len(gains)} paired queues. Each required a {plan['minimum_gain_pct']:g}% gain."
        )
    return f"{sample} {result}", scope, [
        "Simulated workload, service times and costs. A different workload or worker can change the result.",
        "All four queues were seen during development. They cannot provide fresh independent confirmation.",
        "The study changed no operator setting.",
    ]


def _attempt(
    conn: sqlite3.Connection, exp: sqlite3.Row, author: str, number: int, measured: str,
) -> None:
    """Match the completed attempt and its funded declaration without relying on today's task list."""
    completed = conn.execute(
        """SELECT * FROM research_attempts WHERE mission_id=? AND experiment_id=? AND status='completed' LIMIT 2""",
        (exp["mission_id"], exp["id"]),
    ).fetchall()
    if len(completed) != 1:
        raise Unavailable()
    attempt = completed[0]
    if (attempt["step"] != "paired" or attempt["role"] != author or attempt["attempt_number"] != number
            or attempt["ended_at"] != measured or attempt["failure_class"] or attempt["lease"] or attempt["lease_until"]
            or attempt["dispatch_key"] != f"{exp['mission_id']}/{exp['id']}/paired/{number}"):
        raise Unavailable()
    # assessments.current already checks the request and settlement. A damaged
    # restore must not substitute a well-formed receipt from another request.
    receipt = budgets._existing(conn, exp)
    if (not receipt or receipt["max_tokens"] != ledger.FIXTURE_TOKENS or receipt["max_cost_microusd"] != 0
            or receipt["price_basis"] != ledger.MODEL or receipt["receipt_digest"] != repo.digest({
                "id": receipt["id"], "request_digest": receipt["request_digest"], "cost_microusd": 0,
                "input_tokens": ledger.FIXTURE_INPUT, "output_tokens": ledger.FIXTURE_OUTPUT,
            })):
        raise Unavailable()


def _links(conn: sqlite3.Connection, exp: sqlite3.Row, plan: dict, report: dict, measured: str) -> None:
    """The declaration, inputs and started trials must still be visible alongside the four results."""
    if (repo.digest(json.loads(exp["scope_json"])) != exp["scope_digest"]
            or not exp["authored_at"] <= exp["frozen_at"] <= exp["consumed_at"] <= measured):
        raise Unavailable()
    expected = {
        ("declaration", exp["plan_digest"]), ("data_manifest", plan["data_digest"]), ("code", plan["code_digest"]),
        ("parameters", repo.digest([plan["params"], plan["control_params"]])),
    }
    for index, preview in enumerate(report["previews"]):
        expected.add(("preview_started", f"{exp['plan_digest']}/{index}"))
        expected.add(("preview", preview["preview_id"]))
    links = conn.execute(
        """SELECT p.kind,p.reference FROM research_evidence p
           JOIN research_attempts a ON a.id=p.attempt_id AND a.mission_id=p.mission_id AND a.experiment_id=p.experiment_id
           WHERE p.experiment_id=? AND p.mission_id=? AND p.scope_digest=? AND p.visibility='operator'
             AND p.missing_reason IS NULL AND p.as_of BETWEEN ? AND ? AND a.role=? AND a.step='paired'
             AND p.kind IN ('declaration','data_manifest','code','parameters','preview_started','preview')""",
        (exp["id"], exp["mission_id"], exp["scope_digest"], exp["frozen_at"], measured, plan["declaration"]["author"]),
    )
    if {tuple(link) for link in links} != expected:
        raise Unavailable()


def _terms(conn: sqlite3.Connection, row: sqlite3.Row, source: str) -> dict:
    """Match the authorized assignment, even if its model is no longer installed."""
    route = (row["route"], row["model"])
    if route == (protocol.TERMS["provider"], protocol.TERMS["model"]):
        terms, notice = protocol.TERMS, protocol.INDEPENDENCE
    elif route == (review_route.OAUTH_TERMS["provider"], review_route.OAUTH_TERMS["model"]) and source == "synthetic":
        terms, notice = review_route.OAUTH_TERMS, review_route.OAUTH_NOTICE
    elif route == ledger.SKEPTIC_ROUTE and source == "synthetic":
        terms, notice = review_route.LOCAL_TERMS, review_route.LOCAL_NOTICE
    else:
        raise Unavailable()
    mission = repo.get(conn, row["mission_id"])
    event = conn.execute(
        """SELECT payload_json FROM research_events
           WHERE mission_id=? AND actor=? AND action='create' AND created_at=?""",
        (row["mission_id"], OPERATOR, row["created_at"]),
    ).fetchone()
    expected = {"experiment_id": row["experiment_id"], "review_id": row["id"], "terms": terms}
    if (mission["subject"] != "review" or mission["origin"] != "operator" or mission["rule_digest"] != row["packet_digest"]
            or mission["max_tokens"] != terms["max_tokens"] or mission["max_cost_microusd"] != terms["max_cost_microusd"]
            or row["independence"] != notice or not event or json.loads(event[0]) != expected):
        raise Unavailable()
    return terms


def _review_body(
    conn: sqlite3.Connection, row: sqlite3.Row, exp: sqlite3.Row, snapshot: sqlite3.Row, packet: dict, terms: dict,
) -> dict:
    """Revalidate the saved response against the supplied evidence, without invoking a reviewer."""
    ledger.check_receipts(conn, row["mission_id"])
    saved = conn.execute(
        """SELECT d.response_json,d.response_digest,b.*
           FROM research_review_returns d
           JOIN research_review_reports t ON t.review_id=d.review_id AND t.receipt_id=d.receipt_id
           JOIN research_reservations b ON b.id=t.receipt_id AND b.state='settled'
           JOIN research_attempts a ON a.mission_id=b.mission_id AND a.task_id=b.task_id
           JOIN research_events e ON e.mission_id=b.mission_id AND e.action='review_completed'
             AND e.created_at=t.completed_at AND e.actor=a.role AND json_extract(e.payload_json,'$.review_id')=t.review_id
           WHERE d.review_id=? AND b.mission_id=? AND a.id=? AND a.role=?
             AND a.step='review' AND a.attempt_number=1 AND a.experiment_id IS NULL AND a.dispatch_key=b.call_key
             AND a.ended_at=t.completed_at AND a.failure_class IS NULL AND a.lease IS NULL AND a.lease_until IS NULL
             AND b.route=? AND b.price_basis=? AND d.received_at<=t.completed_at AND t.completed_at<?""",
        (row["id"], row["mission_id"], row["attempt_id"], row["reviewer"], row["route"], row["model"], row["deadline"]),
    ).fetchone()
    if not saved or saved["call_key"] != f"review/{row['id']}/1":
        raise Unavailable()
    response = json.loads(saved["response_json"])
    if repo.digest(response) != saved["response_digest"]:
        raise Unavailable()
    if terms == protocol.TERMS:
        body = protocol.validate(packet, response)
    else:
        body = review_route.candidate_body(packet, response, exp["conclusion"], terms)
    if (not review_route.verified_receipt(saved, recorded_terms=terms)
            or saved["request_digest"] != review_route.request_digest(row["id"], exp, snapshot, terms)
            or repo.encode(body) != row["body_json"] or repo.digest(body) != row["body_digest"]):
        raise Unavailable()
    return body


def _review(
    conn: sqlite3.Connection, exp: sqlite3.Row, snapshot: sqlite3.Row, packet: dict, author: str, now: str,
) -> tuple[dict, list[dict], bool]:
    """Use durable events and dispositions. Enrollment and available actions can change between reads."""
    info = {"review_id": None, "review_version": review_state._version(conn, exp["id"]), "review_state": "unreviewed"}
    latest = conn.execute(
        "SELECT id FROM research_reviews WHERE experiment_id=? ORDER BY rowid DESC LIMIT 1", (exp["id"],),
    ).fetchone()
    if not latest:
        return info, [], False
    row = review_state._latest(conn, exp["id"])
    if (not row or row["id"] != latest["id"] or row["reviewer"] != SKEPTIC_ID
            or not snapshot["created_at"] <= row["created_at"] <= now
            or row["packet_digest"] != repo.digest(packet) or row["mission_id"] == exp["mission_id"]):
        raise Unavailable()
    if conn.execute(
        """SELECT 1 FROM research_events e JOIN research_reviews r ON e.mission_id=r.mission_id
           WHERE r.experiment_id=? AND e.created_at>? LIMIT 1""", (exp["id"], now),
    ).fetchone():
        raise Unavailable()
    terms = _terms(conn, row, packet["source"])
    info["review_id"] = row["id"]
    if row["status"] != "completed":
        if row["body_json"]:
            raise Unavailable()
        info["review_state"] = row["status"] if row["status"] in {"queued", "running"} else "blocked"
        return info, [], row["status"] in {"queued", "running"} and row["deadline"] <= now
    if row["mission_state"] != "completed" or not row["created_at"] <= row["completed_at"] <= now:
        raise Unavailable()
    body = _review_body(conn, row, exp, snapshot, packet, terms)
    objections = review_state._objections(conn, row["id"], writable=False, author=author, body=body, can_ask=False)
    allowed = {item["id"] for item in packet["evidence"]}
    decisions = []
    for item in objections:
        for index, reply in enumerate(item["responses"]):
            prior = {**item, "responses": item["responses"][:index]}
            cited = set(reply["evidence_ids"])
            if (not row["completed_at"] <= reply["created_at"] <= now
                    or reply["action"] not in review_state._actions(reply["actor"], author, prior)
                    or (reply["actor"] == author and reply["evidence_ids"] != item["evidence_ids"])
                    or len(cited) != len(reply["evidence_ids"]) or not cited <= allowed
                    or not cited.intersection(item["evidence_ids"])):
                raise Unavailable()
            action = "ask_author" if reply["actor"] == author else reply["action"]
            payload = {"objection_id": item["id"], "evidence_ids": reply["evidence_ids"], "reply_by": reply["actor"]}
            decisions.append((action, reply["created_at"], repo.encode(payload)))
    recorded = conn.execute(
        """SELECT action,created_at,payload_json FROM research_events WHERE mission_id=? AND actor=?
           AND action IN ('ask_author','respond','resolved','refuted','accepted_risk','escalated')""",
        (row["mission_id"], OPERATOR),
    )
    if sorted(decisions) != sorted((action, at, repo.encode(json.loads(payload))) for action, at, payload in recorded):
        raise Unavailable()
    info["review_state"] = "reviewed"
    return info, objections, False


def _project(
    conn: sqlite3.Connection, exp: sqlite3.Row, source: review_sources.CheckedSource | None,
) -> tuple[dict, review_sources.CheckedSource]:
    current = assessments.experiment(conn, exp["id"])
    if (not policy.phase2_enabled() or any(exp[key] != current[key] for key in current.keys())
            or exp["state"] != "closed" or exp["conclusion"] not in {"supported_in_scope", "contradicted", "inconclusive"}):
        raise Unavailable()
    snapshot = conn.execute(
        """SELECT s.* FROM research_assessments s
           JOIN research_events e ON e.mission_id=? AND e.action='evidence_verified' AND e.created_at=s.created_at
           WHERE s.experiment_id=? AND json_extract(e.payload_json,'$.experiment_id')=s.experiment_id""",
        (exp["mission_id"], exp["id"]),
    ).fetchone()
    now = policy.now()
    if not snapshot or snapshot["created_at"] > now:
        raise Unavailable()
    stamp = datetime.fromisoformat(snapshot["created_at"])
    if not stamp.tzinfo or stamp.astimezone(timezone.utc).isoformat(timespec="microseconds") != snapshot["created_at"]:
        raise Unavailable()
    # Rebuild the four measurements and diagnostics against the applicable
    # source permissions, cost policy, registration and current code first.
    assessments.current(conn, exp, snapshot)
    plan, report = json.loads(exp["plan_json"]), json.loads(exp["report_json"])
    _links(conn, exp, plan, report, snapshot["created_at"])
    packet = json.loads(snapshot["packet_json"])
    author = plan["declaration"]["author"]
    _attempt(conn, exp, author, packet["attempts"], snapshot["created_at"])
    review, objections, expired = _review(conn, exp, snapshot, packet, author, now)
    ids = [row["id"] for row in packet["evidence"]]
    references = [exp["id"], exp["mission_id"], *ids]
    if review["review_id"] is not None:
        references.append(review["review_id"])
    if not all(re.fullmatch("[0-9a-f]{32}", key) for key in references):
        raise Unavailable()
    holds = protocol.holds(
        current=True, reviewed=review["review_state"] == "reviewed", independent=False, observation=True,
        rows=packet["diagnostics"], objections=objections, conclusion=exp["conclusion"], author=author,
        declared=plan["declaration"]["diagnostics"],
    )
    describe = _setting if packet["subject"] == "setting" else _strategy
    summary, scope, limitations = describe(plan, report)
    limitations.extend(note["message"] for note in review_state.measured_context(packet))
    if packet["prior_observations"]:
        limitations.append("Related observations were available before the test. Reusing the same inputs cannot independently confirm it.")
    for check in packet["diagnostics"]:
        if check["code"] == "sample" and check["status"] == "unavailable" and packet["subject"] == "strategy":
            limitations.append(f"The smaller sample had {check['value']} closed trades, below the required {check['threshold']}.")
        elif check["status"] == "concern" and check["code"] == "concentration":
            limitations.append("The improvement disappeared after subtracting the strongest week's contribution at fixed capital.")
        elif check["status"] == "concern" and check["code"] == "cost_stress":
            limitations.append("Doubling fees and slippage erased the improvement.")
        elif check["status"] in {"unavailable", "defect", "concern"}:
            label = check["code"].replace("_", " ").capitalize()
            limitations.append(f"{label} check was unavailable." if check["status"] == "unavailable"
                               else f"{label} breached the declared limit.")
    version = repo.digest({
        "input": snapshot["input_digest"], "packet": snapshot["packet_digest"], **review,
        "objections": [
            (item.get("code"), item["kind"], item["severity"], item["evidence_ids"],
             [(reply["actor"], reply["action"], reply["evidence_ids"]) for reply in item["responses"]])
            for item in objections
        ],
    })
    # Expiry affects today's display. The clock alone cannot advance the
    # recorded review version or require the operator to import it again.
    if expired:
        review["review_state"] = "blocked"
        holds.append("The review deadline passed. Check the source mission for the outstanding request.")
    # No candle access until all database authority, links and scopes pass.
    checked = source if source is not None else review_sources.check(conn, exp)
    if plan["source"] == "local" and not checked.stamp:
        raise Unavailable()
    checked.require(conn, exp)
    return {
        "experiment_id": exp["id"], "mission_id": exp["mission_id"], "revision": exp["revision"],
        "subject": packet["subject"], "source": packet["source"], "claim": exp["claim"], "control": exp["control"],
        "conclusion": exp["conclusion"], "summary": summary, "scope": scope, "limitations": limitations,
        "evidence_ids": ids, **review, "holds": holds, "evidence_digest": version, "measured_at": snapshot["created_at"],
    }, checked


def verify_source(
    conn: sqlite3.Connection, exp: sqlite3.Row, *, source: review_sources.CheckedSource | None = None,
) -> tuple[dict, review_sources.CheckedSource]:
    """Return history and the verified source stamp, or raise Unavailable without exposing details.

    Read in a profile transaction. Writers must pass the stamp returned by a
    preceding reader so they never reload candles under a lock.
    """
    try:
        return _project(conn, exp, source)
    except (Blocked, MissionError, TypeError, ValueError, LookupError, AttributeError, OverflowError, OSError,
            RecursionError, sqlite3.DatabaseError):
        raise Unavailable() from None


def project(conn: sqlite3.Connection, exp: sqlite3.Row, *, source: review_sources.CheckedSource | None = None) -> dict:
    """Build an operator-only history record from current evidence."""
    return verify_source(conn, exp, source=source)[0]
