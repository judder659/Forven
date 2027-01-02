"""Operator-only projections. Never start the daemon or touch an exchange here."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from pydantic import Field

from forven.db import get_db_best_effort
from forven.portfolio import accounting, book, confirmation, ledger, quality, scanner_reporting
from forven.portfolio.execution import (
    MAX_BOOK_AGE_MS,
    benchmarks,
    clean_receipt,
    simulated_execution,
)
from forven.portfolio.models import (
    ENGINE,
    Amount,
    Frozen,
    Key,
    Mode,
    PolicySnapshot,
    identity,
)
from forven.portfolio.sizing import ZERO, decimal, fmt
from forven.portfolio.timeline import exit_details

SCHEMA_VERSION = 1
SCANNER = "scanner"


@contextmanager
def read() -> Iterator[sqlite3.Connection]:
    with get_db_best_effort(0.25) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        yield conn


def _iso(at: int) -> str:
    return datetime.fromtimestamp(at / 1000, timezone.utc).isoformat()


def _batch(row: sqlite3.Row | None) -> dict | None:
    if not row:
        return None
    data = dict(row)
    summary = json.loads(data.pop("summary"))
    summary.pop("observation_groups", None)
    return {
        **data,
        **summary,
        "complete": bool(data["complete"]),
        "as_of": _iso(data["as_of_ms"]),
    }


def _latest(
    conn: sqlite3.Connection, scope: str, *, complete: bool = False
) -> dict | None:
    clause = " AND complete=1" if complete else ""
    return _batch(
        conn.execute(
            f"""SELECT * FROM portfolio_batches WHERE scope=? AND mode='observe' AND run_id='scanner'{clause}
            ORDER BY as_of_ms DESC,batch_id DESC LIMIT 1""",
            (scope,),
        ).fetchone()
    )


class ExecutionSchemaUnavailable(RuntimeError):
    """A partial installation cannot provide reliable order or risk evidence."""


def _require_execution_schema(conn: sqlite3.Connection) -> None:
    count = conn.execute(
        """SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN (
               'portfolio_strict_preflights', 'portfolio_strict_submissions',
               'portfolio_strict_intents', 'portfolio_strict_context',
               'portfolio_strict_acknowledgements', 'portfolio_first_protection',
               'portfolio_stop_changes')"""
    ).fetchone()[0]
    if count != 7:
        raise ExecutionSchemaUnavailable("portfolio_schema_incomplete")


def _incumbent(conn: sqlite3.Connection) -> dict:
    _require_execution_schema(conn)
    view = book.read(conn)
    key = identity(view["scope"])
    recent = _latest(conn, key)
    complete = (
        recent if recent and recent["complete"] else _latest(conn, key, complete=True)
    )
    if recent and not recent["complete"]:
        view["reasons"] = sorted({*view["reasons"], "batch_incomplete"})
        view["available"] = False
        view["budget"]["remaining_usd"] = None
        for wallet in view["wallets"]:
            wallet["remaining_usd"] = None
        view["floors"].update(daily_room_usd=None, drawdown_room_usd=None)
    # Include late order evidence even when the open book did not change.
    orders = confirmation.recent(conn, key)
    return {
        **view,
        "schema_version": SCHEMA_VERSION,
        "as_of": _iso(view["as_of_ms"]),
        "scope_id": key,
        "engine": ENGINE,
        "policy_revision": None,
        "managed": False,
        "revision": identity(
            view["snapshot_id"], recent and recent["batch_id"], orders
        ),
        "orders": orders,
        "latest": recent,
        "last_complete": complete,
        "reservations": [],
    }


def snapshot() -> dict:
    from forven.runtime_health import portfolio_runtime

    with read() as conn:
        result = _incumbent(conn)
        daemon = book.kv(conn, "daemon_state").get("runtime_code_fingerprint")
        receipts = scanner_reporting.installed(conn)
    result["runtime"] = {**portfolio_runtime(daemon), "scanner_receipts": receipts}
    result["revision"] = identity(result["revision"], result["runtime"])
    return result


def _run_view(
    conn: sqlite3.Connection, mode: Mode, run_id: str
) -> tuple[str, str, int]:
    # A batch ID is causal. Appending future events may reuse an identical
    # decision in multiple experiments. Its execution events belong to one path.
    if mode == "observe":
        if run_id != SCANNER:
            raise ValueError("wrong_run")
        return (
            identity(book.account_scope(book.kv(conn, "daemon_state"))),
            "b.run_id=?",
            time.time_ns() // 1_000_000,
        )
    predicate = """b.batch_id IN (
        SELECT p.batch_id FROM portfolio_run_batches p JOIN portfolio_runs r USING(run_id) WHERE p.path_id=?
    )"""
    for clause in (
        predicate,
        """b.run_id=? AND NOT EXISTS (
            SELECT 1 FROM portfolio_run_batches p WHERE p.batch_id=b.batch_id
    )""",
    ):
        matches = conn.execute(
            f"""SELECT b.scope,max(b.as_of_ms) FROM portfolio_batches b WHERE b.mode=? AND {clause}
                GROUP BY b.scope LIMIT 2""",
            (mode, run_id),
        ).fetchall()
        if len(matches) == 1:
            return str(matches[0][0]), clause, int(matches[0][1])
    raise LookupError("run_unknown")


LotFilter = Literal[
    "fits", "full_short", "stage_short", "bound_short", "unknown_short", "unchecked"
]


def _observation_window(
    conn: sqlite3.Connection,
    scope: str,
    start: int,
    end: int,
    cursor_ms: int | None,
    limit: int,
    outcome: str | None,
    reason: str | None,
    lot: str | None,
) -> tuple[Counter[tuple], int, int] | None:
    """Count the entire window and bound the detail query to the next page.

    A scan writes every decision at its own timestamp. Include *all* scans
    tied with a cursor, as only the full decision IDs can break that tie.
    Older records with no histogram fall back to the original detail query.
    """
    groups: Counter[tuple] = Counter()
    needed = limit + 1
    newest, oldest = -1, end
    for at, complete, encoded in conn.execute(
        """SELECT as_of_ms,complete,json_extract(summary,'$.observation_groups')
           FROM portfolio_batches WHERE scope=? AND mode='observe' AND run_id=?
             AND as_of_ms BETWEEN ? AND ? ORDER BY as_of_ms DESC""",
        (scope, SCANNER, start, end),
    ):
        if encoded is None:
            return None
        matches = 0
        for result, code, classification, amount in json.loads(encoded):
            if (
                (outcome is not None and result != outcome)
                or (reason is not None and code != reason)
                or (lot is not None and classification != lot)
            ):
                continue
            groups[result, code, classification, complete] += amount
            matches += amount
        if needed > 0 and matches and (cursor_ms is None or at <= cursor_ms):
            newest = max(newest, at)
            oldest = at
            if at != cursor_ms:
                needed -= matches
    return groups, oldest, newest


def decisions(
    *,
    mode: Mode = "observe",
    run_id: str = SCANNER,
    batch_id: str | None = None,
    asset: str | None = None,
    strategy_id: str | None = None,
    family: str | None = None,
    outcome: str | None = None,
    reason: str | None = None,
    side: str | None = None,
    stage: str | None = None,
    lot_check: LotFilter | None = None,
    cursor: str | None = None,
    as_of_ms: int | None = None,
    since_ms: int | None = None,
    limit: int = 30,
    scope_id: str | None = None,
) -> dict:
    """A stable, descending keyset cursor bound to the original window and filters."""
    with read() as conn:
        scope, run_clause, default_end = _run_view(conn, mode, run_id)
        if scope_id and scope_id != scope:
            raise ledger.Conflict("scope_changed")
        filters = dict(
            batch_id=batch_id,
            asset=asset,
            strategy_id=strategy_id,
            family=family,
            outcome=outcome,
            reason=reason,
            side=side,
            stage=stage,
        )
        if not 1 <= limit <= 100:
            raise ValueError("page_size")
        if cursor:
            try:
                end, at, key, token = cursor.split(".")
                at, end = int(at), int(end)
                if not (0 <= at <= end <= 2**53 and len(key) == 64) or (
                    as_of_ms is not None and as_of_ms != end
                ):
                    raise ValueError
            except (ValueError, TypeError) as exc:
                raise ValueError("cursor_invalid") from exc
        else:
            end = as_of_ms if as_of_ms is not None else default_end
        fingerprint = identity(mode, run_id, scope, end, since_ms, filters, lot_check)
        if cursor and token != identity(fingerprint, at, key):
            raise ValueError("cursor_invalid")
        args: list[Any] = [scope, mode, run_id, end, since_ms or 0]
        clause = f"b.scope=? AND b.mode=? AND {run_clause} AND d.as_of_ms<=? AND d.as_of_ms>=?"
        for column, value in filters.items():
            if value is not None:
                clause += f" AND d.{column}=?"
                args.append(value)
        source = "FROM portfolio_decisions d JOIN portfolio_batches b ON d.batch_id=b.batch_id WHERE "
        lot = "NULL"
        if mode == "observe":
            legacy = (
                "(SELECT legacy_lot_check FROM portfolio_scan_refusals s WHERE s.decision_id=d.decision_id)"
                if scanner_reporting.installed(conn)
                else "NULL"
            )
            lot = f"coalesce(json_extract(d.payload,'$.lot_check'),{legacy},'unchecked')"
        if lot_check:
            if mode != "observe":
                raise ValueError("observation_filter_only")
            clause += f" AND {lot}=?"
            args.append(lot_check)
        # Count the entire selected window before paging. These are scanner
        # observations. Multiple evaluations may concern the same signal.
        counts: Counter[str] = Counter()
        reasons: Counter[str] = Counter()
        lots: Counter[str] = Counter()
        incomplete = 0
        window = None
        if mode == "observe" and all(
            v is None for v in (batch_id, asset, strategy_id, family, side, stage)
        ):
            window = _observation_window(
                conn,
                scope,
                since_ms or 0,
                end,
                at if cursor else None,
                limit,
                outcome,
                reason,
                lot_check,
            )
        if window is not None:
            groups, oldest, newest = window
            grouped = ((*k, n) for k, n in groups.items())
            clause += " AND b.as_of_ms BETWEEN ? AND ?"
            args += [oldest, newest]
        else:
            grouped = conn.execute(
                f"SELECT d.outcome,d.reason,{lot},b.complete,count(*) "
                + source
                + clause
                + " GROUP BY 1,2,3,4",
                args,
            )
        for result, code, classification, complete, amount in grouped:
            counts[result] += amount
            if code:
                reasons[code] += amount
            if classification:
                lots[classification] += amount
            if not complete:
                incomplete += amount
        if cursor:
            clause += " AND (d.as_of_ms,d.decision_id)<(?,?)"
            args += [at, key]
        rows = conn.execute(
            f"SELECT d.as_of_ms,d.decision_id,d.payload,b.complete,{lot} AS classification "
            + source
            + clause
            + " ORDER BY d.as_of_ms DESC,d.decision_id DESC LIMIT ?",
            [*args, limit + 1],
        ).fetchall()
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            at, key = last["as_of_ms"], last["decision_id"]
            next_cursor = f"{end}.{at}.{key}.{identity(fingerprint, at, key)}"
        return {
            "schema_version": SCHEMA_VERSION,
            "scope_id": scope,
            "mode": mode,
            "run_id": run_id,
            "as_of_ms": end,
            "as_of": _iso(end),
            "next_cursor": next_cursor,
            "counts": dict(counts),
            "reasons": dict(reasons),
            "lot_checks": dict(lots) if mode == "observe" else None,
            "incomplete_observations": incomplete,
            "total": sum(counts.values()),
            "items": [
                {
                    **json.loads(row["payload"]),
                    **({"lot_check": row["classification"]}
                       if row["classification"] not in (None, "unchecked") else {}),
                    "as_of_ms": row["as_of_ms"],
                    "complete": bool(row["complete"]),
                }
                for row in rows[:limit]
            ],
        }


def _trade_evidence(conn: sqlite3.Connection, row: dict) -> dict | None:
    from forven.trade_state import parse_trade_signal_data

    if not row.get("trade_id"):
        return None
    _require_execution_schema(conn)
    trade = conn.execute(
        """SELECT status,signal_data,fill_entry_price,fill_exit_price,closed_at,size
           FROM trades WHERE id=? AND execution_type='live'""",
        (row["trade_id"],),
    ).fetchone()
    if not trade:
        return None
    sd = parse_trade_signal_data(trade["signal_data"])
    if sd.get("portfolio_decision_id") != row["decision_id"]:
        return None
    authorization = conn.execute(
        """SELECT p.claimed_ms,p.confirmed_ms,p.units,p.worst_price,p.upper_price,p.stop,p.reserved_usd,
                  s.submitted_ms AS order_claimed_ms,s.price_limit,e.refused_ms,
                  CASE WHEN a.stop_id IS NOT NULL THEN a.received_ms END AS stop_ack_ms,
                  f.observed_ms AS protection_verified_ms, f.kind AS protection_kind,a.evidence
           FROM portfolio_strict_preflights p
           LEFT JOIN portfolio_strict_acknowledgements a USING(trade_id)
           LEFT JOIN portfolio_first_protection f USING(trade_id)
           LEFT JOIN portfolio_strict_submissions s USING(trade_id)
           LEFT JOIN portfolio_strict_intents e USING(trade_id)
           WHERE p.trade_id=?""",
        (row["trade_id"],),
    ).fetchone()
    proof = dict(authorization) if authorization else {}
    evidence = proof.pop("evidence", None)
    return {
        "authorization": proof or None,
        "stop_changes": [
            dict(r)
            for r in conn.execute(
                """SELECT at_ms,source,units,previous_stop,stop,mark,risk_usd FROM portfolio_stop_changes
               WHERE trade_id=? ORDER BY seq DESC LIMIT 20""",
                (row["trade_id"],),
            )
        ],
        "status": trade["status"],
        "closed_at": trade["closed_at"],
        "entry": clean_receipt(json.loads(evidence))
        if evidence
        else clean_receipt(sd.get("portfolio_execution")),
        "exit": clean_receipt(sd.get("portfolio_exit_execution")),
        "entry_price": fmt(decimal(trade["fill_entry_price"]))
        if trade["fill_entry_price"]
        else None,
        "exit_price": fmt(decimal(trade["fill_exit_price"]))
        if trade["fill_exit_price"]
        else None,
        "pending": bool(
            sd.get("pending_open_reconcile")
            or sd.get("pending_close_reconcile")
            or (trade["status"] == "OPEN" and not trade["fill_entry_price"])
        ),
    }


def decision(decision_id: str, run_id: str | None = None) -> dict:
    with read() as conn:
        data = conn.execute(
            """SELECT b.*,d.payload AS decision,i.payload AS inputs,i.digest AS digest
               FROM portfolio_decisions d JOIN portfolio_batches b USING(batch_id)
               JOIN portfolio_inputs i USING(batch_id) WHERE d.decision_id=?""",
            (decision_id,),
        ).fetchone()
        if not data:
            raise LookupError("decision_unknown")
        if identity(data["inputs"]) != data["digest"]:
            raise ledger.Conflict("input_changed")
        row = json.loads(data["decision"])
        original = [
            json.loads(r[0])
            for r in conn.execute(
                "SELECT payload FROM portfolio_decisions WHERE batch_id=? ORDER BY rowid",
                (data["batch_id"],),
            )
        ]
        if row["decision_id"] != decision_id or identity(original) != json.loads(
            data["summary"]
        ).get("decision_digest"):
            raise ledger.Conflict("decision_changed")
        live = data["mode"] == "observe"
        values = json.loads(data["inputs"])
        sid = row["strategy_id"]
        if live:
            if identity(book.account_scope(book.kv(conn, "daemon_state"))) != data["scope"]:
                raise ledger.Conflict("scope_changed")
            intent = values["signals"].get(sid)
            if not row.get("lot_check") and scanner_reporting.installed(conn):
                cause = conn.execute(
                    "SELECT legacy_lot_check FROM portfolio_scan_refusals WHERE decision_id=?",
                    (decision_id,),
                ).fetchone()
                if cause and cause[0]:
                    row.update(lot_check=cause[0], lot_check_source="legacy_quantities")
            snapshot_data = values["snapshot"]
            policy = None
        else:
            batch = ledger.load(conn, data["batch_id"])
            intent = next(
                i.model_dump(mode="json")
                for i in batch.intents
                if i.intent_id == row["intent_id"]
            )
            snapshot_data = values["snapshot"]
            policy = values["policy"]
        competitors = []
        competitor_keys = set(row.get("competitor_ids", ()))
        if competitor_keys:
            for other in conn.execute(
                "SELECT decision_id,intent_id,strategy_id,outcome FROM portfolio_decisions WHERE batch_id=?",
                (data["batch_id"],),
            ):
                if competitor_keys.intersection(
                    (other["decision_id"], other["intent_id"], other["strategy_id"])
                ):
                    competitors.append(dict(other))
        event_scope = (
            identity("rehearsal", batch.snapshot.scope)
            if data["mode"] == "rehearsal"
            else data["scope"]
        )
        paths = conn.execute(
            """SELECT p.path_id,r.run_id FROM portfolio_run_batches p
               LEFT JOIN portfolio_runs r USING(run_id) WHERE p.batch_id=?""",
            (data["batch_id"],),
        ).fetchall()
        if paths:
            valid = {p[0] for p in paths if p[1]}
            if run_id is None and len(valid) == 1:
                run_id = next(iter(valid))
            if run_id not in valid:
                raise ledger.Conflict("run_selection_required")
            event_scope = run_id
        elif run_id and run_id != data["run_id"]:
            raise ledger.Conflict("run_changed")
        events = conn.execute(
            """SELECT kind,occurred_ms,received_ms,payload FROM portfolio_events
               WHERE scope=? AND subject=? ORDER BY received_ms,seq""",
            (event_scope, decision_id),
        ).fetchall()
        timeline = [{**dict(e), "payload": json.loads(e["payload"])} for e in events]
        trade = _trade_evidence(conn, row) if live else None
        if trade is not None:
            trade["exits"] = [
                exit_details(evt["payload"], row["side"], include_quotes=True)
                for evt in timeline
                if evt["kind"] == "exit_report"
            ]
        observed = (trade or {}).get("entry") or row.get("execution")
        market_evidence = benchmarks(
            row,
            intent,
            snapshot_data,
            timeline,
            live=live,
            order=observed,
            max_age_ms=MAX_BOOK_AGE_MS if live else batch.policy.max_age_ms,
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": data["mode"],
            "scope_id": data["scope"],
            "as_of": _iso(data["as_of_ms"]),
            "as_of_ms": data["as_of_ms"],
            "complete": bool(data["complete"]),
            "run_id": run_id or data["run_id"],
            "snapshot_id": data["snapshot_id"],
            "policy_revision": data["policy_revision"],
            "intent": intent,
            "decision": row,
            "snapshot": snapshot_data,
            "policy": policy,
            "competitors": competitors,
            "batch": {
                k: v
                for k, v in json.loads(data["summary"]).items()
                if k != "observation_groups"
            },
            "events": timeline,
            "market_evidence": market_evidence,
            "simulated_execution": simulated_execution(row, timeline)
            if data["mode"] in {"paper", "shadow", "replay"}
            else None,
            "current_trade": trade,
        }


def performance(days: int, end_ms: int | None = None) -> dict:
    end = (
        datetime.now(timezone.utc)
        if end_ms is None
        else datetime.fromtimestamp(end_ms / 1000, timezone.utc)
    )
    start = end - timedelta(days=days)
    with read() as conn:
        result = accounting.audit_closes(conn, start, end)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        quality_report = quality.measure(
            conn,
            (start - epoch) // timedelta(milliseconds=1),
            (end - epoch) // timedelta(milliseconds=1),
        )
        impact = accounting.sizing_impact(
            dict(r)
            for r in conn.execute(
                """SELECT size,fill_entry_price,signal_data FROM trades
               WHERE execution_type='live' AND opened_at>=? AND opened_at<?""",
                (start.isoformat(), end.isoformat()),
            )
        )
    return {
        **result,
        "schema_version": SCHEMA_VERSION,
        "sizing": impact,
        "quality": quality_report,
        "days": days,
        "wallet_reconciliation": None,
        "reasons": ["cash_history_missing"],
    }


class Preview(Frozen):
    batch_id: Key
    snapshot_id: Key
    revision: Key
    total_usd: Annotated[Amount, Field(le=10**9)]
    per_order_usd: Annotated[Amount, Field(le=10**9)]


def preview(request: Preview) -> dict:
    """Counterfactual on one named sealed batch. Never impute missing live inputs."""
    with read() as conn:
        data = conn.execute(
            "SELECT * FROM portfolio_batches WHERE batch_id=?",
            (request.batch_id,),
        ).fetchone()
        if not data:
            raise LookupError("batch_unknown")
        if data["snapshot_id"] != request.snapshot_id or data["mode"] == "observe":
            raise ledger.Conflict(
                "snapshot_changed"
                if data["mode"] != "observe"
                else "sealed_inputs_required"
            )
        if data["policy_revision"] != request.revision:
            raise ledger.Conflict("policy_changed")
        original = ledger.load(conn, request.batch_id)
        if data["mode"] != "replay":
            latest = conn.execute(
                """SELECT batch_id FROM portfolio_batches WHERE scope=? AND mode=? AND run_id=?
                   ORDER BY as_of_ms DESC,batch_id DESC LIMIT 1""",
                (data["scope"], data["mode"], data["run_id"]),
            ).fetchone()
            if not latest or latest[0] != request.batch_id:
                raise ledger.Conflict("snapshot_changed")
    replacement = PolicySnapshot.model_validate(
        {
            **original.policy.model_dump(),
            "revision": identity("preview", request),
            "total_usd": request.total_usd,
            "per_order_usd": request.per_order_usd,
        }
    )
    simulated = original.model_copy(
        update={"mode": "replay", "run_id": "preview", "policy": replacement}
    )
    result = ledger.evaluations(simulated)
    risk = sum((decimal(d["risk_usd"]) for d in result["decisions"]), ZERO)
    return {
        "schema_version": SCHEMA_VERSION,
        "hypothetical": True,
        "base_batch_id": request.batch_id,
        "snapshot_id": request.snapshot_id,
        "policy_revision": replacement.revision,
        "risk_usd": fmt(risk),
        **result["summary"],
        "items": result["decisions"],
    }
