"""Best-effort execution outcomes correlated with scanner evaluations."""

import json
import importlib

# scanner_signal_results.block_reason values that record an evaluation, not a
# refusal: nothing was due, or the signal was only evaluated. This module has no
# static first-party imports, so the fleet and paper views can share the set
# without an import edge between them.
SAME_BAR_WAIT = "midbar_skipped_same_bar"
NOT_BLOCKS = ("", "evaluation_only", "no_actionable_position_or_order", "no_signal", SAME_BAR_WAIT)


def normalize_scan_diagnostic(diagnostic: dict) -> dict:
    """Read older, persisted same-candle skips as timing information."""
    if diagnostic.get("blocked_reason") != SAME_BAR_WAIT:
        return diagnostic
    if diagnostic.get("execution_decision") not in ("skipped", None):
        return diagnostic
    return {**diagnostic, "blocked_reason": None, "skip_reason": SAME_BAR_WAIT}


def _blocks_only_opens(reason: str | None, strategy: dict) -> bool:
    """A source-identity fault or a refused open stops new entries only; held
    positions keep exiting. Recording it against an exit signal would report the
    exit as refused when nothing was held to close."""
    if not reason:
        return False
    identity_error = strategy.get("execution_identity_error")
    return reason == identity_error or (reason.startswith("BLOCKED ") and " open" in reason)


def trade_snapshot(strategy_id: str) -> dict[str, dict] | None:
    try:
        with importlib.import_module("forven.db").get_db_best_effort() as conn:
            # Use the effective ID index, or both ID indexes on older schemas.
            # Keep the original untyped comparison on matches
            # (TEXT affinity would otherwise turn numeric 7 into "7") and
            # restore the old scan order when merging canonical and legacy rows.
            return {row["id"]: dict(row) for row in conn.execute(
                "SELECT id, status, fill_entry_price, fill_exit_price FROM trades "
                "WHERE (strategy_id = :sid OR (strategy_id IS NULL AND strategy = :sid)) "
                "AND COALESCE(strategy_id, strategy) = :sid ORDER BY rowid", {"sid": strategy_id},
            )}
    except Exception:
        return None


def scanner_provenance(item: dict) -> dict:
    """Preserve the origin of a scanner print even when no trade follows."""
    from forven.sim.clock import is_sim_active

    strategy = item.get("strategy") or {}
    signal = item.get("signal") or {}
    source = str(signal.get("price_source") or "unknown")
    close, reported = item.get("source_close"), signal.get("price")
    provenance = {}
    if source in ("candle_close", "candle_close_fallback"):
        if not close:
            source = "unverified"
        elif close != reported:
            # Built-ins report four decimals. Keep the strategy's price for
            # diagnostics and the original frame value for paper measurements.
            if round(close, 4) == reported and reported > 0:
                provenance["candle_close"] = close
            else:
                source = "unverified"
    return {
        **provenance,
        "environment": str(strategy.get("stage") or "unknown"),
        "simulation": bool(is_sim_active() or item.get("simulated_scan")
                           or strategy.get("simulation") or signal.get("simulation")),
        "paper_test_simulation": bool(strategy.get("paper_test_simulation") or signal.get("paper_test_simulation")),
        "forced_test_signal": bool(signal.get("forced_test_signal") or strategy.get("forced_test_signal")),
        "price_source": source,
        "bar_time": str(item.get("source_bar_open") or ""),
        "timeframe": str(item.get("source_timeframe") or strategy.get("timeframe") or ""),
    }


def _btc_evidence(
    item: dict, before: dict, after: dict, diagnostic: dict, summary: dict, reason: str | None, failed: bool,
) -> dict:
    """Only the ordinary paper kernel can complete a preliminary BTC scan."""
    scan = item.get("_btc_paper_scan")
    if not scan:
        return {}
    if (reason or failed or diagnostic.get("execution_decision") != "kernel_managed"
            or diagnostic.get("expired_paper_entries") or diagnostic.get("skip_reason")):
        return {**scan, "btc_scan_incomplete": True}
    if summary["outcome"] != "no_action":
        return scan
    held = [key for key, row in after.items() if row.get("status") == "OPEN" and row.get("fill_entry_price")]
    if len(held) == 1 and before.get(held[0]) == after[held[0]]:
        return {**scan, "btc_held_trade_id": held[0]}
    return {**scan, "btc_scan_close": diagnostic.get("paper_evaluated_close_ts")}


def _finish_btc_evaluation(item: dict, evidence: dict, summary: dict, fallback_id: int | None) -> None:
    """A lost update leaves a pending print. Do not rewrite the original signal."""
    origin = scanner_provenance(item)
    flags = {k: True for k in ("paper_test_simulation", "forced_test_signal", "simulation") if origin[k]}
    metrics = {**summary, **evidence, **flags, "btc_fallback_id": fallback_id}
    with importlib.import_module("forven.db").get_db_best_effort() as conn:
        conn.execute("""
            UPDATE scanner_signal_results SET metrics_json=json_patch(metrics_json, ?)
            WHERE id=? AND strategy_id=? AND symbol='BTC' AND signal_type='evaluate'
              AND json_extract(metrics_json,'$.outcome')='pending'
              AND json_extract(metrics_json,'$.bar_time')=?
        """, (json.dumps(metrics), item["evaluation_result_id"], item["strategy_id"], origin["bar_time"]))


def record_execution_outcome(item: dict, before: dict | None, after: dict | None, diagnostic: dict, actions: list[str]) -> dict:
    """Use persisted fills/status transitions, never an action message as proof."""
    if before is None or after is None:
        return {"outcome": "unknown", "reason": "Execution ledger read unavailable"}
    entries = [key for key, row in after.items() if row.get("fill_entry_price")
               and row.get("status") != "FAILED" and not before.get(key, {}).get("fill_entry_price")]
    exits = [key for key, row in after.items() if row.get("status") == "CLOSED"
             and row.get("fill_exit_price") and before.get(key, {}).get("status") != "CLOSED"]
    failed = [key for key, row in after.items() if row.get("status") == "FAILED"
              and before.get(key, {}).get("status") != "FAILED"]
    reason = diagnostic.get("blocked_reason") or diagnostic.get("reason")
    if not reason:
        reason = next((s for s in actions if any(word in s for word in ("BLOCKED", "FAILED", "SKIPPED", "HELD"))), None)
    has_failure = bool(failed or diagnostic.get("execution_decision") == "failed" or any("FAILED" in s for s in actions))
    outcome = "executed" if entries or exits else "failed" if has_failure else "blocked" if reason else "no_action"
    summary = {"outcome": outcome, "entry_trade_ids": entries, "exit_trade_ids": exits, "failed_trade_ids": failed}
    ids = item.get("signal_result_ids") or {}
    evidence = _btc_evidence(item, before, after, diagnostic, summary, reason, has_failure)
    fallback_id = None
    for kind, trades in (("entry", entries), ("exit", exits)):
        row_id = ids.get(kind)
        if not row_id and not trades and not (failed and kind == "entry"):
            continue
        kind_reason = reason
        if kind == "exit" and _blocks_only_opens(reason, item.get("strategy") or {}):
            kind_reason = None  # an exit while flat has nothing to close; it was not refused
        block_reason = None if trades else str(kind_reason or ("execution_failed" if failed else "no_actionable_position_or_order"))
        try:
            origin = scanner_provenance(item)
            if row_id:
                # Patch an evaluation without erasing its recorded bar or downgrading a test flag.
                origin = {k: origin[k] for k in ("paper_test_simulation", "forced_test_signal", "simulation") if origin[k]}
            metrics = {**origin, **summary, **evidence, "trade_ids": trades}
            if row_id:
                with importlib.import_module("forven.db").get_db_best_effort() as conn:
                    conn.execute(
                        "UPDATE scanner_signal_results SET executed=?, block_reason=?, "
                        "metrics_json=json_patch(COALESCE(metrics_json,'{}'),?) WHERE id=?",
                        (int(bool(trades)), block_reason, json.dumps(metrics), row_id),
                    )
            else:
                candle = origin["price_source"] in ("candle_close", "candle_close_fallback")
                fallback_id = importlib.import_module("forven.db").record_signal_result(
                    item["strategy_id"], item["strategy"]["asset"], kind,
                    matched=True, executed=bool(trades), block_reason=block_reason, metrics=metrics,
                    price=item.get("source_close") if candle else None,
                )
        except Exception:
            pass
    if evidence and not ids and item.get("evaluation_result_id"):
        try:
            _finish_btc_evaluation(item, evidence, summary, fallback_id)
        except Exception:
            pass  # Observation writes are best effort, including lock contention.
    return summary
