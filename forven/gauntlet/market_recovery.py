"""Repair a stale injected asset only when the workflow proves the intended market."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from forven.backtest_publication import metrics_for_new_run
from forven.engine_provenance import BACKTEST_ENGINE_VERSION, stamp_engine_version
from forven.gauntlet.definition import WORKFLOW_DEFINITION_VERSION
from forven.strategies.execution_contract import contract_error
from forven.strategies.identity import execution_identity_error
from forven.symbols import normalize_symbol
from forven.transition_evidence import VISIBLE_BASELINE_SQL, is_nonresult_validation_row, result_object

log = logging.getLogger(__name__)


def _candidate(conn: sqlite3.Connection, workflow_id: str) -> dict[str, Any] | None:
    """Bind the exact hold and its evidence. Repeat under the writer lock before changing anything."""
    row = conn.execute(
        """SELECT s.*, w.id workflow_id, w.updated_at workflow_updated, g.id gate_id,
                  g.error_json gate_error, g.updated_at gate_updated
           FROM gauntlet_workflows w JOIN strategies s ON s.id=w.strategy_id
           JOIN gauntlet_steps g ON g.workflow_id=w.id AND g.step_key='paper_promotion_gate'
           WHERE w.id=? AND w.definition_version=? AND w.status='blocked_operator'
             AND w.current_step_key=g.step_key AND g.status='blocked_operator'
             AND s.stage='gauntlet' AND s.status='gauntlet' AND COALESCE(s.owner,'')<>'system'
             AND NOT EXISTS (SELECT 1 FROM gauntlet_workflows newer WHERE newer.strategy_id=s.id
                             AND newer.definition_version>w.definition_version)
             AND NOT EXISTS (SELECT 1 FROM gauntlet_steps st WHERE st.workflow_id=w.id
                             AND st.id<>g.id AND st.status<>'passed')
             AND NOT EXISTS (SELECT 1 FROM gauntlet_events WHERE workflow_id=w.id AND event_type='market_identity_repaired')
             AND NOT EXISTS (SELECT 1 FROM approvals WHERE target_type='strategy' AND target_id=s.id
                             AND status IN ('pending','pending_approval','running'))
             AND NOT EXISTS (SELECT 1 FROM trades WHERE status='OPEN' AND (strategy_id=s.id OR strategy=s.id))
             AND NOT EXISTS (SELECT 1 FROM strategy_probation WHERE strategy_id=s.id AND state<>'demoted')
             AND NOT EXISTS (SELECT 1 FROM backtest_results WHERE strategy_id=s.id AND result_type='holdout')""",
        (workflow_id, WORKFLOW_DEFINITION_VERSION),
    ).fetchone()
    if not row or (result_object(row["gate_error"]) or {}).get("reason_code") != "execution_market_conflict":
        return None
    candidate = dict(row)
    for step in ("quick_screen", "confirmation_backtest"):
        evidence = conn.execute(
            f"""SELECT br.result_id, br.symbol, br.timeframe, br.config_json, br.metrics_json
                FROM gauntlet_steps st JOIN backtest_results br ON br.result_id=st.result_id
                WHERE st.workflow_id=? AND st.step_key=? AND br.strategy_id=? AND {VISIBLE_BASELINE_SQL}""",
            (workflow_id, step, row["id"]),
        ).fetchone()
        if not evidence:
            return None
        candidate[step] = dict(evidence)
    if candidate["quick_screen"]["result_id"] == candidate["confirmation_backtest"]["result_id"]:
        return None
    if row["pinned_backtest_id"]:
        pin = conn.execute(
            f"""SELECT br.symbol, br.timeframe FROM backtest_results br
                WHERE br.result_id=? AND br.strategy_id=? AND {VISIBLE_BASELINE_SQL}""",
            (row["pinned_backtest_id"], row["id"]),
        ).fetchone()
        if (not pin or pin["timeframe"] != row["timeframe"]
                or normalize_symbol(pin["symbol"]).symbol != normalize_symbol(row["symbol"]).symbol):
            return None
    return candidate


def _corrected_params(row: dict[str, Any]) -> dict[str, Any] | None:
    market = normalize_symbol(row["symbol"])
    params = result_object(row["params"])
    if not market.ok or market.repaired or not params or not isinstance(params.get("_asset"), str):
        return None
    old = normalize_symbol(params["_asset"])
    asset = market.symbol.split("/")[0]
    if not old.ok or old.repaired or old.symbol.split("/")[0] == asset:
        return None
    if any(params.get(key) and normalize_symbol(params[key]).symbol != market.symbol for key in ("asset", "symbol")):
        return None
    runtime = row["runtime_type"] or row["type"]
    if not runtime or execution_identity_error(row, runtime):
        return None
    contracts = {}
    for key in ("quick_screen", "confirmation_backtest"):
        evidence = row[key]
        config = result_object(evidence["config_json"])
        metrics = result_object(evidence["metrics_json"])
        if not config or not metrics or is_nonresult_validation_row(metrics, config):
            return None
        contract = config.get("execution_contract")
        version = config.get("engine_version")
        if (not isinstance(contract, dict) or type(version) is not int or not 0 < version <= BACKTEST_ENGINE_VERSION
                or contract.get("engine_version") != version
                or normalize_symbol(evidence["symbol"]).symbol != market.symbol
                or normalize_symbol(config.get("symbol")).symbol != market.symbol
                or contract.get("asset") != asset or contract.get("runtime_type") != runtime):
            return None
        contracts[key] = contract
        if key == "confirmation_backtest" and (evidence["timeframe"] != row["timeframe"]
                                               or contract.get("params") != params or config.get("params") != params):
            return None
    confirmation = contracts["confirmation_backtest"]
    if contracts["quick_screen"].get("execution_identity") != confirmation.get("execution_identity"):
        return None
    corrected = {**params, "_asset": asset}
    # Check every other part of the execution contract, including the registered
    # source digest. The adjusted copy is only a preflight, never saved as proof.
    if contract_error({**row, "params": corrected}, {**confirmation, "engine_version": BACKTEST_ENGINE_VERSION}):
        return None
    return corrected


def repair_market_conflicts(*, limit: int = 50) -> int:
    """Restart research once. A correction never attests to a result or changes a stage."""
    from forven.db import get_db, get_db_immediate
    from forven.gauntlet.engine import _now, _reset_workflow_to_pending
    from forven.gauntlet.settings import build_settings_snapshot
    from forven.gauntlet.store import _insert_event

    with get_db() as conn:
        ids = conn.execute(
            """SELECT workflow_id FROM gauntlet_steps WHERE status='blocked_operator'
               AND step_key='paper_promotion_gate' AND CASE WHEN json_valid(error_json)
               THEN json_extract(error_json,'$.reason_code')='execution_market_conflict' END
               ORDER BY updated_at, id""",
        ).fetchall()
    if not ids:
        return 0
    settings = stamp_engine_version(build_settings_snapshot())
    if not settings["workflow"]["auto_quick_screen_enabled"]:
        return 0
    repaired = 0
    for (wid,) in ids:
        if repaired >= limit:
            break
        try:
            with get_db() as conn:
                row = _candidate(conn, wid)
            if not row:
                continue
            params = _corrected_params(row)
            if not params:
                continue
            with get_db_immediate() as conn:
                if _candidate(conn, wid) != row:
                    continue
                now = _now()
                metrics = metrics_for_new_run({}, result_object(row["metrics"]))
                conn.execute(
                    "UPDATE strategies SET params=?, metrics=?, updated_at=? WHERE id=?",
                    (json.dumps(params, allow_nan=False), json.dumps(metrics), now, row["id"]),
                )
                _reset_workflow_to_pending(conn, wid, now, reason="Revalidate after correcting the market parameter")
                conn.execute(
                    "UPDATE gauntlet_workflows SET settings_snapshot_json=? WHERE id=?",
                    (json.dumps(settings, allow_nan=False), wid),
                )
                _insert_event(
                    conn, workflow_id=wid, step_id=row["gate_id"], event_type="market_identity_repaired",
                    message="Aligned the asset parameter with the saved market and restarted validation.",
                    payload={"previous_asset": json.loads(row["params"])["_asset"], "asset": params["_asset"],
                             "symbol": row["symbol"], "quick_screen": row["quick_screen"]["result_id"],
                             "confirmation": row["confirmation_backtest"]["result_id"]},
                )
            repaired += 1
        except Exception:
            log.exception("Could not repair market identity for workflow %s", wid)
    return repaired
