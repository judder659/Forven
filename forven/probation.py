"""Live probation: the database side (2026-10 probation plan).

The rules are in ``forven.probation_rules``; this module reads and writes the
record beside a strategy (table ``strategy_probation``), runs the hourly
watchdog, and gives every automatic move a manual twin:

* **Start probation** (paper -> live_graduated at probation size). Automatic
  only when the operator turned automatic probation on (typed confirmation);
  otherwise eligible strategies are listed as ready. A manual start requires
  all checks to pass and the typed ``PROBATION`` confirmation.
* **Size steps** up the ladder as live trades close (automatic with automatic
  probation, or by hand with Change size; a hand-set size holds until changed).
* **Graduate to full live** once the live record supports it (automatic only
  when the operator turned it on; by hand with the typed ``GO LIVE``).
* **Demote to paper** when live results leave the backtest's range
  (automatic unless switched off, or by hand). An open live position keeps its
  exchange stop and runs to its own exit first: only live strategies manage
  live positions, so the stage change waits for it while no new entries are taken.
* **Pause entries**: stays in probation, takes no new trades.

The scanner reads entry_permission once per new live order. Missing or
inconsistent authorization blocks new exposure without interrupting exits.

First-party modules are imported by name (importlib) so the scanner can import
this module without pulling it into the import cycle
(tests/test_finish_db_layering.py).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import math
import sqlite3
import time
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Literal

from forven import probation_rules as rules

log = logging.getLogger("forven.probation")

AUTOMATION_KV_KEY = "forven:probation:automation"
READY_KV_KEY = "forven:probation:ready"
# Bump when entry_check's checks or their sizing change, so a ready list written
# by older code is recomputed instead of shown (after #246 a pre-restart list
# still sized every strategy at full size and read "no room live").
READY_FORMAT = 16
# A list older than this is recomputed on read (the watchdog writes it hourly).
READY_MAX_AGE_SECONDS = 2 * 3600
# Held-back tests the hourly watchdog may start per run for strategies that pass
# every other probation check. Each is a walk-forward on the robustness queue,
# so a large backlog is worked through over a few hours instead of all at once.
HOLDOUT_SUBMITS_PER_TICK = 6
# A paper strategy whose backtest trades file is gone (the 2026-11-17 wipe, a
# cleared data folder) can't have its probation limits measured. The hourly
# watchdog re-runs its backtest by itself, a few per run so research keeps the
# workers, and gives up after a couple of tries: then it shows as Blocked with
# the manual re-run button, instead of asking the operator about every one.
BACKTEST_REBUILDS_PER_TICK = 6
BACKTEST_REBUILD_MAX_ATTEMPTS = 2
BACKTEST_REBUILD_RETRY_HOURS = 6
BACKTEST_REBUILD_KV_KEY = "forven:probation:backtest_rebuilds"
SKIPS_KV_PREFIX = "forven:probation:skips:"
ACTOR = "probation"
_MAX_SKIPS_KEPT = 20


def _mod(name: str):
    return importlib.import_module(name)


def _db():
    return _mod("forven.db")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _json(value: object, default):
    if isinstance(value, (dict, list)):
        return value if isinstance(value, type(default)) else default
    try:
        parsed = json.loads(value) if value else default
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


class ProbationError(ValueError):
    """A probation action the caller asked for that cannot happen; ``checks`` says why."""

    def __init__(self, message: str, *, checks: list[dict] | None = None, needs_confirm: str | None = None):
        super().__init__(message)
        self.checks = checks or []
        self.needs_confirm = needs_confirm


# --- settings ------------------------------------------------------------------


def config() -> dict:
    return _mod("forven.policy").load_pipeline_config()


def knobs(cfg: dict | None = None) -> dict[str, Any]:
    return rules.settings(cfg if cfg is not None else config())


def get_automation() -> dict[str, Any]:
    raw = _db().kv_get(AUTOMATION_KV_KEY, None)
    out: dict[str, Any] = dict(rules.automation(raw))
    if isinstance(raw, dict):
        out["changed_by"] = raw.get("changed_by")
        out["changed_at"] = raw.get("changed_at")
    return out


def automation_enabled(
    switch: Literal["auto_entry", "auto_graduate"], *, conn: sqlite3.Connection | None = None,
) -> bool:
    """Require current operator consent for an automatic increase in exposure."""
    try:
        # A caller may still hold the read snapshot from a long fleet scan.
        # Take a fresh read for preflight and the exact writer for commit.
        with (nullcontext(conn) if conn is not None else _db().get_db()) as read_conn:
            with _db().kv_read_scope(connection=read_conn):
                return get_automation().get(switch) is True
    except Exception as exc:  # noqa: BLE001 — unreadable consent cannot authorize a new risk.
        log.warning("Cannot verify probation automation %s: %s", switch, exc)
        return False


def set_automation(changes: dict, *, actor: str, confirm: str | None = None) -> dict[str, Any]:
    """Change what Forven does on its own.

    Turning automatic entry or graduation ON puts real money to work without a
    per-strategy click, and turning automatic demotion OFF removes a safety net:
    each needs the typed ``PROBATION`` confirmation.
    """
    # Serialize the read and patch. A simultaneous edit of a different switch
    # must not restore permission the operator has just withdrawn.
    with _db().kv_write_scope():
        current = rules.automation(_db().kv_get(AUTOMATION_KV_KEY, None))
        wanted = dict(current)
        for key in rules.AUTOMATION_DEFAULTS:
            if key in changes and changes[key] is not None:
                wanted[key] = bool(changes[key])
        riskier = (
            (wanted["auto_entry"] and not current["auto_entry"])
            or (wanted["auto_graduate"] and not current["auto_graduate"])
            or (not wanted["auto_demote"] and current["auto_demote"])
        )
        if riskier and str(confirm or "").strip().upper() != rules.CONFIRM_PHRASE:
            raise ProbationError(
                f'Type {rules.CONFIRM_PHRASE} to confirm: this lets Forven move real money without asking each time',
                needs_confirm=rules.CONFIRM_PHRASE,
            )
        stored = {**wanted, "changed_by": actor, "changed_at": _iso()}
        _db().kv_set(AUTOMATION_KV_KEY, stored)
    _db().log_activity(
        "warning" if riskier else "info",
        "probation",
        f"Probation automation changed by {actor}: "
        + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in wanted.items()),
        {"automation": wanted, "actor": actor},
    )
    return stored


# --- the record ----------------------------------------------------------------


def _row_to_record(row) -> dict[str, Any] | None:
    if row is None:
        return None
    rec = dict(row)
    rec["size_locked"] = bool(rec.get("size_locked"))
    rec["bypassed"] = _json(rec.pop("bypassed_json", None), [])
    rec["history"] = _json(rec.pop("history_json", None), [])
    rec["last_check"] = _json(rec.pop("last_check_json", None), {})
    rec["in_probation"] = rec.get("state") in rules.IN_PROBATION
    return rec


def get_record(strategy_id: str) -> dict[str, Any] | None:
    with _db().get_db() as conn:
        row = conn.execute("SELECT * FROM strategy_probation WHERE strategy_id = ?", (strategy_id,)).fetchone()
    return _row_to_record(row)


def list_records(states: frozenset[str] | set[str] | None = None) -> list[dict[str, Any]]:
    with _db().get_db() as conn:
        rows = conn.execute("SELECT * FROM strategy_probation ORDER BY entered_at").fetchall()
    out = [_row_to_record(r) for r in rows]
    return [r for r in out if r and (states is None or r["state"] in states)]


def _probation_count(conn: Any) -> int:
    """Count paused and exiting strategies too. Demotions never need a free slot."""
    marks = ",".join("?" for _ in rules.IN_PROBATION)
    return int(conn.execute(
        f"SELECT COUNT(*) FROM strategy_probation WHERE state IN ({marks})", tuple(rules.IN_PROBATION)
    ).fetchone()[0])


def _home_hold(strategy_id: str, *, conn: Any = None) -> str | None:
    try:
        with _db().kv_read_scope(connection=conn) as reader:
            return _mod("forven.paper_integrity").increase_hold(reader, strategy_id)
    except Exception:
        log.warning("Cannot review home evidence for %s", strategy_id, exc_info=True)
        return "Unable to verify prior home-market evidence before increasing size."


def _allocation_block(strategy_id: str, size: float, *, conn: Any = None) -> str | None:
    """Use the same wallet and conflict guard at entry and each proposed size."""
    try:
        with _db().kv_read_scope(connection=conn) as read_conn:
            return _mod("forven.exchange.risk").go_live_refusal(
                read_conn, strategy_id, candidate_weight=size / 100.0
            )
    except Exception as exc:  # noqa: BLE001
        return f"live admission check unavailable: {exc}"


def _save(
    strategy_id: str, *, conn: Any = None, expected: dict | None = None,
    evidence_version: str | None = None, automatic: bool = False, **fields: Any,
) -> str:
    """Check the decision under the writer lock, append its event and return the new revision."""
    event = fields.pop("history_event", None)
    with (nullcontext(conn) if conn is not None else _db().get_db()) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM strategy_probation WHERE strategy_id = ?", (strategy_id,)).fetchone()
        current = _row_to_record(row) or {
            "state": rules.STATE_ACTIVE, "size_pct": 100.0, "size_locked": False, "entered_at": None,
            "entered_by": None, "bypassed": [], "history": [], "demotion_count": 0, "last_demoted_at": None,
            "status_reason": None, "last_check": {},
        }
        if expected is not None:
            # updated_at also catches a pause followed by a resume during the check.
            if not row or any(current[key] != expected[key] for key in (
                "updated_at", "entered_at", "state", "size_pct", "size_locked",
            )):
                raise ProbationError("Probation changed during the check. Refresh and try again.")
            if fields.get("size_pct", current["size_pct"]) > current["size_pct"]:
                if hold := _home_hold(strategy_id, conn=conn):
                    raise ProbationError(hold)
                if automatic:
                    switch = "auto_graduate" if fields["size_pct"] == 100 else "auto_entry"
                    if current["size_locked"] or not automation_enabled(switch, conn=conn):
                        raise ProbationError("An automatic size increase is no longer authorized.")
                blocked, _, _ = entry_permission(strategy_id, conn=conn)
                if blocked or current["state"] != rules.STATE_ACTIVE:
                    raise ProbationError(blocked or "Probation is no longer active")
                if not evidence_version or _live_inputs(strategy_id, current["entered_at"], conn=conn)[-1] != evidence_version:
                    raise ProbationError("Live evidence changed. Recheck eligibility before increasing size.")
                if refusal := _allocation_block(strategy_id, fields["size_pct"], conn=conn):
                    raise ProbationError(f"Live admission: {refusal}")
        updated_at = _iso()
        current.update(fields)
        history = list(current.get("history") or [])
        if event:
            history.append({"at": _iso(), **event})
            history = history[-100:]
        conn.execute(
            "INSERT INTO strategy_probation (strategy_id, state, size_pct, size_locked, entered_at, entered_by, "
            "bypassed_json, history_json, demotion_count, last_demoted_at, status_reason, last_check_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(strategy_id) DO UPDATE SET state=excluded.state, size_pct=excluded.size_pct, "
            "size_locked=excluded.size_locked, entered_at=excluded.entered_at, entered_by=excluded.entered_by, "
            "bypassed_json=excluded.bypassed_json, history_json=excluded.history_json, "
            "demotion_count=excluded.demotion_count, last_demoted_at=excluded.last_demoted_at, "
            "status_reason=excluded.status_reason, last_check_json=excluded.last_check_json, "
            "updated_at=excluded.updated_at",
            (
                strategy_id,
                current["state"],
                float(current["size_pct"]),
                1 if current.get("size_locked") else 0,
                current.get("entered_at"),
                current.get("entered_by"),
                json.dumps(current.get("bypassed") or []),
                json.dumps(history),
                int(current.get("demotion_count") or 0),
                current.get("last_demoted_at"),
                current.get("status_reason"),
                json.dumps(current.get("last_check") or {}, default=str),
                updated_at,
            ),
        )
        return updated_at


# --- what the scanner asks ------------------------------------------------------


def record_admission(conn: Any, strategy_id: str, *, actor: str, entered_at: str,
                     size: float, bypassed: list[str], probation: bool) -> None:
    """Use the lifecycle writer so the stage and sizing authorization commit together."""
    if not conn.in_transaction or not math.isfinite(size) or not 0 < size <= 100:
        raise ProbationError("Invalid admission transaction or size")
    _save(
        strategy_id, conn=conn, state=rules.STATE_ACTIVE if probation else rules.STATE_GRADUATED,
        size_pct=size, size_locked=False, entered_at=entered_at, entered_by=actor,
        bypassed=bypassed, status_reason=None, last_check={},
        history_event={"event": "started" if probation else "full_size_authorized",
                       "actor": actor, "size_pct": size, "bypassed": bypassed},
    )


def entry_permission(
    strategy_id: str, *, conn: sqlite3.Connection | None = None,
) -> tuple[str | None, float, dict[str, Any] | None]:
    """One snapshot for new orders only. Never infer authorization from an absent row."""
    try:
        with (nullcontext(conn) if conn is not None else _db().get_db()) as db_conn:
            if conn is None:
                db_conn.execute("BEGIN")
            with _db().kv_read_scope(connection=db_conn):
                return _entry_permission(strategy_id, db_conn)
    except Exception as exc:  # noqa: BLE001
        log.warning("Cannot verify entry permission for %s: %s", strategy_id, exc)
        return "Cannot verify live authorization", 0.0, None


def _entry_permission(strategy_id: str, conn: sqlite3.Connection) -> tuple[str | None, float, dict | None]:
    if hold := _mod("forven.portfolio.ownership").incumbent_hold():
        return hold, 0.0, None
    row = conn.execute(
        "SELECT s.stage, s.stage_changed_at, p.* FROM strategies s "
        "LEFT JOIN strategy_probation p ON p.strategy_id=s.id WHERE s.id=?", (strategy_id,),
    ).fetchone()
    if not row or row["stage"] not in {"live_graduated", "deployed", "live"}:
        return "Strategy is no longer live", 0.0, None
    rec = _row_to_record(row)
    if rec and rec["state"] in rules.NO_NEW_ENTRIES:
        why = "probation entries paused" if rec["state"] == rules.STATE_PAUSED else "probation demotion pending (no new entries)"
        return why, 0.0, None
    from forven import paper_policy, shared_pool

    if shared_pool.pool_active():
        # Shared-capital pool retires the old 10-trade 25/50/100 ladder:
        # existing grandfathered live strategies trade at 100% normal size;
        # newly promoted strategies run a single-trade (configurable 1-5)
        # first-live execution check, plus optional R-multiple loss holds.
        t_block, t_scale, t_meta = paper_policy.trial_entry_permission(strategy_id, conn=conn)
        if t_block:
            return t_block, 0.0, t_meta
        pol = paper_policy.get_paper_policy()
        if pol.get("r_loss_holds_enabled"):
            live_closed = _mod("forven.portfolio.pool_access").cycles(conn, strategy_id)
            r_eval = paper_policy.evaluate_r_cycle_metrics(live_closed, policy=pol)
            if r_eval["holds"]:
                return "R-multiple loss hold: " + "; ".join(r_eval["holds"]), 0.0, None
        return None, t_scale, t_meta
    started = _parse_ts(row["entered_at"])
    changed = _parse_ts(row["stage_changed_at"])
    if not started or not changed or started < changed or started > _now():
        return "Missing or stale live authorization. Review the lifecycle history.", 0.0, None
    size = float(row["size_pct"])
    if rec and rec["state"] == rules.STATE_ACTIVE and 0 < size < 100:
        return None, size / 100.0, {"size_pct": size, "state": rec["state"]}
    if rec and rec["state"] == rules.STATE_GRADUATED and size == 100:
        for event in reversed(rec["history"]):
            at = _parse_ts(event.get("at"))
            if at and at >= started and event.get("event") in {"graduated", "full_size_authorized"}:
                return None, 1.0, None
    return "Unverified live authorization. Review the lifecycle history.", 0.0, None


def order_scale(strategy_id: str) -> tuple[float, dict[str, Any] | None]:
    _, scale, meta = entry_permission(strategy_id)
    return scale, meta


def blocks_new_entries(strategy_id: str) -> str | None:
    return entry_permission(strategy_id)[0]


def record_skip(strategy_id: str, asset: str, reason: str) -> None:
    """Remember an entry the probation size could not place (shown on the strategy)."""
    try:
        key = f"{SKIPS_KV_PREFIX}{strategy_id}"
        skips = _db().kv_get(key, []) or []
        skips = (skips if isinstance(skips, list) else []) + [{"at": _iso(), "asset": asset, "reason": reason}]
        _db().kv_set(key, skips[-_MAX_SKIPS_KEPT:])
    except Exception as exc:  # noqa: BLE001 — a lost note never blocks trading
        log.debug("Could not record probation skip for %s: %s", strategy_id, exc)


# --- evidence -------------------------------------------------------------------


def _strategy_row(strategy_id: str):
    with _db().kv_read_scope() as conn:
        return conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()


def _stage(row) -> str:
    stage = str((row["stage"] if row else None) or (row["status"] if row else "") or "").strip().lower()
    return "live_graduated" if stage in {"deployed", "live"} else stage


def _finite(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _unique_trade(row: dict, sd: dict, seen: set) -> bool:
    # A retried kernel entry may have a different local trade ID.
    identity = sd.get("kernel_entry_time") or row.get("id")
    key = (row.get("asset"), row.get("direction"), str(identity))
    if not identity or key in seen:
        return False
    seen.add(key)
    return True


def _evidence_version(row, contract, coin, trades, settings=None):
    """Hash the actual rows used for the decision, including in-place corrections."""
    keys = ("id", "stage", "stage_changed_at", "symbol", "timeframe", "type", "runtime_type", "params", "metrics")
    identity = ([row[k] for k in keys], contract, coin, settings)
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode())
    for trade in trades:
        digest.update(json.dumps(dict(trade), sort_keys=True, default=str).encode())
    return digest.hexdigest()


def _binding(row: Any) -> tuple[dict, str | None]:
    try:
        with _db().kv_read_scope() as conn:
            contract, error = _mod("forven.strategies.execution_contract").execution_binding(dict(row), read_conn=conn)
        if contract.get("paper_only"):
            return {}, _mod("forven.portfolio.evidence").PaperOnly("The engine recheck applies to paper only. Revalidate through Gauntlet before probation.")
        return contract, error
    except Exception as exc:  # noqa: BLE001 — unreadable evidence cannot authorize a promotion
        return {}, str(exc)


def _paper_rows(conn: Any, strategy_id: str, coin: str | None) -> list[Any]:
    # Seek both ID indexes before applying the legacy empty-ID fallback.
    # Unary + keeps SQLite from scanning every closed trade on each check.
    return conn.execute(
        "SELECT * FROM trades WHERE (strategy_id = :sid OR strategy = :sid) "
        "AND COALESCE(NULLIF(strategy_id, ''), strategy) = :sid "
        "AND +status = 'CLOSED' AND LOWER(execution_type) IN ('paper', 'paper_challenger') "
        "AND (:coin IS NULL OR UPPER(asset) = :coin) "
        "ORDER BY closed_at, id", {"sid": strategy_id, "coin": coin},
    ).fetchall()


def _allowed_sides(contract):
    return {"long_only": {"long"}, "short_only": {"short"}, "both": {"long", "short"}}.get(
        contract.get("trade_mode"), set()
    )


def _paper_candidate(row: dict, sd: dict) -> bool:
    return not (sd.get("paper_test_simulation") or sd.get("forced_test_signal")
                or str(row.get("source") or "").strip().lower().startswith("bot:"))


def _paper_sample(rows: list[Any], since: str | None, contract: dict, *, admission: bool = False) -> dict:
    """One matched replay sample for confirmation, cost coverage and net return."""
    execution = _mod("forven.execution_results")
    recorded_weight = _mod("forven.multi_coin").recorded_weight
    sides = _allowed_sides(contract)
    result_id = contract.get("result_id")
    # Engine 14 records both fields on each kernel close. Historical
    # comparisons retain the old format, but a new approval needs both.
    require_net = type(contract.get("engine_version")) is int and contract["engine_version"] >= 14
    started = _parse_ts(since)
    now = _now()
    stop_issue = _mod("forven.evidence_quality").stop_issue

    matched, rejected, unresolved = [], 0, 0
    last_matched = None
    seen = set()
    for raw in rows:
        row = dict(raw)
        sd = _json(row["signal_data"], {})
        if not _paper_candidate(row, sd):
            continue
        opened = _parse_ts(row["opened_at"])
        closed = _parse_ts(row["closed_at"])
        if not started or (opened and opened < started) or (not opened and closed and closed < started):
            continue
        if (sd.get("kernel_managed") != 1 or sd.get("pnl_is_equity_fraction") != 1
                or str(row["direction"]).lower() not in sides
                or (row["timeframe"] and row["timeframe"] != contract.get("timeframe"))
                or not result_id or sd.get("validation_result_id") != result_id):
            rejected += 1
            continue
        value = _finite(row["net_pnl_pct"] if row["net_pnl_pct"] is not None else row["pnl_pct"])
        if (not opened or not closed or closed < opened or closed > now or not row["timeframe"]
                or (sd.get("validation_timeframe") and sd["validation_timeframe"] != row["timeframe"])
                or (require_net and (row["net_pnl_pct"] is None or sd.get("funding_complete") is not True))
                or recorded_weight(sd, row.get("asset")) is None
                or stop_issue(row, sd) is not None
                or (admission and not execution.kernel_terms_match(row, sd, contract))
                or not execution.paper_costs_complete(sd, trade=row if admission else None) or value is None
                or not _unique_trade(row, sd, seen)):
            unresolved += 1
            continue
        row["net"] = value
        row["closed_at"] = closed.astimezone(timezone.utc).isoformat()
        row["entry"] = row["fill_entry_price"] if row["fill_entry_price"] is not None else row["entry_price"]
        row["exit"] = row["fill_exit_price"] if row["fill_exit_price"] is not None else row["exit_price"]
        matched.append(row)
        if last_matched is None or closed > last_matched:
            last_matched = closed
    matched.sort(key=lambda trade: trade["closed_at"])
    result = _finite((math.prod(max(0.0, 1.0 + r["net"]) for r in matched) - 1.0) * 100.0)
    return {"rows": matched, "return_pct": result if matched and not unresolved else None,
            "unresolved": unresolved, "last_matched_at": last_matched.isoformat() if last_matched else None,
            "confirmation": {"matched": len(matched), "mismatched": rejected + unresolved,
                             "closed": len(matched) + rejected + unresolved}}


def live_trades(strategy_id: str, since: str | None, *, conn=None) -> list[dict[str, Any]]:
    """Keep ambiguous opens for reconciliation. SQLite datetime() loses subsecond precision."""
    net_sql = _mod("forven.trade_accounting").net_pnl_sql()
    with (nullcontext(conn) if conn is not None else _db().get_db()) as conn:
        rows = conn.execute(
            f"SELECT *, ({net_sql}) AS measured_net FROM trades "
            "WHERE (strategy_id = :sid OR strategy = :sid) "
            "AND COALESCE(NULLIF(strategy_id, ''), strategy) = :sid AND +status = 'CLOSED' "
            "AND LOWER(COALESCE(execution_type, 'live')) LIKE 'live%'", {"sid": strategy_id},
        ).fetchall()
    start = _parse_ts(since)
    trades = []
    for row in rows:
        opened = _parse_ts(row["opened_at"])
        if start and opened and opened < start:
            continue
        trades.append(dict(row))
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    trades.sort(key=lambda t: (_parse_ts(t["closed_at"]) or earliest, t["id"]))
    return trades


def _reviewed_live_periods(
    conn: sqlite3.Connection, row: sqlite3.Row, current: dict,
) -> list[tuple[int, datetime, dict]] | None:
    """Which report authorized each entry? An unreadable timeline cannot earn an increase."""
    if not current.get("result_id"):
        return []
    reviews = _mod("forven.strategies.live_revalidation")
    admission = reviews._latest_live_admission(conn, row["id"])
    if not admission:
        return []
    events = conn.execute(
        """SELECT id, actor, reason, details_json, created_at FROM strategy_events
           WHERE strategy_id=? AND id>? AND from_state=to_state AND to_state IN ('live_graduated','deployed','live')
             AND CASE WHEN json_valid(details_json) THEN json_extract(details_json,'$.event') END='live_execution_baseline'
           ORDER BY id""", (row["id"], admission["id"]),
    ).fetchall()
    if not events:
        return []
    execution = _mod("forven.strategies.execution_contract")

    def historical_binding(proof: dict) -> dict:
        # Use the immutable approval, never a later report found by ID. A
        # legacy book may have no verified initial receipt. Such entries
        # must still be reconciled before an increase.
        contract = proof.get("contract")
        result = proof.get("result_id")
        if (proof.get("verified") is not True or proof.get("scope") not in (None, "existing_live_execution")
                or not isinstance(result, str) or not result.strip() or not isinstance(contract, dict)
                or contract.get("version") != execution.CONTRACT_VERSION
                or type(contract.get("engine_version")) is not int
                or type(current.get("engine_version")) is not int
                or not 0 < contract["engine_version"] <= current["engine_version"]
                or not isinstance(contract.get("params"), dict)):
            return {}
        try:
            if execution._settings_error({**dict(row), "params": contract["params"]}, contract):
                return {}
        except (TypeError, ValueError, KeyError, OverflowError):
            return {}  # A corrupt prior receipt must not disable the risk checks.
        return {**contract, "result_id": result}

    admitted = _parse_ts(admission["created_at"])
    if not admitted:
        return None
    original = historical_binding(execution.accepted_execution(conn, row["id"]))
    periods = [(admission["id"], admitted, original)]
    for event in events:
        details = _json(event["details_json"], {})
        proof = details.get("execution_validation")
        at = _parse_ts(event["created_at"])
        if (event["actor"] not in reviews._OPERATOR_ACTORS or not str(event["reason"] or "").strip()
                or type(details.get("live_admission_event_id")) is not int
                or details["live_admission_event_id"] != admission["id"]
                or details.get("research_gates_revalidated") is not False
                or not isinstance(proof, dict) or proof.get("scope") != "existing_live_execution"
                or not at or not periods[-1][1] <= at <= _now()):
            return None
        periods.append((event["id"], at, historical_binding(proof)))
    return periods if periods[-1][2] == current else None


def _entry_approval(
    trade: dict, opened: datetime, sd: dict, coin: str, contract: dict,
    periods: list[tuple[int, datetime, dict]],
) -> tuple[dict, bool]:
    """Match the accepted period at entry, including a switch away and back."""
    binding, previous = contract, False
    if periods:
        period = next((item for item in reversed(periods) if item[1] <= opened), None)
        if not period:
            return {}, False
        binding, previous = period[2], period[0] != periods[-1][0]
    result_id, timeframe = binding.get("result_id"), binding.get("timeframe")
    if (sd.get("kernel_managed") == 1 and result_id and sd.get("validation_result_id") == result_id
            and (not sd.get("validation_timeframe") or sd["validation_timeframe"] == timeframe)
            and coin and str(trade["asset"]).upper() == coin
            and str(trade["direction"]).lower() in _allowed_sides(binding)
            and timeframe and trade["timeframe"] == timeframe):
        return binding, previous
    return {}, False


def _live_inputs(
    strategy_id: str, since: str | None, *, conn: Any = None, cfg: dict | None = None,
) -> tuple[list[dict], str, dict, list[tuple[int, datetime, dict]] | None, str]:
    policy = _mod("forven.policy")
    with _db().kv_read_scope(connection=conn) as conn:
        row = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        if row is None:
            raise ProbationError("Strategy no longer exists")
        trades = live_trades(strategy_id, since, conn=conn)
        if trades:
            _mod("forven.probation_costs").attach(conn, strategy_id, trades)
        if cfg is None:
            # Under the writer lock compare the decision against the settings
            # currently in force. Do not persist normalization or start a job.
            stored = conn.execute("SELECT value FROM kv WHERE key='forven:pipeline_thresholds'").fetchone()
            cfg = policy._normalize_pipeline_config(json.loads(stored[0]) if stored else None)
        gate = _mod("forven.live_evidence").settings(cfg)
        breadth = None
        if gate["live_require_breadth"]:
            saved = conn.execute("SELECT value FROM kv WHERE key=?", (f"forven:breadth:{strategy_id}",)).fetchone()
            breadth = saved[0] if saved else None
        coin = _home_coin(policy, strategy_id, row["symbol"])
        contract, error = _binding(row)
        if error:
            contract = {}
        baseline = _confirmation_reference(strategy_id, contract) if contract.get("result_id") else None
        periods = _reviewed_live_periods(conn, row, contract)
    history = [(event, at.isoformat(), binding) for event, at, binding in periods] if periods is not None else None
    gates = (rules.settings(cfg), gate, breadth, tuple(baseline) if baseline else None, history)
    if periods:
        # Reaffirming the very same result changes the review evidence but
        # does not restart the earning period. A switch away and back does.
        periods = [period for i, period in enumerate(periods) if not i or period[2] != periods[i - 1][2]]
        # A pre-receipt approval can only contribute to historical monitoring.
        # Do not queue it for a modern receipt merely because it closed later.
        costs = _mod("forven.probation_costs")
        for trade in trades:
            opened = _parse_ts(trade.get("opened_at"))
            if not opened or not trade.get("cost_source") or "verified_costs" in trade:
                continue
            sd = _json(trade.get("signal_data"), {})
            binding, prior = _entry_approval(trade, opened, sd, coin, contract, periods)
            if prior and binding["engine_version"] < 14 and costs.costs_known(trade, sd, binding):
                trade["historical_cost_only"] = trade.pop("cost_source")
    return trades, coin, contract, periods, _evidence_version(row, contract, coin, trades, gates)


def open_live_positions(strategy_id: str) -> int:
    with _db().get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM trades WHERE COALESCE(NULLIF(strategy_id, ''), strategy) = ? "
            "AND status = 'OPEN' AND LOWER(COALESCE(execution_type, 'live')) NOT IN "
            "('paper', 'paper_challenger', 'simulation')",
            (strategy_id,),
        ).fetchone()
    return int(row["n"] or 0) if row else 0


# How many of a strategy's newest backtests are tried when the pinned one has no
# trades on disk, and how long a choice is reused (the live desk asks often).
REFERENCE_SCAN_LIMIT = 60
REFERENCE_CACHE_SECONDS = 3600.0
REFERENCE_MISS_CACHE_SECONDS = 15.0
_reference_cache: dict[str, tuple[float, list[float], dict]] = {}


_edge_cache: dict[str, tuple[float, str, list[float]]] = {}


def invalidate_reference_cache(strategy_id: str | None = None) -> None:
    """Drop cached backtest reference returns (all strategies when ``strategy_id`` is None)."""
    if strategy_id is None:
        _reference_cache.clear()
        _edge_cache.clear()
    else:
        _reference_cache.pop(strategy_id, None)
        _edge_cache.pop(strategy_id, None)


def _reference_candidates(strategy_id: str) -> list:
    """The backtests a probation can be measured against, best first.

    The pinned backtest (the run that put the strategy in paper and live) comes
    first. The rest are the newest full backtests, but only ones run with the
    strategy's current params, so a sweep or an old variant never sets its limits.
    """
    visible = _mod("forven.transition_evidence").VISIBLE_BASELINE_SQL
    with _db().kv_read_scope() as conn:
        strat = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        rows = conn.execute(
            f"""SELECT result_id, config_json, metrics_json, start_date, end_date, created_at FROM backtest_results br
                WHERE br.strategy_id = ? AND {visible}
                ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC LIMIT ?""",
            (strategy_id, REFERENCE_SCAN_LIMIT),
        ).fetchall()
        pinned_id = str(dict(strat).get("pinned_backtest_id") or "").strip() if strat else ""
        pinned = None
        if pinned_id:
            pinned = conn.execute(
                f"""SELECT result_id, config_json, metrics_json, start_date, end_date, created_at FROM backtest_results br
                    WHERE br.result_id = ? AND br.strategy_id = ? AND {visible}""",
                (pinned_id, strategy_id),
            ).fetchone()
    current = _json(strat["params"] if strat else None, {})

    def same_params(row) -> bool:
        params = _json(row["config_json"], {}).get("params") if row["config_json"] else None
        if not isinstance(params, dict) or not isinstance(current, dict) or not current:
            return True  # nothing recorded to compare: accept
        return all(params.get(key) == value for key, value in current.items() if key in params)

    out = [pinned] if pinned is not None else []
    out += [row for row in rows if row["result_id"] != pinned_id and same_params(row)]
    return out


def _trade_moves(trades: object) -> list[float]:
    """Measure signed price moves only when the full sample can be priced."""
    moves: list[float] = []
    for trade in trades if isinstance(trades, list) else []:
        if not isinstance(trade, dict):
            return []
        entry = _finite(trade.get("entry_price"))
        exit_price = _finite(trade.get("exit_price"))
        side = str(trade.get("direction") or "").lower()
        if not entry or not exit_price or entry <= 0 or exit_price <= 0 or side not in {"long", "short"}:
            return []
        move = (exit_price - entry) / entry
        if not math.isfinite(move):
            return []
        moves.append(-move if side == "short" else move)
    return moves


def _confirmation_reference(strategy_id: str, contract: dict) -> sqlite3.Row | None:
    """Only the visible, completed result attached to this execution contract."""
    evidence = _mod("forven.transition_evidence")
    with _db().kv_read_scope() as conn:
        row = conn.execute(
            f"""SELECT br.result_id, br.metrics_json, br.config_json, br.symbol, br.timeframe,
                       br.start_date, br.end_date, br.created_at,
                       (SELECT w.id FROM gauntlet_workflows w
                        JOIN gauntlet_steps s ON s.workflow_id=w.id
                        WHERE w.strategy_id=br.strategy_id AND s.step_key='confirmation_backtest'
                          AND s.status='passed' AND s.result_id=br.result_id
                          AND CASE WHEN json_valid(s.output_json)
                                   THEN COALESCE(NULLIF(json_extract(s.output_json,'$.result_id'),''), br.result_id)
                                   ELSE br.result_id END = br.result_id
                        ORDER BY w.definition_version DESC, w.created_at DESC LIMIT 1) AS workflow_id
                FROM backtest_results br
                WHERE br.strategy_id=? AND br.result_id=? AND {evidence.VISIBLE_BASELINE_SQL}""",
            (strategy_id, contract.get("result_id")),
        ).fetchone()
    if row is None or evidence.confirmation_metrics(row) is None:
        return None
    # The admission event freezes the execution settings. A corrected ledger
    # row must still describe that replay, even if its result ID was preserved.
    stored = _json(row["config_json"], {}).get("execution_contract")
    if stored is not None or contract.get("version") is not None:
        if stored != {k: v for k, v in contract.items() if k != "result_id"}:
            return None
    return row


def reference_edge(strategy_id: str, *, contract: dict | None = None) -> dict[str, Any]:
    """Measure pace and edge on the accepted replay, independent of dashboard pins.

    Only the price projection is cached. Check the ledger every time so a changed
    binding, trashed result or corrected metrics cannot reuse an earlier verdict.
    """
    out: dict[str, Any] = {"metrics": None, "result_id": None, "moves": []}
    if contract is None:
        strategy = _strategy_row(strategy_id)
        if strategy is None:
            return out
        contract, error = _binding(strategy)
        if error:
            return out
    confirmation_result_id = contract.get("result_id")
    if not confirmation_result_id:
        return out
    row = _confirmation_reference(strategy_id, contract)
    if row is None:
        return out
    out["metrics"], out["result_id"] = _json(row["metrics_json"], {}), confirmation_result_id
    version = hashlib.sha256(json.dumps((_db().FORVEN_DB, *row), default=str).encode()).hexdigest()
    now = time.time()
    hit = _edge_cache.get(strategy_id)
    if hit and hit[1] == version and now - hit[0] < REFERENCE_CACHE_SECONDS:
        out["moves"] = list(hit[2])
        return out
    try:
        detail = _mod("forven.api_core").get_backtest_result(
            confirmation_result_id, remote_skip=True, trades_only=True,
        )
        out["moves"] = _trade_moves(detail.get("trades") if isinstance(detail, dict) else None)
    except Exception as exc:  # noqa: BLE001 — the same confirmation's metrics can still be measured
        log.debug("Backtest trades unreadable for %s (%s): %s", strategy_id, confirmation_result_id, exc)
    if out["moves"]:
        _edge_cache[strategy_id] = (now, version, list(out["moves"]))
    return out


def _pinned_backtest_id(strategy_id: str) -> str:
    row = _strategy_row(strategy_id)
    return str(dict(row).get("pinned_backtest_id") or "").strip() if row is not None else ""


def backtest_returns(
    strategy_id: str, cfg: dict, *, confirmation: dict | None = None,
) -> tuple[list[float], dict]:
    """The backtest per-trade returns a probation is measured against.

    Admission requires the exact confirmation. Already-live protection can
    still use a pinned or full matching backtest when its usual file is lost.
    """
    loader = _mod("forven.gauntlet.deflated_sharpe")
    if confirmation is not None:
        row = _confirmation_reference(strategy_id, confirmation)
        if row is not None:
            try:
                values, info = loader.trade_returns_for_row(row, cfg)
                returns = rules.normalise_backtest_returns(values)
                if returns:
                    return returns, info
            except Exception as exc:  # noqa: BLE001 — an unrelated run cannot repair this contract
                log.debug("Confirmation trades unavailable for %s: %s", strategy_id, exc)
        return [], {"reason": "confirmation_unavailable", "result_id": confirmation.get("result_id"), "unmeasured": True}

    now = time.time()
    hit = _reference_cache.get(strategy_id)
    if hit:
        ttl = REFERENCE_CACHE_SECONDS if len(hit[1]) >= rules.MIN_BACKTEST_TRADES else REFERENCE_MISS_CACHE_SECONDS
        if now - hit[0] < ttl:
            return list(hit[1]), dict(hit[2])
    try:
        candidates = _reference_candidates(strategy_id)
    except Exception as exc:  # noqa: BLE001 — no backtest series means no backtest comparison
        log.warning("Backtest trade returns unavailable for %s: %s", strategy_id, exc)
        return [], {"reason": f"error: {exc}"}
    pinned_id = _pinned_backtest_id(strategy_id)
    best: tuple[list[float], dict] | None = None
    missing = 0
    for row in candidates:
        try:
            returns, info = loader.trade_returns_for_row(row, cfg)
        except Exception as exc:  # noqa: BLE001 — try the next backtest
            log.debug("probation: backtest %s unreadable for %s: %s", row["result_id"], strategy_id, exc)
            returns = []
        if not returns:
            missing += 1
            continue
        if pinned_id and str(row["result_id"]) == pinned_id:
            best = (returns, {**info, "pinned": True})
            break  # the pinned run is the reference whenever it is readable
        if best is None or len(returns) > len(best[0]):
            best = (returns, {**info, "pinned": False})
    if best is None:
        info = {
            "reason": "no_backtest_trades" if candidates else "no_backtest_result",
            "checked": len(candidates),
            "unmeasured": True,
        }
        _reference_cache[strategy_id] = (now, [], info)
        return [], info
    returns = rules.normalise_backtest_returns(best[0])
    info = {**best[1], "skipped_missing": missing}
    _reference_cache[strategy_id] = (now, returns, info)
    return list(returns), dict(info)


def _cost_stats(strategy_id: str, trades: list[dict]) -> dict[str, Any]:
    row = _strategy_row(strategy_id)
    params = _json(row["params"] if row else None, {})
    try:
        _, fee_bps, slip_bps = _mod("forven.scanner")._resolve_trade_assumptions(params)
    except Exception:  # noqa: BLE001 — the engine defaults
        fee_bps, slip_bps = 4.5, 2.0
    measured_skew = _mod("forven.trade_accounting").round_trip_bps
    skews = [value for t in trades if (value := measured_skew(t)) is not None]
    modeled = 2.0 * (float(fee_bps) + float(slip_bps))
    measured = (sum(skews) / len(skews) + 2.0 * float(fee_bps)) if skews else None
    return {"trades": len(skews), "measured_bps": measured, "modeled_bps": modeled}


def _mismatched_live(trades: list[dict]) -> int:
    return sum(1 for t in trades if not _json(t.get("signal_data"), {}).get("kernel_managed"))


def _sequential_state(live: list[float], backtest: list[float], k: dict, cfg: dict) -> str | None:
    live_evidence = _mod("forven.live_evidence")
    gate = live_evidence.settings(cfg)
    try:
        result = live_evidence.sequential_evidence(
            live,
            backtest,
            alpha=gate["live_sequential_alpha"],
            backtest_weight=gate["live_backtest_weight"],
            pool_size=1,
            min_trades=int(k["demote_sequential_min_trades"]),
            correction="none",
        )
    except Exception as exc:  # noqa: BLE001 — no test result is no trigger
        log.debug("Sequential test unavailable: %s", exc)
        return None
    return str(result.get("state") or "") or None


def live_record(strategy_id: str, rec: dict | None, cfg: dict | None = None) -> dict[str, Any]:
    """The live record since probation began and every demotion trigger it has hit."""
    cfg = cfg if cfg is not None else config()
    k = rules.settings(cfg)
    since = (rec or {}).get("entered_at")
    trades, coin, contract, periods, version = _live_inputs(strategy_id, since, cfg=cfg)
    # Keep measurable exposure in the loss controls even when an old or mismatched
    # execution cannot be used to earn additional size.
    live: list[float] = []
    all_dollars: list[float] = []
    current_returns: list[float] = []
    dollars: list[float] = []
    costs = _mod("forven.probation_costs")
    prior = 0
    seen = set()
    now = _now()
    for trade in trades:
        sd = _json(trade.get("signal_data"), {})
        opened, closed = _parse_ts(trade["opened_at"]), _parse_ts(trade["closed_at"])
        if (not opened or not closed or not opened <= closed <= now
                or str(trade["execution_type"]).lower() != "live"
                or sd.get("emergency_ledger_adjustment") or sd.get("paper_test_simulation") or sd.get("forced_test_signal")):
            continue
        # Price-only estimates cannot prove a reconciled return.
        cash = trade.get("pnl_usd") if trade.get("pnl_usd") is not None else trade.get("pnl")
        if (not _unique_trade(trade, sd, seen) or sd.get("close_incomplete")
                or _finite(cash) is None
                or any((_finite(trade.get(key)) or 0) <= 0 for key in ("entry_price", "size", "leverage"))):
            continue
        if trade.get("net_pnl_pct") is not None and _finite(trade["net_pnl_pct"]) is None:
            continue
        # Price and modeled fees remain useful for monitoring when a
        # shared fill lacks confirmed costs. They cannot earn a size step.
        receipt = trade.get("verified_costs")
        net = _finite(receipt["net_usd"] if receipt else trade.get("measured_net", cash))
        entry = _finite(trade.get("fill_entry_price") or trade.get("entry_price"))
        if net is None or not entry or entry <= 0:
            continue
        value = _finite(rules.margin_return({**trade, "entry_price": entry, "pnl_usd": net}))
        if value is None:
            continue
        live.append(value)
        all_dollars.append(net)
        if periods is None:
            continue
        binding, previous = _entry_approval(trade, opened, sd, coin, contract, periods)
        if binding and costs.costs_known(trade, sd, binding):
            if previous:
                prior += 1
            else:
                current_returns.append(value)
                dollars.append(net)
    qualified = len(current_returns)
    unresolved = len(trades) - qualified - prior
    total = _finite(math.fsum(current_returns) * 100.0) if qualified and not unresolved else None
    # A display pin or a longer later run must never change the benchmark
    # a strategy has to beat to earn more capital. Keep the fallback only
    # for defensive monitoring if the admitted file is unavailable.
    backtest, bt_info = backtest_returns(strategy_id, cfg, confirmation=contract)
    verified_limits = bool(contract.get("result_id")) and len(backtest) >= rules.MIN_BACKTEST_TRADES
    if not verified_limits:
        fallback, source = backtest_returns(strategy_id, cfg)
        if len(fallback) >= rules.MIN_BACKTEST_TRADES:
            backtest = fallback
            bt_info = {**bt_info, "protection_only": source}
    cost = _cost_stats(strategy_id, trades)
    mismatched = _mismatched_live(trades)
    sequential = _sequential_state(live, backtest, k, cfg) if live else None
    hits = rules.demotion_reasons(
        live, backtest, k, sequential_state=sequential, cost=cost, mismatched_trades=mismatched
    )
    bt_dd = rules.max_drawdown(backtest) if backtest else None
    return {
        "evidence_version": version,
        "live_trades": qualified,
        "prior_live_trades": prior,
        "cost_reviews_pending": sum(bool(t.get("cost_source")) and "verified_costs" not in t for t in trades),
        "cost_reviews_verified": sum("verified_costs" in t for t in trades),
        "probation_return_pct": _finite(math.fsum(live) * 100.0) if live and not unresolved else None,
        "probation_net_usd": _finite(math.fsum(all_dollars)) if all_dollars and not unresolved else None,
        "closed_trades": len(trades),
        "unresolved_trades": unresolved,
        "live_return_pct": total,
        "live_net_usd": _finite(math.fsum(dollars)) if dollars and not unresolved else None,
        "live_drawdown_pct": round(rules.max_drawdown(live) * 100.0, 3) if live else 0.0,
        "drawdown_limit_pct": (
            round(bt_dd * float(k["demote_drawdown_multiple"]) * 100.0, 3) if bt_dd else None
        ),
        "losing_streak": rules.longest_losing_streak(live),
        "losing_streak_limit": (rules.longest_losing_streak(backtest) + int(k["demote_streak_extra"])) if backtest else None,
        "backtest_trades": len(backtest),
        "backtest_source": bt_info,
        "limits_unmeasured": not verified_limits,
        "sequential_state": sequential,
        "cost": cost,
        "mismatched_trades": mismatched,
        "triggers": hits,
    }


# --- entry ----------------------------------------------------------------------


def _check(
    key: str, label: str, ok: bool | None, detail: str, **extra: Any
) -> dict[str, Any]:
    out = {"key": key, "label": label, "ok": ok, "detail": detail, "bypassable": False}
    # Structured facts the pipeline view reads instead of parsing ``detail``.
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def _rebuild_store() -> dict[str, dict[str, Any]]:
    try:
        raw = _db().kv_get(BACKTEST_REBUILD_KV_KEY, None)
    except Exception as exc:  # noqa: BLE001 — unreadable: treat as no rebuilds yet
        log.debug("Backtest rebuild record unavailable: %s", exc)
        return {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}


def backtest_rebuild_state(strategy_id: str, store: dict | None = None) -> dict[str, Any]:
    """Where the automatic backtest rebuild stands for one strategy.

    ``state`` is ``none`` (never tried), ``rebuilding`` (queued, running, or
    tries left) or ``failed`` (every try ran and the trades are still missing).
    """
    store = store if store is not None else _rebuild_store()
    rec = store.get(strategy_id)
    if not rec:
        return {"state": "none", "attempts": 0}
    attempts = int(rec.get("attempts") or 0)
    last = _parse_ts(rec.get("last_at"))
    recent = last is not None and (_now() - last).total_seconds() < BACKTEST_REBUILD_RETRY_HOURS * 3600
    if attempts >= BACKTEST_REBUILD_MAX_ATTEMPTS and not recent:
        return {"state": "failed", "attempts": attempts, "last_at": rec.get("last_at")}
    return {"state": "rebuilding", "attempts": attempts, "last_at": rec.get("last_at")}


def _rebuild_due(strategy_id: str, store: dict) -> bool:
    rec = store.get(strategy_id)
    if not rec:
        return True
    if int(rec.get("attempts") or 0) >= BACKTEST_REBUILD_MAX_ATTEMPTS:
        return False
    last = _parse_ts(rec.get("last_at"))
    return last is None or (_now() - last).total_seconds() >= BACKTEST_REBUILD_RETRY_HOURS * 3600


def _submit_backtest_rebuild(strategy_id: str) -> str | None:
    """Queue a background backtest on the strategy's own market and params; its result id, or None when full."""
    jobs = _mod("forven.api_domains.backtest_jobs")
    try:
        # preserve_result: a weak rerun must not be auto-trashed, or its trades
        # would be skipped and the rebuild would count as failed.
        job = jobs.submit_backtest_job(jobs.BacktestSubmitBody(strategy_id=strategy_id, preserve_result=True))
    except Exception as exc:  # noqa: BLE001 — a full queue (429) waits for the next run
        if getattr(exc, "status_code", None) == 429:
            return None
        raise
    return str(job.get("result_id") or "") or None


def rebuild_missing_backtests(
    reports: dict[str, dict[str, Any]], *, limit: int = BACKTEST_REBUILDS_PER_TICK,
    order: list[str] | None = None,
) -> list[str]:
    """Re-run the backtest of paper strategies whose trades file is missing.

    Only the missing-file case: a backtest that ran but made too few trades
    would make too few again. Strategies whose trades are back are dropped from
    the record, so a later loss starts with fresh tries.
    """
    store = _rebuild_store()
    changed = False
    for sid in list(store):
        report = reports.get(sid)
        if report is None or not any(c["key"] == "backtest_trades" for c in report.get("failing") or []):
            store.pop(sid, None)
            changed = True
    started: list[str] = []
    for sid in order or list(reports):
        if len(started) >= limit:
            break
        report = reports.get(sid)
        if report is None:
            continue
        check = next((c for c in report.get("failing") or [] if c["key"] == "backtest_trades"), None)
        if check is None or not check.get("trades_missing") or not _rebuild_due(sid, store):
            continue
        try:
            result_id = _submit_backtest_rebuild(sid)
        except Exception as exc:  # noqa: BLE001 — one bad strategy never stops the rest
            log.warning("Probation: backtest rebuild for %s could not start: %s", sid, exc)
            result_id = ""
        if result_id is None:
            break  # backtest queue is full: try again next run
        rec = store.get(sid) or {}
        store[sid] = {"attempts": int(rec.get("attempts") or 0) + 1, "last_at": _iso(), "result_id": result_id}
        changed = True
        if result_id:
            started.append(sid)
            log.info("Probation: re-running the backtest of %s (its trades file is missing)", sid)
    if changed:
        try:
            _db().kv_set(BACKTEST_REBUILD_KV_KEY, store)
        except Exception as exc:  # noqa: BLE001
            log.warning("Backtest rebuild record could not be saved: %s", exc)
    return started


def _admission_sources(conn: Any, strategy_id: str, contract: dict, *, pending_trial: bool = False) -> str:
    """Bind the reviewed confirmation, search count and one-shot decision to their ledger.

    Read only persisted inputs in the commit transaction. In particular, do
    not recompute a DSR, read trade files or submit a held-back test there.
    """
    digest = hashlib.sha256()
    if not pending_trial:
        # After admission the trial updates its own status and timestamps.
        demotion = conn.execute(
            "SELECT state, demotion_count, last_demoted_at, updated_at FROM strategy_probation WHERE strategy_id=?",
            (strategy_id,),
        ).fetchone()
        digest.update(repr(tuple(demotion) if demotion else None).encode())
    setting = conn.execute(
        "SELECT CASE WHEN json_valid(value) THEN json_extract(value, '$.research_settings.research_holdout', "
        "'$.live_min_daily_volume_usd', '$.live_liquidity_guard_enabled', '$.hyperliquid_testnet', "
        "'$.data_engine_settings.source_reconciliation') "
        "ELSE value END FROM kv WHERE key='forven:settings'"
    ).fetchone()
    digest.update(str(setting[0] if setting else None).encode())
    profiles = _mod("forven.transition_evidence").execution_profile_trials(
        conn, strategy_id, contract.get("result_id"),
    )
    digest.update(json.dumps(profiles).encode())
    for record in conn.execute(
        """SELECT b.result_id, b.result_type, b.symbol, b.timeframe, b.created_at, b.deleted_at,
                  EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=b.result_id),
                  CASE WHEN b.result_type='optimization' AND json_valid(b.metrics_json)
                       THEN json_extract(b.metrics_json, '$.n_trials') ELSE b.metrics_json END,
                  CASE WHEN b.result_type='optimization' AND json_valid(b.config_json)
                       THEN json_extract(b.config_json, '$.n_trials', '$.discovery.trials',
                                         '$.discovery.preview_trials') ELSE b.config_json END
           FROM backtest_results b WHERE b.strategy_id=?
             AND (b.result_id=? OR LOWER(TRIM(b.result_type)) IN ('optimization','holdout'))
           ORDER BY b.rowid""", (strategy_id, contract.get("result_id")),
    ):
        digest.update(json.dumps(tuple(record), default=str, separators=(",", ":")).encode())
    return digest.hexdigest()


def _capital_data_checks(strategy_id: str, contract: dict) -> list[dict[str, Any]]:
    """Check the admitted protection, costs and venue evidence without fetching anything."""
    checks: list[dict[str, Any]] = []
    sizing = _mod("forven.strategies.sizing")
    if contract and not sizing.has_live_protective_stop(contract):
        checks.append(_check(
            "protective_stop", "Live protective stop", None, sizing.LIVE_PROTECTIVE_STOP_HOLD,
            code="protective_stop_missing",
        ))
    if contract.get("include_funding") is True:
        baseline = _confirmation_reference(strategy_id, contract)
        metrics = _json(baseline["metrics_json"], {}) if baseline is not None else {}
        complete = _mod("forven.strategies.execution_costs").confirmation_funding_complete(metrics)
        checks.append(_check(
            "funding", "Confirmation funding costs", True if complete else None,
            "Funding verified on the confirmation and its scored trades." if complete else
            "Verify funding on the admitted confirmation. Backfill missing history before revalidation.",
            code=None if complete else "funding_incomplete",
        ))
    policy = _mod("forven.policy")
    try:
        # A fresh profile may have saved only unrelated preferences. Use
        # the same enabled-by-default comparison the settings screen shows.
        engine = _db().kv_get("forven:settings", {}).get("data_engine_settings", {})
        defaults = _mod("forven.dataeng.settings").default_data_engine_settings_payload()
        source = {**defaults["source_reconciliation"], **engine.get("source_reconciliation", {})}
        if source["enabled"] is False:
            return checks
        ok, detail = policy._evaluate_source_divergence_gate(
            strategy_id, {"data_engine_settings": {"source_reconciliation": source}},
        )
    except Exception:
        ok, detail = False, policy.GateRejection(
            "Verify the saved source comparison and its settings.", reason_code="source_reconciliation_pending",
        )
    if not ok:
        code, kind = policy.classify_rejection_reason(detail)
        checks.append(_check(
            "source_reconciliation", "Venue price comparison", None if kind == "evidence" else False,
            str(detail), code=code,
        ))
    else:
        checks.append(_check("source_reconciliation", "Venue price comparison", True, str(detail)))
    return checks


def _admission_inputs(cfg: dict, k: dict, verdicts: dict) -> dict:
    """Bind the verdicts and the rules that judged them to a paper-to-live decision."""
    return {
        "probation": k, "verdicts": verdicts,
        **{key: cfg.get(key, {}) for key in ("gauntlet", "robustness_thresholds", "safety_floors", "paper_door")},
    }


def _shared_window(
    conn: sqlite3.Connection, row: Any, contract: dict, sample: dict, pace: float | None, end: datetime,
) -> dict:
    """Use the same effective policy, locked minimum and monitored time at review and commit."""
    from forven import paper_policy
    paper_windows = _mod("forven.portfolio.paper_windows")
    pool_access = _mod("forven.portfolio.pool_access")

    sid = row["id"]
    pol = pool_access.policy(conn)
    req = paper_policy.pace_requirement(pol, pace)
    started = _parse_ts(row["stage_changed_at"])
    bound = conn.execute("SELECT created_at FROM backtest_results WHERE result_id=? AND strategy_id=?",
                         (contract.get("result_id"), sid)).fetchone()
    bound_at = _parse_ts(bound[0]) if bound else None
    days = paper_windows.monitored_days(conn, sid, max(started, bound_at), end) if started and bound_at else 0
    review = paper_windows.window(conn, sid, contract, req, sample, days, pace, pol["version_id"])
    return {**review, "tier": req["tier"], "preset": pol["preset"]}


def _entry_version(
    row: Any, contract: dict, coin: str, rows: list[Any], cfg: dict, k: dict, verdicts: dict,
    sources: str, review: dict | None,
) -> str:
    inputs = _admission_inputs(cfg, k, verdicts)
    if review:
        # Recording a ready checkpoint changes history. Hash the decision
        # inputs, which must survive that write unchanged.
        inputs["window"] = {
            key: review[key] for key in ("pace", "tier", "need_trades", "need_days")
        } | {key: review["event"][key] for key in ("policy", "window", "monitored_days", "count", "digest")}
    return _evidence_version(row, contract, coin, rows, (inputs, sources))


def admission_version(row: Any, *, conn: Any = None) -> str | None:
    """Recompute the preflight fingerprint without running jobs or writing normalized config."""
    return _current_review_version(row, conn=conn)


def _current_review_version(row: Any, *, conn: Any, preview_pace: float | None = None) -> str | None:
    """Only read-only previews may check a ready window before the passing checkpoint is recorded."""
    policy = _mod("forven.policy")
    with _db().kv_read_scope(connection=conn) as conn:
        coin = _home_coin(policy, row["id"], row["symbol"])
        contract, error = _binding(row)
        rows = _paper_rows(conn, row["id"], coin)
        sources = _admission_sources(conn, row["id"], contract)
        stored = conn.execute("SELECT value FROM kv WHERE key='forven:pipeline_thresholds'").fetchone()
        cfg = policy._normalize_pipeline_config(json.loads(stored[0]) if stored else None)
        k = rules.settings(cfg)
        review = None
        if _mod("forven.shared_pool").pool_active():
            access = _mod("forven.portfolio.pool_access")
            key = "forven:pool:reviews:" + access.identity(row["id"], contract)
            saved = access.kv(conn, key)
            history = saved.get("history")
            preview = preview_pace is not None
            if error or (not preview and (not history or history[-1].get("pass") is not True)):
                return None
            if _stage(row) in {"paper", "paper_trading"}:
                sample = _paper_sample(rows, row["stage_changed_at"], contract, admission=True)
                pace = preview_pace if preview else saved.get("pace")
                review = _shared_window(conn, row, contract, sample, pace, _now())
                if (review["state"] != "passed" and not (preview and review["state"] == "ready")):
                    return None
                if sample["unresolved"] or (sample["return_pct"] or 0) <= 0:
                    return None
        if k["max_strategies"] and _probation_count(conn) >= k["max_strategies"]:
            raise ProbationError("All probation slots are occupied. Keep collecting paper evidence.")
        if any(check["ok"] is not True for check in _capital_data_checks(row["id"], contract)):
            return None
        required = [test for test, _ in rules.required_robustness_tests(k)]
        verdicts = robustness_verdicts(row["id"], required, contract=contract, cfg=cfg) if required else {}
        # Matching a fingerprint of a failed review cannot authorize entry.
        if any(verdicts.get(test, {}).get("status") != "pass" for test in required):
            return None
    return _entry_version(row, contract, coin, rows, cfg, k, verdicts, sources, review)


def _record_pool_review(
    sid: str, review: dict, quote: dict, version: str, *, passed: bool, automatic: bool,
) -> None:
    """A stale read may neither record a passing window nor request protected work."""
    paper_windows = _mod("forven.portfolio.paper_windows")
    pool_access = _mod("forven.portfolio.pool_access")

    with _db().get_db_immediate(timeout_seconds=2) as conn, _db().kv_read_scope(connection=conn):
        if automatic and not automation_enabled("auto_entry", conn=conn):
            raise ValueError("Automatic trial entry is disabled.")
        fresh = pool_access.offer(conn, sid)
        size, _ = pool_access.authorize(conn, sid, fresh)
        if fresh["terms"] != quote["terms"] or _allocation_block(sid, size, conn=conn):
            raise ValueError("Live allocation changed. Refresh the trial offer.")
        if review["state"] == "ready":
            paper_windows.record(review, passed, conn=conn)
        if passed and admission_version(_strategy_row(sid), conn=conn) != version:
            raise ValueError("Paper evidence or policy changed. Refresh the trial offer.")


def entry_check(
    strategy_id: str,
    cfg: dict | None = None,
    *,
    submit_holdout: bool = False,
    submit_holdout_when_clear: bool = False,
    reviewed_offer: tuple[str | None, str | None] | None = None,
) -> dict[str, Any]:
    """Can this paper strategy start probation? Every check, passing or not.

    ``ok`` is True (met), False (not met) or None (pending, e.g. a held-back
    test still running). ``eligible`` needs every check met.
    """
    return _entry_report(
        strategy_id, cfg, submit_holdout=submit_holdout, submit_holdout_when_clear=submit_holdout_when_clear,
        reviewed_offer=reviewed_offer,
    )


def _entry_report(
    strategy_id: str,
    cfg: dict | None = None,
    *,
    submit_holdout: bool = False,
    submit_holdout_when_clear: bool = False,
    reviewed_offer: tuple[str | None, str | None] | None = None,
    prior: Any = None,
) -> dict[str, Any]:
    """An existing trial can be reviewed by the independent scanner only.

    Keep the old research window and sealed result separate from current
    execution evidence. This internal path cannot submit, promote or authorize.
    """
    if prior is not None:
        if (submit_holdout or submit_holdout_when_clear or strategy_id != prior.strategy
                or _mod("forven.portfolio.ownership").incumbent_hold() != "pool_owner_required"):
            raise ProbationError("A continuation requires a fenced scanner and the exact admission.")
        prior.require_clean()
    cfg = cfg if cfg is not None else config()
    k = rules.settings(cfg)
    policy = _mod("forven.policy")
    row = _strategy_row(strategy_id)
    if row is None:
        raise ProbationError(f"Strategy {strategy_id} not found")
    stage = _stage(row)
    checks: list[dict[str, Any]] = []
    if prior is None:
        checks.append(_check(
            "stage", "In paper", stage in {"paper", "paper_trading"},
            "in paper" if stage in {"paper", "paper_trading"} else f"in {stage or 'unknown'}; probation starts from paper",
        ))
    else:
        if stage != "live_graduated" or row["stage_changed_at"] != prior.end:
            raise ProbationError("Previous operator admission changed.")
        checks.append(_check("stage", "Existing trial", True, "Verified original live admission"))
        checks.append(_check("prior_research", "Original research", True, "Reviewed at the original engine version"))

    since = prior.start if prior is not None else str(row["stage_changed_at"] or "").strip() or None
    started = _parse_ts(since)
    if not started or started > _now():
        checks.append(_check("paper_window", "Paper period", False, "Verify the paper start time"))
    if k["start_size_pct"] >= 100 or k["step_size_pct"] >= 100:
        checks.append(_check("probation_size", "Reduced size required", False,
                             "Both probation sizes must be below 100%."))
    paper_end = _parse_ts(prior.end) if prior is not None else _now()
    paper_days = (paper_end - started).days if started and paper_end else 0
    coin = _home_coin(policy, strategy_id, row["symbol"])
    contract, execution_error = _binding(row)
    if prior is not None and (coin != prior.asset or execution_error or not paper_end
            or _mod("forven.portfolio.models").identity("accepted-execution-v1", contract) != prior.current):
        raise ProbationError("The earlier admission does not match this execution contract.")
    with _db().kv_read_scope() as conn:
        rows = _paper_rows(conn, strategy_id, coin)
        sources = _admission_sources(conn, strategy_id, contract)
        checks.extend(_capital_data_checks(strategy_id, contract))
    sample_rows = rows if prior is None else [
        r for r in rows if str(r["execution_type"]).lower() == "paper"
        and (closed := _parse_ts(r["closed_at"])) is not None and closed <= paper_end
    ]
    sample = _paper_sample(sample_rows, since, contract if prior is None else prior.contract, admission=prior is None)
    confirmation = sample["confirmation"]
    if prior is not None and (confirmation["matched"] != prior.matched or sample["unresolved"]
                              or (sample["return_pct"] or 0) <= 0):
        raise ProbationError("The original paper evidence changed.")
    # Use current costs and replay history. Old fills do not supply a current
    # cost-coverage alternative or technical execution credits.
    pace, coverage, paper_edge = _edge_measurements(
        strategy_id, contract, coin, sample["rows"] if prior is None else [],
    )
    from forven import shared_pool

    review = None
    if prior is None and shared_pool.pool_active():
        with _db().kv_read_scope() as conn:
            review = _shared_window(conn, row, contract, sample, pace, paper_end)
        paper_days = review["event"]["monitored_days"]
        need = review["need_trades"]
        need_days = review["need_days"]
        tier = review["tier"]
        slow = tier=="slow"
        ok = review["state"] in {"ready","passed"}
        pace_txt = f"{pace:.1f}/mo" if pace is not None else "pace unmeasured"
        detail = (
            f"{confirmation['matched']} of {need} matching paper trade(s) and {paper_days} of {need_days} days "
            f"monitored ({tier} pace: {pace_txt}, preset: {review['preset']}, review {review['state']})"
        )
    else:
        slow, need, need_days = rules.confirmation_minimum(k, pace)
        if slow:
            ok = confirmation["matched"] >= need and paper_days >= need_days
            detail = (
                f"{confirmation['matched']} of {need} matching paper trade(s) and {paper_days} of {need_days} days "
                f"(slow strategy: backtest trades {pace:.1f} times a month)"
            )
        else:
            ok = confirmation["matched"] >= need
            detail = f"{confirmation['matched']} of {need} paper trades match the backtest replay"
    if confirmation["mismatched"]:
        detail += f"; {confirmation['mismatched']} paper trade(s) were not the replay's own"
    checks.append(_check("paper_confirmation", f"{coin} paper trades match the backtest", ok, detail))
    paper_return = sample["return_pct"]
    if sample["unresolved"] or (confirmation["matched"] and paper_return is None):
        checks.append(_check("paper_breakeven", f"{coin} paper result", False,
                             "Reconcile incomplete or duplicate paper trades",
                             code="unresolved_paper_trades"))
    elif paper_return is not None:
        checks.append(_check("paper_breakeven", f"{coin} paper profit after costs", paper_return > 0,
                             f"{coin} net result {paper_return:+.6g}%"))
    elif need == 0:
        checks.append(_check("paper_breakeven", f"{coin} paper result", False,
                             "No verified home-market return"))

    want = float(k["min_cost_coverage"])
    min_paper = int(k["paper_edge_min_trades"])
    paper_ok = bool(
        min_paper and paper_edge["trades"] >= min_paper
        and paper_edge["coverage"] is not None and paper_edge["coverage"] >= want
    )
    if coverage is not None and coverage >= want:
        checks.append(_check(
            "edge_covers_costs", "Edge covers costs", True,
            f"average trade covers {_floor_tenth(coverage):.1f}x the round-trip cost (need {want:g}x)",
        ))
    elif paper_ok:
        checks.append(_check(
            "edge_covers_costs", "Edge covers costs", True,
            f"{paper_edge['trades']} matching paper trades on {paper_edge['coin']} average "
            f"{_floor_tenth(paper_edge['coverage']):.1f}x the round-trip cost (need {want:g}x); "
            + ("the backtest's average trade is not measured" if coverage is None
               else f"the backtest's covers {_floor_tenth(coverage):.1f}x"),
        ))
    else:
        if coverage is None:
            detail = "the backtest's average trade is not measured"
        else:
            detail = f"average trade covers {_floor_tenth(coverage):.1f}x the round-trip cost (need {want:g}x)"
        if min_paper and paper_edge["trades"]:
            paper_cov = paper_edge["coverage"]
            detail += (
                f"; paper: {paper_edge['trades']} of {min_paper} matching trades on {paper_edge['coin']}"
                + (f" averaging {_floor_tenth(paper_cov):.1f}x" if paper_cov is not None else "")
            )
        try:
            pool = _mod("forven.paper_pool").settings(cfg)
            retire_at = int(pool.get("retire_edge_min_trades") or 0) if pool.get("retire_enabled") else 0
        except Exception:  # noqa: BLE001 — unknown: the operator's call, as before
            retire_at = 0
        checks.append(_check(
            "edge_covers_costs", "Edge covers costs", False, detail,
            paper_trades=int(paper_edge["trades"] or 0), paper_need=min_paper, retire_trades=retire_at,
            unmeasured=True if coverage is None else None, min_cost_coverage=want,
            backtest_coverage=coverage, paper_coverage=paper_edge["coverage"],
        ))

    checks.append(_check(
        "execution_verified", "Execution settings verified", bool(contract.get("result_id")) and not execution_error,
        str(execution_error or ("Verified promotion backtest" if contract.get("result_id") else "Missing backtest ID")),
        code=getattr(execution_error, "reason_code", None),
    ))

    try:
        fresh, fresh_detail = policy._check_engine_artifact_freshness(strategy_id)
        checks.append(_check("engine_fresh", "Results from the current engine", bool(fresh), str(fresh_detail),
                             code=getattr(fresh_detail, "reason_code", None)))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("engine_fresh", "Results from the current engine", False, f"unverifiable: {exc}"))

    try:
        bt_returns, bt_info = backtest_returns(strategy_id, cfg, confirmation=contract)
        missing_confirmation = bt_info.get("reason") == "confirmation_unavailable"
        bt_count = len(bt_returns)
        min_bt = rules.MIN_BACKTEST_TRADES
        bt_ok = bt_count >= min_bt
        if bt_ok:
            bt_detail = f"{bt_count} backtest trades on disk for drawdown, streak and band limits"
        elif bt_count > 0:
            bt_detail = (
                f"only {bt_count} backtest trade(s) on disk (need at least {min_bt} to check probation limits); "
                "re-run its backtest on the strategy page"
            )
        else:
            bt_detail = (
                "backtest trades file is missing on disk, so probation drawdown, losing-streak and band limits "
                "can't be checked; re-run its backtest on the strategy page"
            )
        rebuild = None
        if missing_confirmation:
            bt_detail = "Restore the accepted confirmation trades or revalidate the strategy through Gauntlet."
        elif not bt_ok and bt_count == 0:
            rebuild = backtest_rebuild_state(strategy_id)
            if rebuild["state"] == "rebuilding":
                bt_detail = (
                    "no backtest trades on disk; Forven is re-running its backtest automatically "
                    f"(try {max(1, rebuild['attempts'])} of {BACKTEST_REBUILD_MAX_ATTEMPTS})"
                )
            elif rebuild["state"] == "failed":
                bt_detail = (
                    f"no backtest trades on disk and {rebuild['attempts']} automatic re-runs did not "
                    "bring them back; re-run its backtest on the strategy page or archive it"
                )
        checks.append(_check(
            "backtest_trades", "Backtest trades for limits", bt_ok, bt_detail,
            trades_missing=True if (not missing_confirmation and bt_count == 0) else None,
            code=None if bt_ok else (
                "confirmation_unavailable" if missing_confirmation
                else "backtest_too_few_trades" if bt_count > 0
                else "backtest_rebuild_failed" if rebuild and rebuild["state"] == "failed"
                else "backtest_rebuilding"
            ),
        ))
    except Exception as exc:  # noqa: BLE001 — fail closed before real money
        checks.append(_check(
            "backtest_trades", "Backtest trades for limits", False,
            f"backtest trades unavailable: {exc}",
        ))

    size = float(prior.tier_pct if prior is not None else k["start_size_pct"])
    quote = None
    requesting = submit_holdout or submit_holdout_when_clear
    hold = _mod("forven.portfolio.ownership").incumbent_hold()
    if (review and review["state"] in {"ready", "passed"} and not hold
            and all(c["ok"] is True for c in checks if c["key"] != "paper_breakeven")
            and not sample["unresolved"] and sample["return_pct"] is not None):
        access = _mod("forven.portfolio.pool_access")
        try:
            with _db().kv_read_scope() as conn:
                quote = access.offer(conn, strategy_id, refresh=bool(requesting and reviewed_offer and all(reviewed_offer)))
                if quote["policy_version"] != review["event"]["policy"]:
                    raise ValueError("Paper policy changed. Refresh the trial offer.")
                size, _ = access.authorize(conn, strategy_id, quote)
            checks.append(_check("pool_fit", "Execution size", True, f"First live check at {size:g}% of normal size"))
        except (TypeError, ValueError, KeyError, ArithmeticError) as exc:
            code = "market_lot_unavailable" if isinstance(exc, access.LotUnavailable) else "trial_size_unavailable"
            checks.append(_check("pool_fit", "Execution size", None, str(exc), code=code))
    refusal = _allocation_block(strategy_id, size)
    try:
        netting_on = bool(_mod("forven.live_netting").enabled())
    except Exception:  # noqa: BLE001
        netting_on = False
    ok_detail = (
        "shared coins is on — strategies share coins and draw on live slots"
        if netting_on
        else "no other live strategy trades this coin and side, and the wallet can hold it"
    )
    checks.append(_check(
        "live_admission", "Room on the live account", refusal is None,
        refusal or ok_detail,
    ))

    try:
        vol = _mod("forven.live_liquidity").volume_floor(coin, include_pending=True)
    except Exception:  # An unavailable admission check never authorizes new exposure.
        vol = {"day_volume": None, "floor": None, "ok": None}
    coin_volume = None
    if vol is not None:
        coin_volume = {"current": vol["day_volume"], "required": vol["floor"]}
        code = None
        if vol["ok"] is None:
            code = "market_volume_unavailable"
            detail = f"24h volume unavailable for {coin or 'the home market'}. Check public market data and retry."
        elif vol["ok"]:
            detail = f"{vol['asset']} trades ${vol['day_volume']:,.0f} a day (floor ${vol['floor']:,.0f})"
        else:
            code = "low_market_volume"
            detail = _mod("forven.live_liquidity").describe(vol) + ". Wait for volume to recover."
        checks.append(_check(
            "coin_volume", "Coin liquid enough for live", vol["ok"], detail, code=code, **coin_volume,
        ))

    rec = get_record(strategy_id)
    if rec and stage in {"paper", "paper_trading"} and (
        rec["state"] == rules.STATE_DEMOTING or (since and _archive_due(rec, k) == since)
    ):
        checks.append(_check(
            "demotion_pending", "Previous probation decision", None,
            "Finish the pending demotion or archive review before another live entry.",
        ))
    if rec and rec.get("last_demoted_at"):
        demoted = _parse_ts(rec["last_demoted_at"])
        wait = int(k["reentry_cooldown_days"])
        if demoted is not None:
            days = (_now() - demoted).days
            checks.append(_check(
                "cooldown", "Cooldown after demotion", days >= wait,
                f"demoted {days} of {wait} days ago",
            ))

    cap = int(k["max_strategies"])
    if cap:
        with _db().kv_read_scope() as conn:
            in_now = _probation_count(conn)
        checks.append(_check(
            "capacity", "Room in probation", in_now < cap, f"{in_now} of {cap} strategies in probation",
        ))

    # Required gauntlet robustness tests run before held-back so a fragile
    # strategy never burns a quarterly family holdout shot.
    required_tests = rules.required_robustness_tests(k)
    verdicts: dict[str, dict[str, Any]] = {}
    if required_tests:
        try:
            verdicts = robustness_verdicts(strategy_id, [t for t, _ in required_tests], contract=contract, cfg=cfg)
            failed_labels = [label for t, label in required_tests if verdicts.get(t, {}).get("status") == "fail"]
            missing_labels = [
                label for t, label in required_tests if verdicts.get(t, {}).get("status") not in {"pass", "fail"}
            ]
            passed_labels = [label for t, label in required_tests if verdicts.get(t, {}).get("status") == "pass"]
            passed_tests = [t for t, _ in required_tests if verdicts.get(t, {}).get("status") == "pass"]
            if failed_labels or missing_labels:
                parts = []
                if failed_labels:
                    parts.append("failed " + ", ".join(failed_labels))
                if missing_labels:
                    parts.append("missing " + ", ".join(missing_labels))
                for test, label in required_tests:
                    result = verdicts.get(test, {})
                    if result.get("status") != "pass" and result.get("detail"):
                        parts.append(f"{label} — {result['detail']}")
                code = "robustness_failed" if failed_labels else "robustness_missing"
                checks.append(_check(
                    "robustness", "Robustness tests", False if failed_labels else None, "; ".join(parts),
                    code=code, failed_tests=failed_labels or None, missing_tests=missing_labels or None,
                    passed_tests=passed_tests,
                ))
            else:
                checks.append(_check(
                    "robustness", "Robustness tests", True,
                    "passed " + ", ".join(passed_labels), passed_tests=passed_tests,
                ))
        except Exception as exc:  # noqa: BLE001 — fail closed before real money
            checks.append(_check(
                "robustness", "Robustness tests", None,
                f"robustness results unavailable: {exc}", code="robustness_missing",
            ))

    # The research paper door can defer selection-bias checks to live. The
    # probation path replaces the old live gate, so it must run that same DSR
    # before authorizing real orders or consuming the one held-back sample.
    # An unconfirmed paper sample is already a hard stop, not a failed DSR.
    rob = cfg.get("robustness_thresholds") or {}
    comparison: dict[str, Any] = {}
    if (rob.get("deflated_sharpe_gate_enabled", False)
            and (stage in {"paper", "paper_trading"} or prior is not None)
            and all(c["ok"] is True for c in checks)):
        try:
            reason = policy._live_dsr_reason(
                strategy_id, [r["net"] for r in sample["rows"]], cfg,
                confirmation_result_id=str((contract if prior is None else prior.contract)["result_id"]),
                comparison=comparison,
            )
            code = getattr(reason, "reason_code", None)
            if reason is None and (comparison.get("current") is None or comparison.get("required") is None):
                reason, code = "No verified confidence score. Check the confirmation trades.", "dsr_unavailable"
        except Exception:  # noqa: BLE001 — unknown evidence never authorizes a live entry
            reason, code = "Cannot verify returns. Review the confirmation and matched paper trades.", "dsr_unavailable"
        detail = (str(reason) if reason else
                  f"Confirmation and matching paper trades scored {comparison['current']:.4g} "
                  f"(minimum {comparison['required']:g}).")
        checks.append(_check(
            "deflated_sharpe", "Deflated Sharpe", None if code == "dsr_unavailable" else reason is None, detail,
            code=code, **comparison,
        ))

    # Recheck an earlier held-back verdict too, without requesting another
    # draw when the strict paper door was responsible for it.
    if hold:
        checks.append(_check("execution_owner", "Execution authority", None,
                             "A current pool decision is required before live entry.", code=hold))
    version = None
    if (requesting and review and quote) or all(c["ok"] is True or c["key"] == "execution_owner" for c in checks):
        version = _entry_version(row, contract, coin, rows, cfg, k, verdicts, sources, review)
    if requesting and reviewed_offer is not None and (
        (review and (not quote or reviewed_offer != (quote["terms"], version)))
        or (not review and any(value is not None for value in reviewed_offer))
    ):
        checks.append(_check("trial_review", "Trial confirmation", None,
                             "Review the current account, paper evidence and trial terms before confirming.",
                             code="stale_validation"))
    if (review and requesting and quote and version
            and all(c["ok"] is True for c in checks if c["key"] != "paper_breakeven")):
        try:
            _record_pool_review(strategy_id, review, quote, version, passed=paper_return > 0,
                                automatic=reviewed_offer is None)
        except (TypeError, ValueError, KeyError, ArithmeticError, sqlite3.Error) as exc:
            checks.append(_check("trial_review", "Trial confirmation", None, str(exc), code="stale_validation"))
    held_at_paper = _mod("forven.paper_door").holdout_at_paper(cfg)
    others_clear = all(c["ok"] is True for c in checks)
    submit = bool(submit_holdout and others_clear and not held_at_paper)
    if not submit and submit_holdout_when_clear and others_clear and not held_at_paper:
        submit = _holdout_missing(strategy_id)
    holdout_submitted = submit
    try:
        if prior is not None:
            prior.verify_holdout(dict(row))
            holdout = None
        else:
            holdout = policy.holdout_gate_reason(strategy_id, submit=submit, stage="live")
    except Exception as exc:  # noqa: BLE001
        holdout = (f"held-back test unavailable: {exc}", "error")
    if holdout is None:
        detail = "Verified original held result" if prior is not None else "passed or not required"
        checks.append(_check("held_back", "Held-back test", True, detail))
    else:
        pending = "pending" in str(holdout[1] or "")
        checks.append(_check(
            "held_back", "Held-back test", None if pending else False, str(holdout[0]), code=str(holdout[1] or "") or None,
        ))

    coins = policy.strategy_container_coins(strategy_id, row["symbol"]) if stage.startswith("paper") else None
    notes = []
    if coins and len(coins) > 1:
        notes.append(
            f"Paper trades {len(coins)} coins. Live execution uses the home coin {coins[0]} only, "
            "and the other coins resume in paper if it is demoted"
        )
    eligible = prior is None and all(c["ok"] is True for c in checks)
    # A fenced-off incumbent must remain ineligible, even when its research
    # is current. Export its fingerprint only for an independent pool review.
    pool_review = (
        hold == "pool_owner_required"
        and all(c["ok"] is True or c["key"] == "execution_owner" for c in checks)
        and not holdout_submitted
    )
    return {
        **({"pool_evidence_version": version} if pool_review else {}),
        "evidence": _mod("forven.portfolio.evidence").classify(checks),
        "pool_basis": _mod("forven.portfolio.pool_eligibility").capture(
            strategy_id, contract, coin, checks, pace, coverage, paper_edge, want, min_paper, bool(required_tests),
        ),
        "accepted_pace": None if pace is None else str(pace),
        "strategy_id": strategy_id,
        "eligible": eligible,
        "deflated_sharpe": comparison or None,
        "coin_volume": coin_volume,
        "checks": checks,
        "failing": [c for c in checks if c["ok"] is not True],
        "version": version if eligible else None,
        "trial_offer": quote,
        "slow": slow,
        "trades_per_month": None if pace is None else round(pace, 2),
        "paper_days": paper_days,
        "shared_pool_active": review is not None,
        "review_window": review["state"] if review else None,
        "confirmation": confirmation,
        "last_matched_at": sample["last_matched_at"],
        "need_trades": need,
        "need_days": need_days,
        "notes": notes,
        "holdout_submitted": holdout_submitted,
        "paper_return_pct": paper_return,
        "home_coin": coin,
        "unresolved_trades": sample["unresolved"],
    }


def _home_coin(policy: Any, strategy_id: str, symbol: object) -> str:
    """The coin probation trades: the container's first coin, else the symbol's base."""
    try:
        coins = policy.strategy_container_coins(strategy_id, symbol)
    except Exception:  # noqa: BLE001
        coins = None
    if coins:
        return str(coins[0]).upper()
    return str(symbol or "").split("/")[0].split("-")[0].upper()


def _edge_measurements(
    strategy_id: str, contract: dict, coin: str, sample_rows: Sequence[dict],
) -> tuple[float | None, float | None, dict[str, Any]]:
    """Use the same home-market fills, confirmation and costs for admission and retirement."""
    pool = _mod("forven.paper_pool")
    ref = reference_edge(strategy_id, contract=contract)
    pace, avg_trade = _mod("forven.policy")._backtest_pace(ref["metrics"] or {})
    # A costlier execution contract must clear its own fees and slippage.
    # Keep the existing cost floor for cheaper or legacy assumptions.
    fee = _finite(contract.get("fee_bps")) or 0.0
    slip = _finite(contract.get("slippage_bps")) or 0.0
    cost = max(pool.DEFAULT_ROUND_TRIP_COST, 2.0 * (fee + slip) / 10000.0)
    moves = ref["moves"]
    coverage = math.fsum(moves) / len(moves) / cost if moves else pool.cost_coverage(avg_trade, cost)
    paper_moves = _trade_moves([
        {"entry_price": row["entry"], "exit_price": row["exit"], "direction": row["direction"]}
        for row in sample_rows
    ])
    paper = {
        "coin": coin,
        "trades": len(paper_moves),
        "coverage": _finite(math.fsum(paper_moves) / len(paper_moves) / cost) if paper_moves else None,
    }
    return pace, _finite(coverage), paper


def _floor_tenth(value: float) -> float:
    """Round down to one decimal, so 1.96x reads 1.9x, not a passing-looking 2.0x."""
    return math.floor(value * 10.0 + 1e-9) / 10.0


def _review_robustness_result(name: str, metrics: dict, stored: dict, cfg: dict) -> tuple[str, str]:
    """Grade only completed measurements against the current live controls."""
    policy = _mod("forven.policy")
    if (not metrics or metrics.get("non_required_failure") or stored.get("non_required_failure")
            or policy.is_nonresult_validation_row(metrics, stored)):
        return "missing", "Wait for a completed test or re-run it if the job failed."
    # Neither a job's requested budget nor a historical verdict-only summary
    # proves the simulations actually ran. Check raw observations first.
    valid = policy.validate_robustness_payload(name, metrics)
    if not valid.get("ok"):
        return "missing", str(valid.get("reason") or "Re-run validation to restore the measurements.")
    verdict = str(metrics.get("verdict") or "").strip().upper()
    if name == "param_jitter" and metrics.get("not_applicable") is True and not policy._verdict_payload_failed(metrics):
        return "pass", ""
    if verdict not in {"PASS", "FAIL"}:
        return "missing", "Re-run validation to obtain an explicit verdict."
    payload = policy._validation_row_to_verdict_payload(name, metrics, stored, pipeline=cfg)
    needed = {
        "cost_stress": ("stressed_sharpe", "degradation_pct"),
        "param_jitter": ("pass_rate",),
        "monte_carlo": ("percentile_score",),
        "walk_forward": ("avg_oos_sharpe", "degradation", "total_oos_trades"),
        "regime_split": ("profitable_regime_pct",),
    }
    absent = [field for field in needed.get(name, ()) if payload.get(field) is None]
    if absent:
        return "missing", f"Re-run validation for {', '.join(absent)}."
    floors = cfg.get("safety_floors") or {}
    thresholds = cfg.get("robustness_thresholds") or {}
    if name == "walk_forward":
        reason = policy.probation_walk_forward_rejection(metrics, payload, cfg)
    else:
        reason = policy.measured_live_robustness_rejection({name: payload}, cfg)
    if not reason and name == "param_jitter":
        reason = policy._jitter_reason(payload, thresholds, floors)
    if reason:
        status = "missing" if policy.classify_rejection_reason(reason)[1] == "evidence" else "fail"
        return status, str(reason)
    if policy._verdict_payload_failed(metrics):
        return "fail", ""
    return "pass", ""


def robustness_verdicts(
    strategy_id: str, test_types: list[str] | tuple[str, ...] | None = None,
    *, contract: dict | None = None, cfg: dict | None = None,
) -> dict[str, dict[str, Any]]:
    """Only the confirmation accepted at paper admission can support probation."""
    policy = _mod("forven.policy")
    evidence = _mod("forven.transition_evidence")
    wanted = {
        policy._canonicalize_gauntlet_verdict_test(t)
        for t in (test_types if test_types is not None else [name for name, _, _ in rules.ROBUSTNESS_TESTS])
    }
    if not wanted:
        return {}
    kinds = sorted(wanted | ({"parameter_jitter"} if "param_jitter" in wanted else set()))
    placeholders = ",".join("?" * len(kinds))
    stale_engine = _mod("forven.engine_provenance").is_stale_engine_artifact
    stale_source = _mod("forven.strategies.identity").stale_source_identity
    stale_data = _mod("forven.data_provenance").is_stale_data_artifact
    out: dict[str, dict[str, Any]] = {
        name: {"status": "missing", "verdict": None, "stale": False} for name in sorted(wanted)
    }
    with _db().kv_read_scope() as conn:
        # This runs during the final writer-side comparison too. Never invoke
        # configuration self-healing or run a job from this read.
        strategy = _strategy_row(strategy_id)
        if strategy is None:
            return out
        if contract is None:
            contract, error = _binding(strategy)
            if error:
                return out
        baseline = _confirmation_reference(strategy_id, contract)
        if baseline is None:
            return out
        # A newer workflow may be evaluating an unrelated confirmation with
        # identical parameters. Preserve the admitted workflow's step links.
        binding = evidence._validation_binding(conn, strategy_id, baseline)
        if binding is None:
            return out
        if cfg is None:
            stored = conn.execute("SELECT value FROM kv WHERE key='forven:pipeline_thresholds'").fetchone()
            cfg = policy._normalize_pipeline_config(json.loads(stored[0]) if stored else None)
        current = _mod("forven.util").params_fingerprint(strategy["params"])
        rows = conn.execute(
            f"""SELECT result_id, result_type, config_json, metrics_json, symbol, timeframe, created_at
                FROM backtest_results br
                WHERE br.strategy_id = ? AND {evidence.VISIBLE_EVIDENCE_SQL}
                  AND LOWER(TRIM(br.result_type)) IN ({placeholders})
                ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC""",
            (strategy_id, *kinds),
        )
        settled: set[str] = set()
        for row in rows:
            name = policy._canonicalize_gauntlet_verdict_test(row["result_type"])
            if name in settled:
                continue
            stamp = evidence.result_object(row["config_json"]) or {}
            metrics = binding.validated_metrics(row, stamp)
            if metrics is None:
                continue
            stamped = str(stamp.get("params_hash") or "").strip()
            if stamped and stamped != current:
                continue
            result = out[name]
            if stale_engine(stamp) or stale_source(stamp) or stale_data(stamp, row["symbol"] or "", row["timeframe"] or "1h"):
                result.update(stale=True, detail="Re-run validation with the current engine, source and market data.")
                settled.add(name)
                continue
            status, detail = _review_robustness_result(name, metrics, stamp, cfg)
            # A pending or incomplete retry cannot erase a measured failure,
            # nor authorize a held-back run on the strength of an older pass.
            if "evidence" not in result or status == "fail":
                verdict = str(metrics.get("verdict") or "").strip().upper()
                result.update(status=status, detail=detail, verdict=verdict if status != "missing" else None,
                              evidence=hashlib.sha256(json.dumps(tuple(row), default=str).encode()).hexdigest())
            if status != "missing":
                settled.add(name)
            if settled == wanted:
                break
    return out


def _holdout_missing(strategy_id: str) -> bool:
    """True when this strategy has never had its held-back test (the shot is unspent)."""
    try:
        return _mod("forven.robustness.engine").holdout_state(strategy_id).get("state") == "missing"
    except Exception as exc:  # noqa: BLE001 — unknown state: leave the shot for an operator start
        log.debug("Held-back test state unavailable for %s: %s", strategy_id, exc)
        return False


def _notify(strategy_id: str, title: str, summary: str, *, severity: str = "info", kind: str) -> None:
    try:
        _mod("forven.notifications").emit_notification(
            "pipeline_transition",
            severity=severity,
            source="live_admission" if _mod("forven.shared_pool").pool_active() else "probation",
            title=title,
            summary=summary,
            metadata={"strategy_id": strategy_id, "probation": kind, "execution_type": "live"},
            dedupe_key=f"probation:{kind}:{strategy_id}:{_now().strftime('%Y%m%d%H')}",
        )
    except Exception as exc:  # noqa: BLE001 — a lost notification never blocks a move
        log.warning("Probation notification failed for %s: %s", strategy_id, exc)


def _label(strategy_id: str) -> str:
    row = _strategy_row(strategy_id)
    if not row:
        return strategy_id
    return f"{row['display_id'] or strategy_id} ({row['symbol'] or '?'} {row['timeframe'] or ''})".strip()


def _is_operator(actor: str) -> bool:
    return actor.lower() != ACTOR


def start(
    strategy_id: str,
    *,
    actor: str,
    confirm: str | None = None,
    terms: str | None = None,
    evidence_version: str | None = None,
    bypass: bool = False,
    reason: str = "",
    cfg: dict | None = None,
) -> dict[str, Any]:
    """Move a paper strategy into probation (live at the start size).

    Manual shared-pool entries require both the displayed offer and paper
    review alongside ``PROBATION``. Older clients may send ``bypass``, which is inert.
    """
    cfg = cfg if cfg is not None else config()
    k = rules.settings(cfg)
    operator = _is_operator(actor)
    if not operator and not automation_enabled("auto_entry"):
        raise ProbationError("Automatic probation entry is disabled or cannot be verified.")
    if operator and str(confirm or "").strip().upper() != rules.CONFIRM_PHRASE:
        raise ProbationError(
            f"Type {rules.CONFIRM_PHRASE} to confirm: this trades real money", needs_confirm=rules.CONFIRM_PHRASE
        )
    row = _strategy_row(strategy_id)
    if row is None:
        raise ProbationError(f"Strategy {strategy_id} not found")
    brain = _mod("forven.brain")
    if _stage(row) not in {"paper", "paper_trading"}:
        raise ProbationError("Probation requires verified home-market evidence from paper")
    reviewed = (terms, evidence_version) if operator else None
    report = entry_check(strategy_id, cfg, submit_holdout=True, reviewed_offer=reviewed)
    failing = report["failing"]
    if failing:
        raise ProbationError(
            "Cannot start probation: " + "; ".join(f"{c['label']}: {c['detail']}" for c in failing),
            checks=report["checks"],
        )
    size = float(k["start_size_pct"])
    trial_plan = report.get("trial_offer")
    context = {"bypassed": [], "version": report["version"]}
    if report.get("shared_pool_active"):
        if not trial_plan or (operator and reviewed != (trial_plan["terms"], report["version"])):
            raise ProbationError("Refresh the trial offer before confirming.", checks=report["checks"])
        size = float(trial_plan["recommended_tier_pct"])
        context.update(pool_quote=trial_plan, reviewed_offer=reviewed)
    transition = brain.transition_stage(
        strategy_id,
        "live_graduated",
        reason=reason or ("Operator started live trial" if operator else "Paper confirmation passed: live trial"),
        actor=actor,
        probation_entry=True,
        probation_context={**context, "size": size},
    )
    if str(transition.get("to") or "") != "live_graduated":
        raise ProbationError(
            f"Probation blocked: {transition.get('blocked_reason') or 'the stage change was refused'}",
            checks=report["checks"],
        )
    if transition.get("reason_code") == "concurrent_idempotent":
        return status(strategy_id, cfg)
    if trial_plan:
        _notify(strategy_id, f"First live execution check for {_label(strategy_id)}",
                f"Entered at {size:g}% of normal allocation. Full size requires verified settlement.",
                severity="warn",kind="started")
        return status(strategy_id,cfg)
    _db().log_activity(
        "warning", "probation",
        f"{strategy_id} started probation at {size:g}% size ({actor})",
        {"strategy_id": strategy_id, "actor": actor, "bypassed": []},
    )
    _notify(
        strategy_id,
        f"Probation started: {_label(strategy_id)}",
        f"Trading real money at {size:g}% size. Full size after {k['graduate_trades']} live trades if it keeps to its backtest.",
        severity="warn",
        kind="started",
    )
    return status(strategy_id, cfg)


def _live_profit_block(record: dict) -> str | None:
    """A small winning trade can hide a larger dollar loss in the margin returns."""
    total, cash = _finite(record.get("live_return_pct")), _finite(record.get("live_net_usd"))
    if total is None or cash is None or record.get("unresolved_trades"):
        if record.get("live_trades") == 0 and not record.get("unresolved_trades"):
            return "Wait for trades opened under the current execution approval to close before increasing size."
        return "Reconcile live returns and net dollars before increasing size."
    if total <= 0 or cash <= 0:
        return f"Both live margin returns ({total:+.6g}%) and net dollars ({cash:+.6g} USD) must be positive."
    if record.get("prior_live_trades"):
        lifetime = _finite(record.get("probation_return_pct"))
        lifetime_cash = _finite(record.get("probation_net_usd"))
        if lifetime is None or lifetime_cash is None or lifetime <= 0 or lifetime_cash <= 0:
            return "Margin returns and net dollars must also be positive over the full probation period."
    return None


def _size_increase_block(record: dict, entry_block: str | None, k: dict) -> str | None:
    if entry_block:
        return entry_block
    if k["start_size_pct"] >= 100 or k["step_size_pct"] >= 100:
        return "Set both probation sizes below 100% in Settings before increasing size."
    if record["unresolved_trades"]:
        return "Reconcile unresolved live trades before increasing size."
    if record["limits_unmeasured"]:
        return "Restore the approved backtest trades to measure limits before increasing size."
    if record["triggers"]:
        return "Resolve the demotion trigger before increasing size: " + "; ".join(
            trigger["label"] for trigger in record["triggers"]
        )
    return _live_profit_block(record)


def _earned_size(record: dict, k: dict) -> float:
    """Full size needs a separate graduation decision, even after enough trades."""
    return min(rules.ladder_size_pct(record["live_trades"], k), float(k["step_size_pct"]))


def set_size(strategy_id: str, size_pct: float | None, *, actor: str, confirm: str | None = None) -> dict[str, Any]:
    """Set a probation strategy's size by hand (it holds until changed), or None to follow the ladder again.

    100% is graduation: use ``graduate``.
    """
    if _mod("forven.shared_pool").pool_active():
        raise ProbationError("Legacy size steps are unavailable under shared capital")
    rec = get_record(strategy_id)
    if not rec or not rec["in_probation"]:
        raise ProbationError(f"{strategy_id} is not in probation")
    size = float(size_pct) if size_pct is not None else None
    if size is not None and (not math.isfinite(size) or size <= 0 or size > 100):
        raise ProbationError("Size must be greater than zero and at most 100 percent")
    if size == 100:
        return graduate(strategy_id, actor=actor, confirm=confirm)
    version = None
    if size is None or size > rec["size_pct"]:
        cfg = config()
        record = live_record(strategy_id, rec, cfg)
        k = knobs(cfg)
        earned = _earned_size(record, k)
        size = earned if size is None else size
        if size >= 100:
            raise ProbationError("Full size requires graduation")
        if size > rec["size_pct"]:
            if not _is_operator(actor) and (rec["size_locked"] or not automation_enabled("auto_entry")):
                raise ProbationError("An automatic size increase is no longer authorized.")
            if block := _home_hold(strategy_id) or _size_increase_block(record, blocks_new_entries(strategy_id), k):
                raise ProbationError(block)
            if size > earned:
                raise ProbationError(
                    f"The current probation limit is {earned:g}% after {record['live_trades']} verified live trades. "
                    "Follow the size ladder or complete graduation before increasing it."
                )
        version = record["evidence_version"]
    manual = size_pct is not None
    _save(strategy_id, expected=rec, evidence_version=version, automatic=not _is_operator(actor),
          size_pct=size, size_locked=manual,
          history_event={"event": "size_set" if manual else "ladder_resumed", "actor": actor, "size_pct": size})
    _db().log_activity("info", "probation", f"{strategy_id} probation size set to {size:g}% by {actor}",
                       {"strategy_id": strategy_id, "size_pct": size})
    return status(strategy_id)


def graduation_check(strategy_id: str, rec: dict, cfg: dict | None = None, record: dict | None = None) -> dict[str, Any]:
    cfg = cfg if cfg is not None else config()
    k = rules.settings(cfg)
    record = record if record is not None else live_record(strategy_id, rec, cfg)
    need = int(k["graduate_trades"])
    unmeasured = bool(record.get("limits_unmeasured"))
    if unmeasured:
        range_ok = False
        range_detail = (
            "The admitted backtest has too few verified trades to set full-size limits. "
            "Restore its trade history or review the live execution settings."
        )
    else:
        range_ok = not record["triggers"]
        range_detail = "; ".join(t["label"] for t in record["triggers"]) or "no demotion trigger hit"
    total = record["live_return_pct"]
    profit_block = _live_profit_block(record)
    checks = [
        _check("live_trades", "Live trades", record["live_trades"] >= need, f"{record['live_trades']} of {need} live trades"),
        _check("live_result", "Live profit after costs", profit_block is None,
               profit_block or f"live total {total:+.6g}%, {record['live_net_usd']:+.6g} USD"),
        _check("no_triggers", "Inside the backtest's range", range_ok, range_detail),
    ]
    if hold := _home_hold(strategy_id):
        checks.append(_check("home_evidence", "Home-market paper evidence", False, hold,
                             code="unresolved_paper_admission"))
    refusal = _allocation_block(strategy_id, 100.0)
    checks.append(_check("live_admission", "Account allocation at full size", refusal is None,
                         refusal or "No allocation conflict at full size"))
    live_evidence = _mod("forven.live_evidence")
    if live_evidence.settings(cfg)["live_require_breadth"]:
        why = live_evidence.breadth_reason(_mod("forven.policy").strategy_breadth(strategy_id), require_support=True)
        checks.append(_check("breadth", "Breadth test", why is None, why or "works on other coins"))
    return {"eligible": all(c["ok"] is True for c in checks), "checks": checks,
            "evidence_version": record.get("evidence_version"),
            "failing": [c for c in checks if c["ok"] is not True]}


def graduate(
    strategy_id: str, *, actor: str, confirm: str | None = None, bypass: bool = False, cfg: dict | None = None
) -> dict[str, Any]:
    """Full size: the probation ends and the strategy stays live at 100%.

    An operator types ``GO LIVE``. The legacy bypass flag cannot waive any check.
    """
    cfg = cfg if cfg is not None else config()
    if _mod("forven.shared_pool").pool_active():
        phrase = _mod("forven.exchange.risk").GO_LIVE_CONFIRM_PHRASE
        if not _is_operator(actor) or str(confirm or "").strip().upper()!=phrase:
            raise ProbationError(f"Type {phrase} to confirm full size",needs_confirm=phrase)
        if not _mod("forven.portfolio.pool_access").settle(strategy_id,operator=actor):
            raise ProbationError("Complete and reconcile the first-live execution check before graduation.")
        return status(strategy_id,cfg)
    rec = get_record(strategy_id)
    if not rec or not rec["in_probation"]:
        raise ProbationError(f"{strategy_id} is not in probation")
    blocked = blocks_new_entries(strategy_id)
    if blocked:
        raise ProbationError(blocked)
    operator = _is_operator(actor)
    if not operator and (rec["size_locked"] or not automation_enabled("auto_graduate")):
        raise ProbationError("Automatic graduation is locked, disabled or cannot be verified.")
    phrase = _mod("forven.exchange.risk").GO_LIVE_CONFIRM_PHRASE
    if operator and str(confirm or "").strip().upper() != phrase:
        raise ProbationError(f"Type {phrase} to confirm full size", needs_confirm=phrase)
    report = graduation_check(strategy_id, rec, cfg)
    if report["failing"]:
        raise ProbationError(
            "Cannot graduate to full size: " + "; ".join(f"{c['label']}: {c['detail']}" for c in report["failing"]),
            checks=report["checks"],
        )
    _save(strategy_id, expected=rec, evidence_version=report["evidence_version"], automatic=not operator,
          state=rules.STATE_GRADUATED, size_pct=100.0, size_locked=False, status_reason=None,
          history_event={"event": "graduated", "actor": actor, "bypassed": []})
    _db().log_activity("warning", "probation", f"{strategy_id} graduated from probation to full size ({actor})",
                       {"strategy_id": strategy_id, "bypassed": []})
    _notify(strategy_id, f"Full size: {_label(strategy_id)}",
            "Probation complete: the strategy now trades live at full size.", kind="graduated")
    return status(strategy_id, cfg)


def pause(strategy_id: str, paused: bool, *, actor: str) -> dict[str, Any]:
    rec = get_record(strategy_id)
    pool = _mod("forven.shared_pool").pool_active()
    allowed={rules.STATE_ACTIVE,rules.STATE_PAUSED}
    if pool:
        allowed.add(rules.STATE_GRADUATED)
    if not rec or rec["state"] not in allowed:
        raise ProbationError(f"{strategy_id} has no active admission")
    state = rules.STATE_PAUSED if paused else rules.STATE_ACTIVE
    if pool and not paused and (_mod("forven.paper_policy").get_first_live_trial(strategy_id) or {}).get("state")=="verified":
        state=rules.STATE_GRADUATED
    _save(strategy_id, expected=rec, state=state, history_event={"event": "paused" if paused else "resumed", "actor": actor})
    _db().log_activity("info", "probation", f"{strategy_id} probation entries {'paused' if paused else 'resumed'} by {actor}",
                       {"strategy_id": strategy_id})
    return status(strategy_id)


def demote(
    strategy_id: str, *, actor: str, reason: str, triggers: list[dict] | None = None, strike: bool = True,
) -> dict[str, Any]:
    """Send a probation (or graduated) strategy back to paper.

    No new entries from now; the stage changes once no live position is open
    (an open position keeps its exchange stop and runs to its own exit).
    ``strike=False`` is a move that isn't the strategy's fault (its coin is too
    thin to trade live): it doesn't count toward archiving or start the
    re-entry cooldown.
    """
    rec = get_record(strategy_id)
    row = _strategy_row(strategy_id)
    if row is None:
        raise ProbationError(f"Strategy {strategy_id} not found")
    if _stage(row) != "live_graduated":
        raise ProbationError(f"{strategy_id} is not live")
    if rec and rec["state"] == rules.STATE_DEMOTING:
        # Repeated manual and liquidity requests must not rewrite whether
        # this is a performance strike while the original exit is pending.
        _finish_demotion(strategy_id)
        return status(strategy_id)
    _save(strategy_id, expected=rec, state=rules.STATE_DEMOTING, status_reason=reason,
          history_event={"event": "demotion_started", "actor": actor, "reason": reason,
                         "triggers": [t.get("key") for t in triggers or []], "strike": bool(strike)})
    _db().log_activity("warning", "probation", f"{strategy_id} demotion to paper started ({actor}): {reason}",
                       {"strategy_id": strategy_id, "triggers": triggers or []})
    _notify(strategy_id, f"Demoting to paper: {_label(strategy_id)}",
            f"{reason}. No new live entries; it moves to paper once any open position closes.",
            severity="warn", kind="demoting")
    _finish_demotion(strategy_id)
    return status(strategy_id)


def _archive_due(rec: dict, k: dict) -> str | None:
    """Only a newly recorded strike can schedule an archive, for a single paper stay."""
    event = (rec.get("history") or [{}])[-1]
    limit = int(k["archive_after_demotions"])
    if (rec["state"] == rules.STATE_DEMOTED and limit and int(rec["demotion_count"]) >= limit
            and isinstance(event, dict) and event.get("demotion_count") == rec["demotion_count"]
            and event.get("event") == "demoted" and event.get("strike") is True):
        return event.get("archive_paper_since")
    return None


def demotion_archive_current(conn: sqlite3.Connection, row: sqlite3.Row, revision: str | None) -> bool:
    """Recheck the applicable strike, paper stay and operator limit inside the lifecycle writer."""
    rec = _row_to_record(conn.execute(
        "SELECT * FROM strategy_probation WHERE strategy_id=?", (row["id"],),
    ).fetchone())
    if not rec or not revision or revision != rec["updated_at"] or not row["stage_changed_at"]:
        return False
    stored = conn.execute("SELECT value FROM kv WHERE key='forven:pipeline_thresholds'").fetchone()
    cfg = json.loads(stored[0]) if stored else {}
    return _archive_due(rec, rules.settings(cfg)) == row["stage_changed_at"]


def _archive_demotion(strategy_id: str, rec: dict, since: str) -> bool:
    """A refused transition stays pending. Only a committed archive belongs in history."""
    count = rec["demotion_count"]
    try:
        moved = _mod("forven.brain").transition_stage(
            strategy_id, "archived", reason=f"Demoted from probation {count} times", actor=ACTOR, force=True,
            evidence={"status_reason": f"probation_demoted:{count}", "expected_stage": "paper",
                      "expected_stage_changed_at": since, "demotion_revision": rec["updated_at"]},
        )
    except Exception as exc:  # noqa: BLE001 — preserve the demotion for the next watchdog pass
        log.warning("Archiving %s after %d probation demotions failed: %s", strategy_id, count, exc)
        return False
    if moved.get("to") != "archived" or moved.get("blocked_reason"):
        return False
    _save(strategy_id, expected=rec, history_event={"event": "archived", "demotion_count": count})
    _notify(strategy_id, f"Archived: {_label(strategy_id)}",
            f"Archived after {count} returns to paper.", severity="warn", kind="archived")
    return True


def _finish_demotion(strategy_id: str, cfg: dict | None = None) -> bool:
    """Complete a pending demotion when no live position is open. True when done."""
    rec = get_record(strategy_id)
    if not rec or rec["state"] != rules.STATE_DEMOTING:
        return False
    row = _strategy_row(strategy_id)
    if row is not None and _stage(row) == "live_graduated":
        if open_live_positions(strategy_id):
            return False
        moved = _mod("forven.brain").transition_stage(
            strategy_id, "paper", reason=f"Probation demotion: {rec.get('status_reason') or 'demoted'}",
            actor=ACTOR, force=True, evidence={"expected_stage": "live_graduated",
                                             "expected_stage_changed_at": row["stage_changed_at"]},
        )
        if moved.get("to") != "paper" or moved.get("blocked_reason"):
            log.warning("Probation demotion of %s blocked: %s", strategy_id, moved.get("blocked_reason"))
            return False
        row = _strategy_row(strategy_id)
    if row is None or _stage(row) not in {"paper", "paper_trading"}:
        _save(strategy_id, expected=rec, state=rules.STATE_DEMOTED,
              history_event={"event": "ended_outside_probation", "stage": _stage(row) if row else None})
        return False
    started = next((h for h in reversed(rec.get("history") or []) if h.get("event") == "demotion_started"), {})
    strike = started.get("strike", True) is not False
    count = int(rec.get("demotion_count") or 0) + (1 if strike else 0)
    event = {"event": "demoted", "reason": rec.get("status_reason"), "demotion_count": count, "strike": strike}
    limit = int(knobs(cfg)["archive_after_demotions"])
    if strike and limit and count >= limit:
        event["archive_paper_since"] = row["stage_changed_at"]
    revision = _save(strategy_id, expected=rec, state=rules.STATE_DEMOTED, demotion_count=count,
                     last_demoted_at=_iso() if strike else rec.get("last_demoted_at"), history_event=event)
    pending = event.get("archive_paper_since")
    if pending:
        demoted = {**rec, "state": rules.STATE_DEMOTED, "updated_at": revision, "demotion_count": count}
        if _archive_demotion(strategy_id, demoted, pending):
            return True
    _notify(strategy_id, f"Back in paper: {_label(strategy_id)}",
            f"Returned from live trading: {rec.get('status_reason') or 'demoted'}."
            + (" Archive pending. Check positions and approvals." if pending else ""),
            severity="warn", kind="demoted")
    return True


# --- status for the screens ----------------------------------------------------


def status(strategy_id: str, cfg: dict | None = None) -> dict[str, Any]:
    cfg = cfg if cfg is not None else config()
    k = rules.settings(cfg)
    row = _strategy_row(strategy_id)
    if row is None:
        raise ProbationError(f"Strategy {strategy_id} not found")
    stage = _stage(row)
    rec = get_record(strategy_id)
    from forven import shared_pool

    shared_pool_on = shared_pool.pool_active()
    out: dict[str, Any] = {
        "strategy_id": strategy_id,
        "stage": stage,
        "record": rec,
        "shared_pool_active": shared_pool_on,
        "in_probation": bool(not shared_pool_on and rec and rec["in_probation"] and stage == "live_graduated"),
        "automation": get_automation(),
        "ladder": {
            "start_size_pct": k["start_size_pct"], "step_trades": k["step_trades"],
            "step_size_pct": k["step_size_pct"], "graduate_trades": k["graduate_trades"],
        },
        "skips": _db().kv_get(f"{SKIPS_KV_PREFIX}{strategy_id}", []) or [],
    }
    if shared_pool_on:
        from forven import paper_policy

        # Keep the durable admission and pause state. The historic ladder
        # percentage is not a current allocation under the shared pool.
        if rec:
            out["record"] = {**rec, "in_probation": False, "size_pct": None, "size_locked": False}
        out["first_live_trial"] = paper_policy.get_first_live_trial(strategy_id)
        out["normal_size_exception"] = paper_policy.active_normal_size_exception(strategy_id)
        out["paper_policy"] = paper_policy.get_paper_policy()
        if stage == "live_graduated":
            with _db().get_db() as rconn:
                closed_live = _mod("forven.portfolio.pool_access").cycles(rconn,strategy_id)
            out["r_metrics"] = paper_policy.evaluate_r_cycle_metrics(closed_live, policy=out["paper_policy"])
    if stage == "live_graduated":
        out["entry_block"] = blocks_new_entries(strategy_id)
    if rec and stage == "live_graduated" and rec["state"] in rules.IN_PROBATION | {rules.STATE_GRADUATED}:
        record = live_record(strategy_id, rec, cfg)
        out["live"] = record
        out["open_positions"] = open_live_positions(strategy_id)
        if shared_pool_on:
            out["next_step"]=None
            return out
        out["next_step"] = rules.next_step(record["live_trades"], k) if rec["in_probation"] else None
        out["ladder_size_pct"] = rules.ladder_size_pct(record["live_trades"], k)
        if rec["in_probation"]:
            out["graduation"] = graduation_check(strategy_id, rec, cfg, record)
            block = _home_hold(strategy_id) or _size_increase_block(record, out["entry_block"], k)
            if not block and _earned_size(record, k) > rec["size_pct"]:
                block = _allocation_block(strategy_id, _earned_size(record, k))
            out["size_increase_block"] = block
            out["max_size_pct"] = rec["size_pct"] if block else _earned_size(record, k)
    elif stage in {"paper", "paper_trading"}:
        out["entry"] = entry_check(strategy_id, cfg)
    return out


def _verdict(rec: dict, record: dict, cfg: dict, k: dict, *, home_hold: str | None = None) -> dict[str, Any]:
    """What a probation row asks of the operator, for the live desk's colours.

    ``failed``: a demotion trigger is hit, or it finished its probation trades
    at a loss, so taking it back to paper is recommended (automatic demotion
    acts on a trigger at the next hourly check when on).
    ``ready``: every graduation check passes and it waits for GO LIVE.
    ``step``: it has earned the next size step and automatic steps are off.
    ``unmeasured``: the approved reference cannot support an increase.
    """
    triggers = record.get("triggers") or []
    if record.get("error"):
        return {"verdict": None, "verdict_detail": None}
    if triggers or rec.get("state") == rules.STATE_DEMOTING:
        detail = "; ".join(str(t.get("label") or t.get("key")) for t in triggers) or "being taken back to paper"
        return {"verdict": "failed", "verdict_detail": detail}
    if rec.get("state") != rules.STATE_ACTIVE:
        return {"verdict": None, "verdict_detail": None}
    trades = int(record.get("live_trades") or 0)
    if record.get("unresolved_trades"):
        return {"verdict": "unmeasured", "verdict_detail": "Reconcile unresolved live returns before increasing size."}
    if record.get("limits_unmeasured"):
        return {"verdict": "unmeasured", "verdict_detail": (
            "Restore the approved backtest trades or review the live execution settings. "
            "A different backtest can only support loss monitoring."
        )}
    if trades >= int(k["graduate_trades"]):
        try:
            report = graduation_check(rec["strategy_id"], rec, cfg, record)
        except Exception:  # noqa: BLE001 - a colour must never break the overview
            return {"verdict": None, "verdict_detail": None}
        if report["eligible"]:
            return {"verdict": "ready", "verdict_detail": "Ready for full size: graduate it on its page (type GO LIVE)"}
        if any(c["key"] == "live_result" for c in report["failing"]):
            return {"verdict": "failed", "verdict_detail": next(
                c["detail"] for c in report["failing"] if c["key"] == "live_result"
            )}
        return {"verdict": None, "verdict_detail": "; ".join(f"{c['label']}: {c['detail']}" for c in report["failing"])}
    ladder = rules.ladder_size_pct(trades, k)
    if not get_automation()["auto_entry"] and not rec.get("size_locked") and ladder < 100.0 and ladder > float(rec.get("size_pct") or 0):
        if reason := home_hold or _live_profit_block(record) or _allocation_block(rec["strategy_id"], ladder):
            return {"verdict": None, "verdict_detail": reason}
        return {"verdict": "step", "verdict_detail": f"Earned {ladder:g}% size: raise it on its page"}
    return {"verdict": None, "verdict_detail": None}


def overview(cfg: dict | None = None) -> dict[str, Any]:
    """Every strategy in probation (with its live record) and the ready list."""
    cfg = cfg if cfg is not None else config()
    k = rules.settings(cfg)
    from forven import paper_policy, shared_pool

    pool_on = shared_pool.pool_active()
    rows = []
    for rec in ([] if pool_on else list_records(rules.IN_PROBATION)):
        row = _strategy_row(rec["strategy_id"])
        if row is None or _stage(row) != "live_graduated":
            continue
        try:
            record = live_record(rec["strategy_id"], rec, cfg)
        except Exception as exc:  # noqa: BLE001 — one unreadable record must not hide the rest
            record = {"error": str(exc), "live_trades": 0, "live_return_pct": None, "triggers": []}
        rows.append({
            "strategy_id": rec["strategy_id"],
            "display_id": row["display_id"] or rec["strategy_id"],
            "name": row["display_name"] if "display_name" in row.keys() and row["display_name"] else row["name"],
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "state": rec["state"],
            "size_pct": rec["size_pct"],
            "size_locked": rec["size_locked"],
            "entered_at": rec["entered_at"],
            "live_trades": record.get("live_trades", 0),
            "live_return_pct": record.get("live_return_pct"),
            "closed_trades": record.get("closed_trades"),
            "unresolved_trades": record.get("unresolved_trades"),
            "triggers": record.get("triggers", []),
            "next_step": rules.next_step(int(record.get("live_trades") or 0), k),
            **_verdict(rec, record, cfg, k, home_hold=_home_hold(rec["strategy_id"])),
        })
    return {
        "shared_pool_active": pool_on,
        "paper_policy": paper_policy.get_paper_policy() if pool_on else None,
        "first_live_trials": paper_policy.list_first_live_trials() if pool_on else {},
        "strategies": rows,
        "ladder": {"start_size_pct": k["start_size_pct"], "step_trades": k["step_trades"],
                   "step_size_pct": k["step_size_pct"], "graduate_trades": k["graduate_trades"]},
        "max_strategies": k["max_strategies"],
        "automation": get_automation(),
        "ready": ready_cache(),
    }


def _ready_rules(k: dict, cfg: dict | None = None) -> str:
    """Include live thresholds as well as probation knobs in the ready-list fingerprint."""
    if cfg is None:
        stored = _db().kv_get("forven:pipeline_thresholds", None)
        cfg = _mod("forven.policy")._normalize_pipeline_config(stored)
    inputs = _admission_inputs(cfg, k, {})
    settings = _db().kv_get("forven:settings", {})
    if _mod("forven.shared_pool").pool_active(settings):
        inputs["shared_policy"]=_mod("forven.paper_policy").get_paper_policy()["version_id"]
    if isinstance(settings, dict):
        inputs["liquidity"] = {key: settings.get(key) for key in (
            "live_min_daily_volume_usd", "live_liquidity_guard_enabled", "hyperliquid_testnet",
        )}
        engine = settings.get("data_engine_settings")
        inputs["source_reconciliation"] = engine.get("source_reconciliation") if isinstance(engine, dict) else None
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()


def _ready_current(cached: dict | None, k: dict, cfg: dict | None = None) -> bool:
    if not isinstance(cached, dict):
        return False
    if cached.get("format") != READY_FORMAT or cached.get("rules") != _ready_rules(k, cfg):
        return False
    checked = _parse_ts(cached.get("checked_at"))
    if checked is None:
        return False
    age = (_now() - checked).total_seconds()
    if cached.get("volume_pending"):
        # A transitory feed outage must not suppress a recovery for two hours.
        return 0 <= age < _mod("forven.live_liquidity").VOLUME_RETRY_SECONDS
    return 0 <= age <= READY_MAX_AGE_SECONDS


def _recheck_ready(entry: dict) -> dict:
    """Recheck only positive shared-pool results before display or notification.

    A cached verdict may outlive its balance, market precision, exception,
    or paper evidence. Local checks here never refresh metadata or submit work.
    """
    if not (entry.get("eligible") and entry.get("shared_pool_active")):
        return entry
    access = _mod("forven.portfolio.pool_access")
    sid = entry["strategy_id"]
    try:
        with _db().kv_read_scope() as conn:
            quote = access.offer(conn, sid)
            size, _ = access.authorize(conn, sid, quote)
            if quote["terms"] != entry.get("terms") or _allocation_block(sid, size, conn=conn):
                raise ValueError("Account or trial size changed. Review the current offer.")
            version = _current_review_version(_strategy_row(sid), conn=conn, preview_pace=float(entry["accepted_pace"]))
            if not version or version != entry.get("version") or _mod("forven.portfolio.ownership").incumbent_hold():
                raise ValueError("Paper evidence or execution approval changed. Review eligibility.")
    except Exception as exc:  # noqa: BLE001 — a stale positive cannot be advertised as ready
        code = "market_lot_unavailable" if isinstance(exc, access.LotUnavailable) else "stale_validation"
        failure = _check("pool_fit", "First live check", None, str(exc), code=code)
        return {**entry, "eligible": False, "failing": [failure], "pool_basis": None}
    return entry


def current_ready_entries() -> list[dict[str, Any]]:
    """Watchdog evidence for read-only reports. A miss does not rebuild the whole fleet."""
    cached = _db().kv_get(READY_KV_KEY, None)
    cfg = config()
    if not _ready_current(cached, knobs(cfg), cfg):
        return []
    return [_recheck_ready(entry) for entry in cached.get("strategies") or []]


def ready_cache() -> dict[str, Any]:
    """The last entry checks of every paper strategy.

    The hourly watchdog writes it. A list from older code, other knobs, or more
    than two hours ago is recomputed here (checks only: nothing is started and
    nobody is notified; the watchdog does both on its next run).
    """
    cached = _db().kv_get(READY_KV_KEY, None)
    try:
        cfg = config()
        k = rules.settings(cfg)
        if _ready_current(cached, k, cfg):
            return {**cached, "strategies": [_recheck_ready(entry) for entry in cached.get("strategies") or []]}
        if _mod("forven.shared_pool").pool_active():
            return {"checked_at":None,"strategies":[],"error":"Waiting for current paper checks"}
        fresh = _ready_payload(_ready_entries(cfg), k, cfg=cfg, notified=(cached or {}).get("notified"))
        _db().kv_set(READY_KV_KEY, fresh)
        return fresh
    except Exception as exc:  # noqa: BLE001 — never offer a stale authorization
        log.warning("Probation ready list could not be recomputed: %s", exc)
        return {"checked_at": None, "strategies": [], "error": "Eligibility unavailable"}


def stage_badges(strategy_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """{strategy_id: {state, size_pct}} for strategies in probation: the lists' badge.

    In shared-capital pool mode, adopted/graduated strategies already trade at 100%
    pool size (no 25% probation ladder), so only paused/demoting strategies or
    current first-live confirmation trials carry a badge.
    """
    out = {}
    try:
        pool_on = _mod("forven.shared_pool").pool_active()
        recs = [
            rec for rec in list_records(rules.IN_PROBATION)
            if strategy_ids is None or rec["strategy_id"] in strategy_ids
        ]
        labels: dict[str, tuple[str, str | None]] = {}
        if pool_on and recs:
            pool_access = _mod("forven.portfolio.pool_access")
            pool_probation_badge = _mod("forven.pipeline_activity").pool_probation_badge
            with _db().get_db() as conn:
                labels = pool_access.reporting_stages(conn, {r["strategy_id"] for r in recs}) or {}
        for rec in recs:
            sid = rec["strategy_id"]
            if pool_on:
                if badge := pool_probation_badge(rec["state"], labels.get(sid)):
                    out[sid] = badge
                continue
            out[sid] = {"state": rec["state"], "size_pct": rec["size_pct"]}
    except Exception as exc:  # noqa: BLE001 — a list without badges still renders
        log.debug("Probation badges unavailable: %s", exc)
    return out


# --- the watchdog ----------------------------------------------------------------


def tick(cfg: dict | None = None) -> dict[str, Any]:
    """Hourly: finish pending demotions, demote on triggers, step sizes, graduate, admit.

    What it does on its own follows the automation switches; with everything
    off it only finishes demotions an operator started and refreshes the ready list.
    """
    out = check_live_records(cfg)
    refresh_paper_candidates(out, cfg)
    return out


def check_live_records(cfg: dict | None = None) -> dict[str, Any]:
    """Run the active book checks independently of the slower paper review."""
    cfg = cfg if cfg is not None else config()
    k = rules.settings(cfg)
    auto = get_automation()
    out: dict[str, Any] = {"demoted": [], "demoting": [], "stepped": [], "graduated": [], "started": [], "ready": []}
    try:
        _watch_full_live()
    except Exception as exc:  # noqa: BLE001
        log.warning("Probation could not audit live authorizations: %s", exc)
    for rec in list_records():
        sid = rec["strategy_id"]
        try:
            _tick_one(sid, rec, cfg, k, auto, out)
        except Exception as exc:  # noqa: BLE001 — one strategy's failure never stops the rest
            log.warning("Probation tick failed for %s: %s", sid, exc)
    return out


def refresh_paper_candidates(out: dict[str, Any], cfg: dict | None = None) -> None:
    """Only one scheduler or manual sweep may submit research work at a time."""
    lock = _mod("forven.service_lock").ServiceLock(_db().FORVEN_HOME / "probation-ready.lock")
    if not lock.try_acquire():
        raise ProbationError("A paper readiness review is already running")
    try:
        cfg = cfg if cfg is not None else config()
        _refresh_ready(cfg, rules.settings(cfg), get_automation(), out)
    finally:
        lock.release()


def _watch_full_live() -> None:
    """Report orphaned records without creating an implicit full-size approval."""
    with _db().get_db() as conn:
        rows = conn.execute(
            "SELECT s.id FROM strategies s LEFT JOIN strategy_probation p ON p.strategy_id=s.id "
            "WHERE s.stage IN ('live_graduated','deployed','live') AND "
            "(p.state IS NULL OR p.entered_by='full_live' OR p.state='demoted')"
        ).fetchall()
    for row in rows:
        if blocks_new_entries(row["id"]):
            log.warning("New entries blocked for %s pending live authorization review", row["id"])


def _tick_one(sid: str, rec: dict, cfg: dict, k: dict, auto: dict, out: dict) -> None:
    state = rec["state"]
    if state == rules.STATE_DEMOTING:
        if _finish_demotion(sid, cfg):
            out["demoted"].append(sid)
        return
    if since := _archive_due(rec, k):
        row = _strategy_row(sid)
        if row and _stage(row) in {"paper", "paper_trading"} and row["stage_changed_at"] == since:
            _archive_demotion(sid, rec, since)
        return
    if state not in rules.IN_PROBATION | {rules.STATE_GRADUATED}:
        return
    row = _strategy_row(sid)
    if row is None or _stage(row) != "live_graduated":
        # Moved out of live by something else (an operator demotion, an archive):
        # the probation is over without counting as a probation demotion.
        _save(sid, state=rules.STATE_DEMOTED, status_reason=f"left live ({_stage(row) if row else 'deleted'})",
              history_event={"event": "ended_outside_probation", "stage": _stage(row) if row else None})
        return
    pool = _mod("forven.shared_pool").pool_active()
    if not pool and state in {rules.STATE_ACTIVE, rules.STATE_GRADUATED} and blocks_new_entries(sid):
        return
    record = live_record(sid, rec, cfg)
    rec["updated_at"] = _save(sid, expected=rec, last_check={
        "at": _iso(), "live_trades": record["live_trades"],
        "prior_live_trades": record.get("prior_live_trades", 0),
        "closed_trades": record.get("closed_trades", 0),
        "cost_reviews_pending": record.get("cost_reviews_pending", 0),
        "live_return_pct": record["live_return_pct"], "triggers": record["triggers"],
    })
    if record["triggers"]:
        reason = "; ".join(t["label"] for t in record["triggers"])
        if state == rules.STATE_GRADUATED and not pool:
            if auto["auto_demote"]:
                # Full live drops to probation first, not straight to paper.
                size = float(k["start_size_pct"])
                _save(sid, state=rules.STATE_ACTIVE, size_pct=size, size_locked=False, entered_at=_iso(),
                      status_reason=reason,
                      history_event={"event": "back_to_probation", "reason": reason})
                _notify(sid, f"Back to probation: {_label(sid)}",
                        f"{reason}. Trading at {size:g}% size again.", severity="warn", kind="back_to_probation")
                out["demoting"].append(sid)
            return
        if auto["auto_demote"]:
            demote(sid, actor=ACTOR, reason=reason, triggers=record["triggers"])
            out["demoting"].append(sid)
        return
    if pool:
        if state==rules.STATE_ACTIVE and _mod("forven.portfolio.pool_access").settle(sid):
            out["graduated"].append(sid)
        return
    if (state != rules.STATE_ACTIVE or rec["size_locked"]
            or _size_increase_block(record, None, k) or _home_hold(sid)):
        return
    ladder = rules.ladder_size_pct(record["live_trades"], k)
    if ladder >= 100.0:
        report = graduation_check(sid, rec, cfg, record)
        if report["eligible"] and auto["auto_graduate"] and automation_enabled("auto_graduate"):
            graduate(sid, actor=ACTOR, cfg=cfg)
            out["graduated"].append(sid)
            return
        elif report["eligible"] and not any(h.get("event") == "graduation_ready" for h in rec["history"][-5:]):
            rec["updated_at"] = _save(sid, expected=rec, history_event={"event": "graduation_ready"})
            _notify(sid, f"Ready for full size: {_label(sid)}",
                    f"{record['live_trades']} live trades inside its backtest's range. Graduate it on its page.",
                    kind="graduation_ready")
        ladder = float(k["step_size_pct"])
    if (auto["auto_entry"] and 100.0 > ladder > float(rec["size_pct"])
            and automation_enabled("auto_entry")):
        _save(sid, expected=rec, evidence_version=record["evidence_version"], automatic=True, size_pct=ladder,
              history_event={"event": "size_step", "actor": ACTOR, "size_pct": ladder})
        _notify(sid, f"Probation size up: {_label(sid)}",
                f"{record['live_trades']} live trades inside its backtest's range: now {ladder:g}% size.",
                kind="size_step")
        out["stepped"].append(sid)


def _ready_entries(cfg: dict, *, holdout_submits: int = 0) -> list[dict[str, Any]]:
    """Entry checks of every paper strategy, as the ready list stores them.

    ``holdout_submits`` is how many held-back tests this pass may start for
    strategies that pass every other check (the watchdog's budget; a read-side
    recompute passes 0 and never starts one).
    """
    with _db().get_db() as conn:
        rows = conn.execute(
            "SELECT id, display_id, name, symbol, timeframe FROM strategies "
            "WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('paper', 'paper_trading') "
            "ORDER BY COALESCE(stage_changed_at, created_at)"
        ).fetchall()
    reports: dict[str, dict[str, Any]] = {}
    for row in rows:
        sid = str(row["id"])
        try:
            # Share just the KV connection within one read-only check. Each
            # query still sees newly committed settings and risk controls.
            with _db().kv_read_scope():
                reports[sid] = entry_check(sid, cfg)
        except Exception as exc:  # noqa: BLE001
            log.debug("Probation entry check failed for %s: %s", sid, exc)

    cap = rules.settings(cfg)["max_strategies"]
    if _mod("forven.shared_pool").pool_active() and not automation_enabled("auto_entry"):
        holdout_submits = 0
    if holdout_submits and cap:
        with _db().kv_read_scope() as conn:
            remaining = max(0, cap - _probation_count(conn))
        ready = sum(bool(report.get("eligible")) for report in reports.values())
        holdout_submits = min(holdout_submits, max(0, remaining - ready))

    # Held-back tests are scarce (a few per strategy family per quarter), so
    # spend them on the strongest paper records first, not the oldest.
    if holdout_submits > 0:
        waiting = [
            sid for sid, report in reports.items()
            if ([c["key"] for c in report["failing"]] == ["held_back"] and _holdout_missing(sid))
            or (report.get("review_window")=="ready" and all(c["key"] in {"paper_breakeven","held_back"} for c in report["failing"]))
        ]
        waiting.sort(key=lambda sid: -(reports[sid].get("paper_return_pct") or 0.0))
        for sid in waiting:
            if holdout_submits <= 0:
                break
            try:
                report = entry_check(sid, cfg, submit_holdout_when_clear=True)
            except Exception as exc:  # noqa: BLE001
                log.debug("Probation entry check failed for %s: %s", sid, exc)
                continue
            reports[sid] = report
            if report.get("holdout_submitted"):
                holdout_submits -= 1
                log.info("Probation: started the held-back test for %s (every other check passes)", sid)

        # Same pass, same order: strategies whose backtest trades file is gone
        # get their backtest re-run, so they stop failing a check no wait fixes.
        best_first = sorted(reports, key=lambda sid: -(reports[sid].get("paper_return_pct") or 0.0))
        try:
            rebuilt = rebuild_missing_backtests(reports, order=best_first)
        except Exception as exc:  # noqa: BLE001
            log.warning("Probation: backtest rebuilds skipped: %s", exc)
            rebuilt = []
        for sid in rebuilt:
            try:
                reports[sid] = entry_check(sid, cfg)
            except Exception as exc:  # noqa: BLE001
                log.debug("Probation entry check failed for %s: %s", sid, exc)

    entries: list[dict[str, Any]] = []
    for row in rows:
        sid = str(row["id"])
        report = reports.get(sid)
        if report is None:
            continue
        entries.append({
            "strategy_id": sid,
            "display_id": row["display_id"] or sid,
            "name": row["name"],
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "eligible": report["eligible"],
            "shared_pool_active": report.get("shared_pool_active", False),
            "version": report.get("version"),
            "terms": (report.get("trial_offer") or {}).get("terms"),
            "evidence": report.get("evidence"),
            "accepted_pace": report.get("accepted_pace"),
            "pool_basis": report.get("pool_basis"),
            "deflated_sharpe": report.get("deflated_sharpe"),
            "coin_volume": report.get("coin_volume"),
            "failing": report["failing"],
            "confirmation": report["confirmation"],
            "last_matched_at": report.get("last_matched_at"),
            "unresolved_trades": report.get("unresolved_trades"),
            "home_coin": report.get("home_coin"),
            "paper_return_pct": report.get("paper_return_pct"),
            "need_trades": report.get("need_trades"),
            "need_days": report.get("need_days"),
            "slow": report["slow"],
            "paper_days": report["paper_days"],
            "checked_at": _iso(),
        })
    return entries


def _ready_payload(
    entries: list[dict], k: dict, *, notified: object = None, cfg: dict | None = None,
) -> dict[str, Any]:
    entries.sort(key=lambda e: (not e["eligible"], len(e["failing"])))
    return {
        "checked_at": _iso(),
        "format": READY_FORMAT,
        "rules": _ready_rules(k, cfg),
        "volume_pending": any(check.get("code") == "market_volume_unavailable"
                              for entry in entries for check in entry["failing"]),
        # Strategies already told they are ready, so a recompute on read never
        # swallows the watchdog's "ready" notification.
        "notified": sorted({str(x) for x in notified}) if isinstance(notified, list) else [],
        "strategies": entries,
    }


def _refresh_ready(cfg: dict, k: dict, auto: dict, out: dict) -> None:
    previous = _db().kv_get(READY_KV_KEY, None) or {}
    if "notified" in previous:
        notified = {str(x) for x in previous.get("notified") or []}
    else:  # a list from before the notified set: who was eligible then was told
        notified = {str(s["strategy_id"]) for s in previous.get("strategies") or [] if s.get("eligible")}
    ready: list[dict[str, Any]] = []
    for entry in _ready_entries(cfg, holdout_submits=HOLDOUT_SUBMITS_PER_TICK):
        entry = _recheck_ready(entry)
        sid = entry["strategy_id"]
        try:
            _mod("forven.shadow_policy").freeze(entry, cfg)
        except Exception:
            log.warning("Shadow observation unavailable for %s", sid, exc_info=True)
        if entry["eligible"] and auto["auto_entry"] and automation_enabled("auto_entry"):
            try:
                start(sid, actor=ACTOR, cfg=cfg)
                out["started"].append(sid)
                continue
            except ProbationError as exc:
                entry["eligible"] = False
                entry["failing"].append({"key": "start", "label": "Start refused", "detail": str(exc)})
        if entry["eligible"]:
            out["ready"].append(sid)
            if sid not in notified:
                if _mod("forven.shared_pool").pool_active():
                    _notify(sid, f"Ready for first live check: {_label(sid)}",
                            "Review the paper evidence and starting size on the strategy page.", kind="ready")
                else:
                    _notify(sid, f"Ready for probation: {_label(sid)}",
                            "Its paper trades match its backtest. Start probation on its page or on the Live trades page.",
                            kind="ready")
        ready.append(entry)
    # Remember who was told while still ready; one that drops out is told again
    # when it becomes ready again.
    still = sorted(e["strategy_id"] for e in ready if e["eligible"])
    _db().kv_set(READY_KV_KEY, _ready_payload(ready, k, cfg=cfg, notified=still))


def review_pending_costs(*, max_strategies: int = 50, notify: Any = None) -> dict[str, Any]:
    """Run the read-only netted-cost verification sweep via the lazy probation_costs boundary."""
    return _mod("forven.probation_costs").review_all_pending(max_strategies=max_strategies, notify=notify)
