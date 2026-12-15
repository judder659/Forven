"""Page the history grid before transferring records to the browser."""
import json

from fastapi import HTTPException

from forven import api_core as core
from forven.backtest_api import BacktestVerdict, _history_percent, _stored_profit_factor, _summarize_rows
from forven.engine_provenance import BACKTEST_ENGINE_VERSION

# Legacy sources already expose normalized summaries. Project their fields
# alongside SQLite rows, retaining the local version of any duplicate ID.
# In local mode omit the UNION so SQLite can flatten the CTEs, skip unused
# JSON columns and sort IDs without copying each run's full config and metrics.
_LOCAL = """
WITH source AS (
    SELECT result_id AS id, strategy_id, symbol, timeframe, result_type, created_at,
           CASE WHEN json_valid(config_json) THEN config_json ELSE '{}' END AS c,
           CASE WHEN json_valid(metrics_json) THEN metrics_json ELSE history_legacy_json(metrics_json) END AS m
    FROM backtest_results
    WHERE coalesce(deleted_at, '') = '' AND result_id <> ''
      AND result_id NOT IN (SELECT result_id FROM backtest_result_trash)
"""
_PEERS = """
    UNION ALL
    SELECT json_extract(value,'$.id'), json_extract(value,'$.strategy_id'),
           json_extract(value,'$.symbol'), json_extract(value,'$.timeframe'),
           json_extract(value,'$.result_type'), json_extract(value,'$.created_at'), value, value
    FROM json_each(:extra)
    WHERE NOT EXISTS (SELECT 1 FROM backtest_results b WHERE b.result_id = json_extract(value,'$.id'))
      AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id = json_extract(value,'$.id'))
"""
_INVENTORY = """
), inventory AS (
    SELECT *, upper(coalesce(nullif(symbol,''),json_extract(c,'$.symbol'),json_extract(c,'$.asset'),'')) AS asset,
           lower(coalesce(nullif(result_type,''),'backtest')) AS kind,
           coalesce(nullif(timeframe,''),json_extract(c,'$.timeframe'),'1h') AS tf,
           coalesce(json_extract(c,'$.strategy_name'), json_extract(c,'$.strategy'),
                    strategy_id, json_extract(c,'$.strategy_id'), 'unknown') AS name
    FROM source
)
"""


def _metric(*keys: str) -> str:
    # json_extract maps true and false to integers. Keep invalid observations
    # missing, just as the display parser does, and only use absent keys' aliases.
    expression = "NULL"
    for key in reversed(keys):
        field = f"json_extract(m,'$.{key}')"
        expression = (
            f"CASE WHEN nullif({field}, '') IS NULL THEN {expression} "
            f"WHEN json_type(m,'$.{key}') IN ('integer','real','text') THEN history_number({field}) END"
        )
    return expression


def _percent(*keys: str) -> str:
    return f"history_percent({_metric(*keys)}, json_extract(m,'$.scored_window'))"


_RATE = _metric("win_rate")
_SORT = {
    "created": "julianday(created_at)", "strategy": "name COLLATE NOCASE",
    "symbol": "asset", "timeframe": "tf COLLATE NOCASE", "type": "kind",
    "return": _percent("total_return_pct", "total_return"),
    "cagr": "CASE WHEN json_type(m,'$.annualized_return_reliable') = 'false' THEN NULL ELSE "
            + _percent("annualized_return_pct", "evaluation_annualized_return_pct") + " END",
    "sharpe": _metric("sharpe", "sharpe_ratio"),
    "drawdown": _percent("max_drawdown_pct", "max_drawdown"),
    "win_rate": f"CASE WHEN abs({_RATE}) <= 1 THEN {_RATE} * 100 ELSE {_RATE} END",
    "trades": _metric("total_trades", "trades"),
    "profit_factor": "CASE WHEN json_type(m,'$.profit_factor_is_infinite') = 'true' OR "
                     "coalesce(nullif(json_extract(m,'$.profit_factor'),''),json_extract(m,'$.pf')) = 1e999 "
                     "THEN 1e999 ELSE "
                     + _metric("profit_factor", "pf") + " END",
    "months": _metric("backtest_months", "evaluation_backtest_months"),
}


# Project the same four measurements used by the displayed verdict. Passing
# only these scalars also avoids reparsing every metrics blob in Python.
_SEARCH = f"""
instr(lower(id || ' ' || coalesce(json_extract(c,'$.job_id'),json_extract(m,'$.job_id'),'sqlite:'||id)
    || ' ' || name || ' ' || coalesce(strategy_id,json_extract(c,'$.strategy_id'),'')
    || ' ' || coalesce(json_extract(c,'$.lifecycle_strategy_id'),json_extract(c,'$.lifecycle_id'),'')
    || ' ' || asset || ' ' || tf || ' ' || kind || ' '
    || coalesce(nullif(trim(json_extract(m,'$.verdict')),''), nullif(trim(json_extract(m,'$.wfa_verdict')),''),
                CASE WHEN :check_verdict THEN history_verdict(
                    {_SORT["trades"]}, {_SORT["sharpe"]}, {_SORT["profit_factor"]}, {_SORT["drawdown"]}
                ) ELSE '' END)
    || ' ' || coalesce(json_extract(c,'$.description'),'')), :search) > 0
"""


def _legacy_json(value: str | None) -> str:
    """Only parse non-standard JSON in Python. Legacy Infinity must not hide all other metrics."""
    try:
        raw = json.loads(value or "{}")
        if not isinstance(raw, dict):
            return "{}"
        if _stored_profit_factor(raw)[1]:
            raw["profit_factor_is_infinite"] = True
        return json.dumps(core.json_safe_payload(raw), allow_nan=False)
    except (TypeError, ValueError, RecursionError, OverflowError):
        return "{}"


def _verdict(trades: float | None, sharpe: float | None, pf: float | None, drawdown: float | None) -> str:
    return core.calculate_backtest_verdict({
        "total_trades": trades or 0, "sharpe": sharpe, "profit_factor": pf, "max_drawdown": drawdown,
    })


def history_page(search: str, symbol: str, kind: str, sort: str, direction: str,
                 offset: int, limit: int) -> dict:
    if sort not in _SORT or direction not in ("asc", "desc"):
        raise HTTPException(422, "Invalid history sort")
    limit = min(200, max(1, limit))
    offset = min(max(0, offset), 2**63 - 1)
    with core.get_db() as conn:
        core._backtest_trash_table(conn)
        conn.create_function("history_legacy_json", 1, _legacy_json, deterministic=True)
        local = conn.execute(_LOCAL + ") SELECT 1 FROM source LIMIT 1").fetchone()

    # Keep the legacy Chroma fallback off the normal SQLite path.
    legacy = [] if local else core.get_backtest_results(limit=2**31-1, remote_skip=True)
    remote = core._fetch_remote_backtest_summaries(limit=5000)
    if core._is_remote_configured() and not remote and not core._is_remote_backtest_results_available():
        raise HTTPException(503, "Remote backtest history is unavailable")
    extra = {row["id"]: row for row in remote + legacy if row.get("id")}
    source = _LOCAL + (_PEERS if extra else "") + _INVENTORY
    params = {"extra": json.dumps(core.json_safe_payload(list(extra.values()))),
              "symbol": symbol, "kind": kind, "search": search.strip().lower(),
              "limit": limit, "offset": offset}
    filters = ["1"]
    if symbol:
        filters.append("asset = :symbol")
    if kind:
        filters.append("kind = :kind")
    if term := params["search"]:
        # Explicit verdicts are always searched. Compute a fallback only when
        # it could appear in the query, including phrases spanning two fields.
        params["check_verdict"] = " " in term or any(term in label.lower() for label in BacktestVerdict)
        filters.append(_SEARCH)
    query = source + "SELECT id, count(*) OVER () AS total FROM inventory WHERE " + " AND ".join(filters)
    query += f" ORDER BY {_SORT[sort]} {direction} NULLS LAST, created_at DESC, id DESC LIMIT :limit OFFSET :offset"
    with core.get_db() as conn:
        # Page, count, filters and summaries must describe the same snapshot.
        # Do not hold a transaction while waiting for a remote peer.
        conn.execute("BEGIN")
        conn.create_function("history_legacy_json", 1, _legacy_json, deterministic=True)
        conn.create_function("history_verdict", 4, _verdict, deterministic=True)
        conn.create_function("history_number", 1, core._history_number, deterministic=True)
        conn.create_function("history_percent", 2, _history_percent, deterministic=True)
        facets = conn.execute(source + "SELECT DISTINCT asset, kind FROM inventory", params).fetchall()
        page = conn.execute(query, params).fetchall()
        if not page and offset:
            offset = params["offset"] = 0
            page = conn.execute(query, params).fetchall()
        ids = [row["id"] for row in page]
        rows = conn.execute(
            "SELECT result_id, strategy_id, result_type, symbol, timeframe, start_date, end_date, "
            "metrics_json, config_json, created_at FROM backtest_results "
            "WHERE result_id IN (SELECT value FROM json_each(?)) AND coalesce(deleted_at,'') = ''",
            (json.dumps(ids),),
        ).fetchall()
    extra.update({row["id"]: row for row in _summarize_rows(rows, set(), None, None, limit, history=True)})
    return core.json_safe_payload({
        "current_engine_version": BACKTEST_ENGINE_VERSION,
        "items": [extra[key] for key in ids if key in extra], "offset": offset,
        "total": page[0]["total"] if page else 0, "remote_capped": len(remote) >= 5000,
        "symbols": sorted({row["asset"] for row in facets if row["asset"]}),
        "types": sorted({row["kind"] for row in facets}),
    })
