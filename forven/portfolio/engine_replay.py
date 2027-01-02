"""Background replay only. The scheduler has no path to accept reports or renew grants."""

from __future__ import annotations

import logging
import time
from uuid import uuid4

from forven import db
from forven.gauntlet.worker import owner_is_alive, process_owner
from forven.portfolio import engine_review as review, pool_access as access
from forven.strategies.live_revalidation import ReviewEvidenceError

log = logging.getLogger(__name__)


def _claim(sid: str, source: str) -> dict | None:
    with db.kv_write_scope(timeout_seconds=5) as conn:
        key = review.queue_key()
        queue = access.kv(conn, key)
        job = queue.get(sid, {})
        if job.get("source") == source:
            if job.get("status") != "running" or owner_is_alive(job, max_age=1800):
                return None
        if review.candidates(conn).get(sid, {}).get("source") != source:
            return None
        claim = {"source": source, "status": "running", "attempt": uuid4().hex, **process_owner()}
        access.write(conn, key, {**queue, sid: claim})
        return claim


def _run(sid: str, claim: dict) -> None:
    from forven.api_core import post_backtest_submit
    from forven.api_models import BacktestSubmitBody

    finished = {"source": claim["source"], "attempt": claim["attempt"], "status": "held"}
    try:
        with db.kv_read_scope() as conn:
            conn.execute("BEGIN")
            request = review.replay_request(conn, sid)
        response = post_backtest_submit(BacktestSubmitBody(**request), live_replay=True)
        if response.get("status") != "succeeded":
            raise ReviewEvidenceError("Replay did not complete.")
        finished["result_id"] = response["result_id"]
        with db.kv_read_scope() as conn:
            conn.execute("BEGIN")
            evidence = review.compare(conn, sid, response["result_id"])
        finished.update(evidence, status="matched")
    except Exception as exc:
        log.warning("Live replay held for %s (%s)", sid, type(exc).__name__)
        finished["reason"] = (str(exc) if isinstance(exc, ReviewEvidenceError) else
                              "Check the saved report, data availability and live admission before retrying.")
    with db.kv_write_scope(timeout_seconds=5) as conn:
        key = review.queue_key()
        queue = access.kv(conn, key)
        if queue.get(sid) == claim:
            access.write(conn, key, {**queue, sid: finished})


def retry(sid: str, attempt: str) -> None:
    """Requeue only the displayed report. Never replace an active worker or a new admission."""
    with db.kv_write_scope() as conn:
        key = review.queue_key()
        queue = access.kv(conn, key)
        job = queue.get(sid, {})
        if (job.get("status") not in ("held", "matched") or job["attempt"] != attempt
                or review.candidates(conn).get(sid, {}).get("source") != job["source"]):
            raise ValueError("The replay changed. Refresh the review.")
        del queue[sid]
        access.write(conn, key, queue)


def run_pass() -> int:
    """One scheduler claim, serial backtests under the ordinary subprocess budget."""
    from forven.strategies.registry import discover
    from forven.work_budget import work_budget

    with db.kv_read_scope() as conn:
        conn.execute("BEGIN")
        candidates = review.candidates(conn)
        if not candidates:
            return 0
        queue = access.kv(conn, review.queue_key())
        pending = [item for sid, item in candidates.items()
                   if queue.get(sid, {}).get("source") != item["source"] or queue[sid]["status"] == "running"]
        if pending:
            # Normal startup can precede the first verified exchange snapshot.
            # Defer the pass instead of permanently marking the whole book held.
            try:
                access.account(conn)
            except ValueError:
                return 0
        else:
            notified = access.kv(conn, review.queue_key() + ":notified")
            if all(notified.get(sid) == queue[sid]["attempt"] for sid in candidates):
                return 0
    if not pending:
        _notify_ready()
        return 0
    discover()
    deadline = time.monotonic() + 180
    completed = 0
    for item in pending[:64]:
        if time.monotonic() >= deadline:
            break
        sid = item["strategy_id"]
        if claim := _claim(sid, item["source"]):
            with work_budget(deadline + 90):
                _run(sid, claim)
            completed += 1
    if completed:
        _notify_ready()
    return completed


def _notify_ready() -> None:
    from forven.notifications import emit_notification

    # Computation and delivery are independent. Claim under SQLite's writer
    # lock so a restart or concurrent pass cannot lose or duplicate the notice.
    with db.kv_write_scope(timeout_seconds=5) as conn:
        current = review.candidates(conn)
        queue = access.kv(conn, review.queue_key())
        if not current or any(queue.get(s, {}).get("source") != row["source"]
                              or queue[s]["status"] not in ("matched", "held") for s, row in current.items()):
            return
        receipt = review.queue_key() + ":notified"
        notified = access.kv(conn, receipt)
        attempts = {sid: queue[sid]["attempt"] for sid in current}
        if all(notified.get(sid) == attempt for sid, attempt in attempts.items()):
            return
        matched = sum(queue[s]["status"] == "matched" for s in current)
        emit_notification(
            "live_engine_review", severity="warn", source="live_engine_replay",
            title="Live engine replays ready for review",
            summary=f"{matched} matched, {len(current) - matched} held. Review the results in Operations before resuming entries.",
            dedupe_key=review.queue_key(), local_transaction=conn,
        )
        access.write(conn, receipt, attempts)
