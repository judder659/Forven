"""Review identical engine replays for retained, already-admitted shared-pool strategies."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from forven import db, engine_provenance, position_caps, scored_artifacts, shared_pool
from forven.gauntlet.portfolio_series import FileRevision
from forven.portfolio import book, ownership, pool_access as access
from forven.portfolio.guards import generation
from forven.portfolio.models import identity
from forven.result_artifacts import safe_result_artifact_key
from forven.strategies import live_revalidation as live
from forven.strategies.execution_check import _backtest_summary
from forven.strategies.execution_contract import scanner_execution_bindings
from forven.strategies.identity import execution_identity_error
from forven.strategies.sizing import has_live_protective_stop
from forven.transition_evidence import VISIBLE_BASELINE_SQL, evidence_timestamp, result_object

CONFIRM = "RENEW LIVE"


def queue_key() -> str:
    return f"forven:pool:engine_replays:v{engine_provenance.BACKTEST_ENGINE_VERSION}"


def candidates(conn: sqlite3.Connection) -> dict[str, dict]:
    """Find engine holds only. A rollback, new trial or inactive admission is never a renewal."""
    if not shared_pool.pool_active(access.kv(conn, "forven:settings")):
        return {}
    grants = access.kv(conn, access.APPROVALS)
    result = {}
    for row in conn.execute("SELECT id,stage FROM strategies WHERE stage IN ('live_graduated','live','deployed') ORDER BY id"):
        sid = row["id"]
        grant = grants.get(sid) or {}
        if not isinstance(grant, dict) or grant.get("kind") != "retained":
            continue
        prior = live.accepted_live_baseline(conn, dict(row))
        version = (prior.get("contract") or {}).get("engine_version")
        if type(version) is int and 0 < version < engine_provenance.BACKTEST_ENGINE_VERSION:
            result[sid] = {"strategy_id": sid, "previous_version": version,
                           "source": identity(prior, grant, engine_provenance.BACKTEST_ENGINE_VERSION)}
    return result


def _report(conn: sqlite3.Connection, sid: str, result_id: str) -> sqlite3.Row:
    row = conn.execute(
        f"SELECT br.* FROM backtest_results br WHERE br.strategy_id=? AND br.result_id=? AND {VISIBLE_BASELINE_SQL}",
        (sid, result_id),
    ).fetchone()
    if not row:
        raise live.ReviewEvidenceError("Saved backtest is missing or unavailable.")
    return row


def _trades(report: sqlite3.Row, count: int, accepted: dict | None = None) -> list[dict]:
    from forven import api_core

    # Read only the writer's own stem. A pending publication or a lost binding
    # must never fall back to the less specific checks for pre-manifest history.
    rid = report["result_id"]
    config, metrics = json.loads(report["config_json"]), json.loads(report["metrics_json"])
    try:
        if safe_result_artifact_key(rid) != rid:
            raise ValueError("ambiguous_result")
        files = scored_artifacts.verified_files(report["strategy_id"], report, config, metrics, accepted)
        if not files and "scored_input_sha256" in config:
            raise ValueError("missing_publication")
        root = next(Path(root) for root in api_core._result_data_dirs() if (Path(root) / f"{rid}_trades.json").exists())
        for suffix, digest in files.items():
            if suffix != "trades":
                FileRevision.inspect(str(root / f"{rid}_{suffix}.json"), digest)
        rows = FileRevision.inspect(str(root / f"{rid}_trades.json"), files.get("trades")).load()
    except (OSError, ValueError, RecursionError, StopIteration) as exc:
        raise live.ReviewEvidenceError(
            "The saved evidence is incomplete or trades differ from the published ledgers. Check the original report."
        ) from exc
    required = {"entry_time", "exit_time", "entry_price", "exit_price", "direction", "size", "pnl", "pnl_pct"}
    if (type(count) is not int or count < 1 or not isinstance(rows, list) or len(rows) != count
            or any(not isinstance(t, dict) or t.get("return_estimated")
                   or any(t.get(k) in (None, "") for k in required)
                   or any(type(t[k]) not in (int, float) or not math.isfinite(t[k]) or t[k] <= 0
                          for k in ("entry_price", "exit_price", "size"))
                   or any(type(t[k]) not in (int, float) or not math.isfinite(t[k]) for k in ("pnl", "pnl_pct"))
                   for t in rows)):
        raise live.ReviewEvidenceError("The complete trade history is required.")
    return rows


def _cutoff() -> datetime | None:
    from forven.research_contract import research_holdout_settings, research_read_cutoff
    from forven.research_holdout import protected_cutoff

    try:
        cutoff = research_read_cutoff()
        # A caller's temporary read exemption never transfers to an approval.
        return cutoff if cutoff is not None else protected_cutoff(research_holdout_settings())
    except ValueError as exc:
        raise live.ReviewEvidenceError("Check the held-back data cutoff in research settings before replay.") from exc


def _check_window(report: sqlite3.Row) -> None:
    config = result_object(report["config_json"])
    metrics = result_object(report["metrics_json"])
    if config is None or metrics is None:
        raise live.ReviewEvidenceError("The saved report is unreadable. Check its settings and metrics.")
    pin = evidence_timestamp(config.get("as_of"))
    end = evidence_timestamp(report["end_date"])
    created = evidence_timestamp(report["created_at"])
    warnings = config.get("warnings", [])
    if (config.get("whole_window") is not True or metrics.get("scored_window") != "whole"
            or config.get("start") != report["start_date"] or config.get("end") != report["end_date"]
            or not end or not pin or not created or not end <= pin <= created
            or not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings)):
        raise live.ReviewEvidenceError("A dated full-window report with consistent settings is required.")
    cutoff = _cutoff()
    if cutoff is not None and end >= cutoff:
        raise live.ReviewEvidenceError("The report dates overlap held-back data.")


def original(conn: sqlite3.Connection, sid: str) -> tuple[dict, dict, sqlite3.Row]:
    grant, row, admission = access.admission_record(conn, sid)
    if hold := access.increase_hold(conn, sid):
        raise live.ReviewEvidenceError(hold)
    prior = live.accepted_live_baseline(conn, row)
    _, _, previous = scanner_execution_bindings(row, read_conn=conn, include_exit_settings=True)
    latest = conn.execute(
        """SELECT MAX(id) FROM strategy_events WHERE strategy_id=? AND from_state=to_state
           AND to_state IN ('live_graduated','live','deployed')
           AND CASE WHEN json_valid(details_json) THEN json_extract(details_json,'$.event') END='live_execution_baseline'""",
        (sid,),
    ).fetchone()[0]
    if (not previous or execution_identity_error(row, previous["runtime_type"]) or previous != prior.get("contract") or grant.get("kind") != "retained"
            or grant.get("size_pct") != 100 or sid in access.kv(conn, access.TRIALS)
            or admission["size_locked"] != 0 or admission["demotion_count"] != 0
            or row["stage"] != row["status"] or not latest or grant.get("baseline") != latest
            or grant["contract"] != identity({**previous, "result_id": prior["result_id"]})
            or not has_live_protective_stop(previous)):
        raise live.ReviewEvidenceError("The existing approval or strategy settings changed.")
    report = _report(conn, sid, prior["result_id"])
    if previous["execution_controls"] is not None or previous["regime_gate"] or not previous["include_funding"]:
        raise live.ReviewEvidenceError("An unchanged, dated full-window baseline with verified funding is required.")
    _check_window(report)
    live._check_report_identity(row, report, previous, admission=live._latest_live_admission(conn, sid), require_fresh=True)
    live._check_live_report(conn, report, previous, require_dates=True)
    return row, prior, report


def replay_request(conn: sqlite3.Connection, sid: str) -> dict:
    _, prior, report = original(conn, sid)
    cfg = json.loads(report["config_json"])
    _trades(report, json.loads(report["metrics_json"])["total_trades"], prior)
    contract = prior["contract"]
    return {**{k: contract[k] for k in ("timeframe", "initial_capital", "fee_bps", "slippage_bps", "trade_mode", "leverage")},
            "strategy_id": sid, "symbol": report["symbol"], "whole_window": True, "preserve_result": True,
            "start": report["start_date"], "end": report["end_date"], "as_of": cfg["as_of"]}


def compare(conn: sqlite3.Connection, sid: str, result_id: str) -> dict:
    """Reconstruct the comparison from local evidence, including on operator submission."""
    row, prior, old = original(conn, sid)
    result = _report(conn, sid, result_id)
    _check_window(result)
    new = live.validated_live_contract(
        conn, row, result, admission=live._latest_live_admission(conn, sid), accepted=prior,
    )
    before, after = (json.loads(r["config_json"]) for r in (old, result))
    previous, current = (json.loads(r["metrics_json"]) for r in (old, result))
    if (after.get("live_engine_replay") is not True
            or any(after.get(k) != before.get(k) for k in ("start", "end", "as_of", "warnings", "data_venue"))
            or any(result[k] != old[k] for k in ("start_date", "end_date", "symbol", "timeframe"))
            or new != {**prior["contract"], "engine_version": engine_provenance.BACKTEST_ENGINE_VERSION}):
        raise live.ReviewEvidenceError("Replayed settings, dates or warnings changed.")
    old_data, new_data = before.get("data_identity", {}), after.get("data_identity", {})
    if any(old_data.get(key) != new_data.get(key)
           for key in ("source", "market", "venue", "months_version", "months_window", "months") if key in old_data):
        raise live.ReviewEvidenceError("The replay used different market data. Check the original and replay reports.")
    # An append outside the scored window may change a lake fingerprint.
    # A changed input inside the scored frame is a different backtest, even
    # when this strategy happened to emit identical signals.
    if "scored_input_sha256" in before and after.get("scored_input_sha256") != before["scored_input_sha256"]:
        raise live.ReviewEvidenceError("The replay used different scored inputs. Check the original and replay reports.")
    trades = _trades(old, previous["total_trades"], prior)
    if trades != _trades(result, current["total_trades"]):
        raise live.ReviewEvidenceError("Replayed trades differ from the accepted trades.")
    old_files = before.get(scored_artifacts.KEY, {}).get("files", {})
    new_files = after.get(scored_artifacts.KEY, {}).get("files", {})
    if any(new_files.get(k) != old_files[k] for k in ("equity", "trades_is") if k in old_files):
        raise live.ReviewEvidenceError("The scored ledgers changed. Check the original and replay reports.")
    # Ancillary feed coverage may improve as history fills in. Never ignore a loss of coverage.
    for key in ("open_interest_coverage_pct", "ls_ratio_coverage_pct", "taker_ratio_coverage_pct"):
        if (type(previous.get(key)) in (int, float) and type(current.get(key)) in (int, float)
                and 0 <= previous[key] < current[key] <= 100):
            previous.pop(key)
            current.pop(key)
    for metrics in (previous, current):
        metrics.pop("execution_contract", None)
        metrics.pop("engine_version", None)
    if previous != current:
        raise live.ReviewEvidenceError("Replayed performance, funding or coverage changed.")
    summary = _backtest_summary(result, new)
    if any(summary[k] is None for k in ("total_return_pct", "max_drawdown_pct", "win_rate", "sharpe")):
        raise live.ReviewEvidenceError("Incomplete performance evidence.")
    return {**summary, "symbol": result["symbol"], "timeframe": result["timeframe"],
            "previous_result_id": prior["result_id"], "previous_created_at": old["created_at"],
            "warnings": after.get("warnings", []),
            "comparison": identity(dict(old), dict(result), trades),
            "review_id": live.backtest_review_id(live.review_context(conn, row, prior), result)}


def _account_check(conn: sqlite3.Connection) -> tuple[str, str]:
    from forven import live_netting
    from forven.api_domains import trading
    from forven.exchange.risk import admission_halt_reason

    if halt := admission_halt_reason(conn):
        raise live.ReviewEvidenceError(f"{halt}. Entries and renewal remain on hold.")
    state = access.kv(conn, "daemon_state")
    network = "testnet" if trading._resolve_exchange_testnet() else "mainnet"
    scope = trading.current_account_scope()
    if (ownership.incumbent_hold() or trading.get_execution_mode() != "live" or not scope
            or identity(network, scope) != access.account(conn)):
        raise ValueError("Check live mode, account routing and trading holds.")
    equity = access.equity(conn)
    snapshot = book.read(conn)
    if not snapshot["available"] or snapshot["exit_health"] != "monitored":
        raise ValueError("Review position reconciliation and protection first.")
    account = state["exchange_account"]
    try:
        rows, reservations = shared_pool.reviewed_inventory(conn, account)
        netted = live_netting.settings()["live_netting_enabled"] and not account.get("books")
        positions, verified_value = shared_pool.checked_positions(state, rows, netted=netted)
        if not verified_value:
            raise ValueError("positions_unverified")
    except ValueError as exc:
        raise live.ReviewEvidenceError("Reconcile exchange positions and local reservations before renewal.") from exc
    cutoff = _cutoff()
    settings = access.kv(conn, "forven:settings")
    # Keep raw account data private. Recheck these terms even after writing
    # the proposed grants, when the normal order generation has itself changed.
    terms = identity(
        network, scope, equity, rows, reservations, positions, netted, cutoff.isoformat() if cutoff else None,
        {k: account.get(k) for k in ("source", "books", "entry_wallets", "totalNtlPos", "totalMarginUsed")},
        position_caps.read_caps(conn), settings, shared_pool._read_settings(settings), access.kv(conn, access.POLICY),
    )
    return network, terms


def _overview(conn: sqlite3.Connection) -> dict[str, Any]:
    queue = access.kv(conn, queue_key())
    items = []
    for sid, source in candidates(conn).items():
        job = queue.get(sid, {})
        if job.get("source") != source["source"]:
            job = {}
        if job.get("status") == "running":
            job = {"status": "running"}
        if job.get("status") == "matched":
            # A report or approval can change after the worker finished. Do not
            # leave a stale match permanently blocking the rest of the group.
            try:
                evidence = compare(conn, sid, job["result_id"])
                if evidence["comparison"] != job["comparison"]:
                    raise live.StaleReviewError()
                job = {**job, **evidence}
            except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                job = {"status": "held", "attempt": job["attempt"], "result_id": job["result_id"],
                       "reason": str(exc) if isinstance(exc, live.ReviewEvidenceError)
                       else "Approval or evidence changed. Check the strategy and replay again."}
        items.append({**source, **job, "status": job.get("status", "queued")})
    out = {"engine_version": engine_provenance.BACKTEST_ENGINE_VERSION, "items": items,
           "review_id": None, "hold": None, "network": None}
    first = next((i for i in items if i["status"] == "matched"), None)
    if not first or any(i["status"] in ("running", "queued") for i in items):
        return out
    try:
        out["network"], out["terms"] = _account_check(conn)
        # The entry generation covers shared controls and outstanding orders.
        # Each matched member also carries its own strategy and admission digest.
        out["review_id"] = identity(queue_key(), items, out["terms"], generation(conn, first["strategy_id"]))
    except live.ReviewEvidenceError as exc:
        out["hold"] = str(exc)
    except (ValueError, TypeError, KeyError, ArithmeticError):
        out["hold"] = "Check the live account, risk limits, reconciliation and protective stops before approval."
    return out


def overview() -> dict[str, Any]:
    with db.get_db() as conn, db.kv_read_scope(connection=conn):
        conn.execute("BEGIN")
        result = _overview(conn)
    # Individual approval tokens and internal identities stay server-side.
    result.pop("terms", None)
    for item in result["items"]:
        for key in ("source", "review_id", "comparison"):
            item.pop(key, None)
    return result


def approve(review_id: str, confirm: str) -> int:
    """One operator decision. A stale member rolls back every baseline and grant."""
    if confirm != CONFIRM or not review_id:
        raise ValueError("Type RENEW LIVE to confirm the matched group.")
    with db.kv_write_scope() as conn:
        snapshot = _overview(conn)
        if snapshot["review_id"] != review_id:
            raise live.StaleReviewError()
        grants = access.kv(conn, access.APPROVALS)
        changed = {}
        reason = f"Operator approved identical engine v{snapshot['engine_version']} replays and retained pool grants."
        for item in snapshot["items"]:
            if item["status"] != "matched":
                continue
            sid = item["strategy_id"]
            accepted = live.accept_in_transaction(conn, sid, item["result_id"], actor="ui",
                                                   reason=reason, review_id=item["review_id"])
            event = conn.execute("SELECT MAX(id) FROM strategy_events WHERE strategy_id=?", (sid,)).fetchone()[0]
            previous = grants[sid]
            grants[sid] = {**previous, "baseline": event,
                           "contract": identity({**accepted["contract"], "result_id": accepted["result_id"]}),
                           "proof": identity("retained-engine-renewal-v1", sid, previous, item, accepted)}
            changed[sid] = {"previous": previous, "renewed": grants[sid], "evidence": item}
        if not changed:
            raise live.StaleReviewError()
        access.write(conn, access.APPROVALS, grants)
        for sid in changed:
            if access.permission(conn, sid) != (None, 1.0, None):
                raise live.StaleReviewError()
        if _account_check(conn) != (snapshot["network"], snapshot["terms"]):
            raise live.StaleReviewError()
        access.write(conn, access.APPROVALS + ":renewal:" + review_id, {
            "approved_at": db._now(), "actor": "operator", "engine_version": snapshot["engine_version"],
            "roster": identity(grants), "changes": changed, "reason": reason,
        })
    try:
        from forven.notifications import acknowledge_open_by_dedupe_key

        acknowledge_open_by_dedupe_key(keys=[queue_key()], event_type="live_engine_review")
    except Exception as exc:
        logging.getLogger(__name__).warning("Review saved but alert cleanup failed (%s)", type(exc).__name__)
    return len(changed)
