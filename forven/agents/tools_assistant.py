"""Tools for the unified in-app assistant (page-aware operator chat).

These are READ-grounding tools (so the assistant can answer about portfolio,
pipeline, regime, and any strategy without burning tool round-trips guessing)
plus operator-grade ACTION tools the operator explicitly authorized for
direct (no-confirmation) use:

  * ``assistant_create_strategy`` — creates a strategy from a natural-language
    idea. The operator's idea is written down as an idea record first
    (``source_type='operator_manual'``, honestly attributed) and the strategy
    is linked to it.
  * ``assistant_run_backtest`` — runs a LOCAL backtest for a strategy (same
    engine the deepdive tools use), avoiding the remote HTTP backtest service.
  * ``assistant_enqueue_candidate`` — queue or reuse the scheduler's canonical
    Quick Screen and Gauntlet workflow. No direct transition is requested.

The operator must confirm custom strategy imports, task assignment and
non-live stage changes. Live admission and graduation use separate controls.
"""

import json as _json

from forven.agents.context import _current_agent_id_var  # noqa: F401 (kept for parity/future use)
from forven.agents.tool_registry import register_tool
from forven.db import get_db

# Common, certifiable strategy families surfaced to the model so it picks a real
# runtime type instead of inventing one (which create_strategy rejects).
_COMMON_FAMILIES = (
    "rsi_momentum, macd, stochastic, williams_r, donchian, bollinger, ema_cross, "
    "atr_breakout, adx_dmi, vwap, mean_reversion, supertrend"
)


# ---------------------------------------------------------------------------
# Read / grounding tools
# ---------------------------------------------------------------------------

_PORTFOLIO_SCOPE_NOTE = (
    "account_equity, high_water_mark, drawdown_pct, daily_pnl_pct, daily_halt and "
    "kill_switch_active describe the LIVE exchange account only, and risk_limits are "
    "percentages of that account's equity. Paper strategies and paper bots are "
    "simulations, each on its own notional book: their profit and loss is never part of "
    "the daily-loss or drawdown guard, and their position sizes are not live exposure. "
    "Judge live risk from the positions whose book is 'live'. Use live_capacity for the master wallet. "
    "Price return is the signed price move from entry before leverage, fees and funding. "
    "Distance to stop is the adverse move from the mark in percent, zero or negative at or beyond the stop. "
    "A recorded strategy stop does not confirm a resting exchange order. Null means unavailable."
)


@register_tool(
    name="get_portfolio_status",
    description=(
        "Read the live portfolio snapshot: account equity, high-water mark, "
        "drawdown, daily PnL, the risk limits in force, market regime, kill-switch "
        "state, and open positions by book (live, paper, bot_paper). The account "
        "figures and limits cover the live exchange account only; paper books are "
        "simulations outside the daily-loss and drawdown guards. "
        "Use this to answer 'how are we doing?' / risk questions."
    ),
    input_schema={"type": "object", "properties": {}, "required": []},
    # risk-manager: read-only introspection for the scheduled risk audit.
    permissions={"brain", "role:risk-manager", None},
)
def _tool_get_portfolio_status() -> str:
    from forven.db import get_open_trades
    from forven.portfolio_status import live_trade_marks, portfolio_status_snapshot, position_book

    # Reads the daemon's REAL risk-tick snapshot (KV daemon_state) — the same
    # numbers the kill-switch and daily-loss guard act on. The previous source
    # (KV "status", camelCase fields) was never written by anything, so this
    # tool reported equity=0/HWM=0 forever and risk audits ran blind.
    snapshot = portfolio_status_snapshot()
    open_trades = get_open_trades() or []
    # Live first: with a few hundred paper legs open, a plain newest-first cut
    # of 25 showed the risk audit paper positions only, with nothing to tell
    # them from live exposure. It then reported paper losses as a daily-loss
    # breach the guard had missed.
    by_book: dict[str, int] = {"live": 0, "paper": 0, "bot_paper": 0}
    rows = []
    for trade in open_trades:
        book = position_book(trade)
        by_book[book] += 1
        rows.append((book, trade))
    rows.sort(key=lambda item: 0 if item[0] == "live" else 1)
    listed = [item for item in rows if item[0] == "live"] + [item for item in rows if item[0] != "live"][:25]
    out = {
        "scope": _PORTFOLIO_SCOPE_NOTE,
        "kill_switch_active": snapshot["kill_switch_active"],
        "daily_halt": snapshot["daily_halt"],
        "account_equity": snapshot["account_equity"],
        "equity_available": snapshot["equity_available"],
        "equity_source": snapshot["equity_source"],
        "high_water_mark": snapshot["high_water_mark"],
        "drawdown_pct": snapshot["drawdown_pct"],
        "daily_pnl_pct": snapshot["daily_pnl_pct"],
        "risk_limits": snapshot["risk_limits"],
        "live_capacity": snapshot["live_capacity"],
        "mark_time_unix": snapshot["mark_time_unix"],
        "regime": snapshot["regime"],
        "fear_greed": snapshot["fear_greed"],
        "synced_at": snapshot["synced_at"],
        "daemon_running": snapshot["daemon_running"],
        "open_position_count": len(open_trades),
        "open_positions_by_book": by_book,
        "open_positions": [
            {
                "book": book,
                "trade_id": t.get("id"),
                **(live_trade_marks(t, snapshot["prices"]) if book == "live" else {}),
                "asset": t.get("asset"),
                "direction": t.get("direction"),
                "entry_price": t.get("entry_price"),
                "size": t.get("size"),
                "leverage": t.get("leverage"),
                "strategy": t.get("strategy"),
                "strategy_id": t.get("strategy_id"),
                "opened_at": t.get("opened_at"),
                "pnl_pct": t.get("pnl_pct"),
            }
            for book, t in listed
        ],
    }
    return _json.dumps(out, indent=2, default=str)


@register_tool(
    name="get_pipeline_status",
    description=(
        "Read active pipeline counts, with live probation separate from graduated live. "
        "See queue depth, the largest wait and scheduler worker activity. A missing or stale "
        "sample means the worker count is unknown. Use list_strategies for names and history."
    ),
    input_schema={"type": "object", "properties": {}, "required": []},
    permissions={"brain", None},
)
def _tool_get_pipeline_status() -> str:
    from forven.pipeline_activity import pipeline_activity

    try:
        return _json.dumps(pipeline_activity(get_db))
    except Exception:
        return _json.dumps({"ok": False, "error": "Pipeline data unavailable. Check Diagnostics before queueing work."})


@register_tool(
    name="get_market_regime",
    description="Read the current market regime summary for tracked assets.",
    input_schema={"type": "object", "properties": {}, "required": []},
    permissions={"brain", None},
)
def _tool_get_market_regime() -> str:
    try:
        from forven.regime import format_regime_summary

        text = format_regime_summary()
        return text or "Regime data is not available right now."
    except Exception as exc:  # pragma: no cover - defensive
        return f"Could not read market regime: {exc}"


@register_tool(
    name="get_strategy_detail",
    description=(
        "Read full detail for one strategy by id: name, type, symbol, timeframe, "
        "stage, default params, and headline metrics (fitness, sharpe, profit factor, "
        "max drawdown). Use this when the user asks about a specific strategy or 'this strategy'."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "string", "description": "Strategy id, e.g. S00719"},
        },
        "required": ["strategy_id"],
    },
    # risk-manager: read-only introspection for the scheduled risk audit.
    permissions={"brain", "role:risk-manager", None},
)
def _tool_get_strategy_detail(strategy_id: str) -> str:
    sid = str(strategy_id or "").strip()
    if not sid:
        return "Error: strategy_id is required."
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, name, type, runtime_type, symbol, timeframe, params, stage, "
            "status, metrics, hypothesis_id, notes FROM strategies WHERE id = ?",
            (sid,),
        ).fetchone()
    if not row:
        return f"No strategy found with id {sid}."
    d = dict(row)
    for key in ("params", "metrics"):
        raw = d.get(key)
        if isinstance(raw, str) and raw.strip():
            try:
                d[key] = _json.loads(raw)
            except Exception:
                pass
    metrics = d.get("metrics") if isinstance(d.get("metrics"), dict) else {}
    out = {
        "id": d.get("id"),
        "name": d.get("name"),
        "type": d.get("runtime_type") or d.get("type"),
        "symbol": d.get("symbol"),
        "timeframe": d.get("timeframe"),
        "stage": d.get("stage") or d.get("status"),
        "params": d.get("params"),
        "hypothesis_id": d.get("hypothesis_id"),
        "metrics": {
            "fitness_score": metrics.get("fitness_score"),
            "sharpe": metrics.get("sharpe_ratio", metrics.get("sharpe")),
            "profit_factor": metrics.get("profit_factor"),
            "win_rate": metrics.get("win_rate"),
            "max_drawdown_pct": metrics.get("max_drawdown_pct"),
            "total_trades": metrics.get("total_trades"),
        },
        "notes": (d.get("notes") or "")[:500],
    }
    return _json.dumps(out, indent=2, default=str)


# ---------------------------------------------------------------------------
# App guide + navigation — the assistant as the operator's guide to the app.
# ---------------------------------------------------------------------------

@register_tool(
    name="get_app_guide",
    description=(
        "Look up the built-in Forven app guide. With no topic: the full index "
        "(every page, all how-to walkthroughs, all concepts). With a topic: the "
        "matching entry — a how-to slug (e.g. 'promote-to-paper', 'go-live', "
        "'add-data', 'why-blocked'), a concept (e.g. 'gauntlet', 'gates', "
        "'kill-switch'), a page route ('/lab'), or a page name ('The Forge'). "
        "Use this whenever the user asks how to do something in the app or what "
        "a page/feature is for."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "topic": {
                "type": "string",
                "description": "How-to slug, concept slug, page route, page name, or free text. Omit for the index.",
            },
        },
        "required": [],
    },
    permissions={"brain", None},
)
def _tool_get_app_guide(topic: str = "") -> str:
    from forven.assistant_guide import lookup_guide, render_guide_index

    q = str(topic or "").strip()
    return lookup_guide(q) if q else render_guide_index()


@register_tool(
    name="open_app_page",
    description=(
        "Navigate the user's browser to a page inside the Forven app (e.g. '/lab', "
        "'/risk', '/lab/strategy/S00719', '/settings'). Only known in-app routes are "
        "allowed. Use when the user asks to go somewhere, or when a walkthrough "
        "starts on another page and they've agreed to head there. Tell the user "
        "where you took them."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "route": {"type": "string", "description": "In-app route path starting with '/'."},
        },
        "required": ["route"],
    },
    permissions={"brain", None},
)
def _tool_open_app_page(route: str) -> str:
    from forven.assistant_guide import is_valid_app_route

    r = str(route or "").strip()
    if not is_valid_app_route(r):
        return (
            f"Error: '{r}' is not a known app route. Use get_app_guide for the page map; "
            "routes must be in-app paths like /lab or /lab/strategy/S00719."
        )
    # The actual navigation is performed client-side: the session loop emits a
    # 'navigate' SSE event when this tool returns ok.
    return _json.dumps({"ok": True, "route": r, "message": f"Opening {r} for the user."})


# ---------------------------------------------------------------------------
# Read / grounding tools — broad app state (all read-only)
# ---------------------------------------------------------------------------

@register_tool(
    name="list_strategies",
    description=(
        "List strategies with headline metrics, optionally filtered by stage "
        "(quick_screen, gauntlet, paper, live_graduated, archived, rejected) or by "
        "searching id/name/symbol. Stored live_graduated includes probation. "
        "Check get_gate_report to distinguish it. Use this to answer "
        "'what's on paper?', 'find my BTC strategies', etc. For one strategy's full "
        "detail use get_strategy_detail; for why it can/can't advance use get_gate_report."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "stage": {"type": "string", "description": "Optional stage filter."},
            "search": {"type": "string", "description": "Optional substring match on id/name/symbol."},
            "limit": {"type": "integer", "description": "Max rows (default 25, max 100)."},
        },
        "required": [],
    },
    permissions={"brain", None},
)
def _tool_list_strategies(stage: str = "", search: str = "", limit: int = 25) -> str:
    from forven.strategy_lifecycle import read_strategies

    try:
        cap = max(1, min(int(limit or 25), 100))
    except (TypeError, ValueError):
        cap = 25
    q = str(search or "").strip().lower()
    rows = read_strategies(status=(str(stage or "").strip() or None), limit=200 if q else cap)
    out = []
    for r in rows:
        if q:
            hay = " ".join(
                str(r.get(k) or "") for k in ("id", "display_id", "name", "display_name", "symbol")
            ).lower()
            if q not in hay:
                continue
        metrics = r.get("metrics") if isinstance(r.get("metrics"), dict) else {}
        out.append({
            "id": r.get("id"),
            "name": r.get("display_name") or r.get("name"),
            "stage": r.get("stage") or r.get("status"),
            "type": r.get("runtime_type") or r.get("type"),
            "symbol": r.get("symbol"),
            "timeframe": r.get("timeframe"),
            "sharpe": metrics.get("sharpe_ratio", metrics.get("sharpe")),
            "profit_factor": metrics.get("profit_factor"),
            "win_rate": metrics.get("win_rate"),
            "max_drawdown_pct": metrics.get("max_drawdown_pct"),
            "total_trades": metrics.get("total_trades"),
            "updated_at": r.get("updated_at"),
        })
        if len(out) >= cap:
            break
    return _json.dumps({"count": len(out), "strategies": out}, indent=2, default=str)


@register_tool(
    name="get_gate_report",
    description=(
        "Read the current gate, actual measurements and thresholds. Follow next_action and "
        "distinguish evidence waits from failed_gates. Check data_readiness before retrying "
        "a blocked test. Live probation and graduation require operator controls."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "string", "description": "Strategy id, e.g. S00719"},
        },
        "required": ["strategy_id"],
    },
    permissions={"brain", None},
)
def _tool_get_gate_report(strategy_id: str) -> str:
    # As with get_datasets, resolve the diagnostic service only when this
    # tool executes. Agent registration must stay independent of the API layer.
    import importlib

    service = importlib.import_module("forven.gate_report")
    return _json.dumps(service.strategy_gate_report(strategy_id), default=str)


_LIVE_STAGES = {"live_graduated", "deployed"}


@register_tool(
    name="get_recent_trades",
    description=(
        "Read recent trades and/or open positions from the ledger, optionally "
        "filtered by strategy id and status (OPEN or CLOSED). Includes paper, live, "
        "and bot trades with entry/exit prices and PnL. For a live strategy "
        "(live_graduated, incl. probation) only its live trades are returned unless "
        "execution_type says otherwise: judge a live strategy on live trades, never "
        "on its paper or multi-coin paper legs."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "Optional: OPEN or CLOSED."},
            "strategy_id": {"type": "string", "description": "Optional strategy id filter."},
            "limit": {"type": "integer", "description": "Max rows (default 20, max 50)."},
            "execution_type": {
                "type": "string",
                "description": "Optional: live, paper, or all. Default: live for a live strategy, else all.",
            },
        },
        "required": [],
    },
    # risk-manager: read-only introspection for the scheduled risk audit.
    permissions={"brain", "role:risk-manager", None},
)
def _tool_get_recent_trades(
    status: str = "", strategy_id: str = "", limit: int = 20, execution_type: str = ""
) -> str:
    from forven.db import get_db, get_open_trades, get_recent_trades

    try:
        cap = max(1, min(int(limit or 20), 50))
    except (TypeError, ValueError):
        cap = 20
    want_status = str(status or "").strip().upper()
    sid = str(strategy_id or "").strip()

    kind = str(execution_type or "").strip().lower()
    if sid:
        # Read this strategy's own trades: the last 200 rows of the whole ledger
        # can hold none of a slow live strategy's trades among the paper flood.
        with get_db() as conn:
            stage_row = conn.execute("SELECT stage FROM strategies WHERE id = ?", (sid,)).fetchone()
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM trades WHERE ? IN (strategy_id, strategy) "
                    "ORDER BY datetime(opened_at) DESC, id DESC LIMIT 500",
                    (sid,),
                ).fetchall()
            ]
        if want_status:
            rows = [r for r in rows if str(r.get("status") or "").upper() == want_status]
        if not kind and stage_row and str(stage_row["stage"] or "").strip().lower() in _LIVE_STAGES:
            kind = "live"
    elif want_status == "OPEN":
        rows = get_open_trades() or []
    else:
        rows = get_recent_trades(limit=200) or []
        if want_status:
            rows = [r for r in rows if str(r.get("status") or "").upper() == want_status]
    if kind in {"live", "paper"}:
        # An untagged trade counts as live, as in forven.probation.
        rows = [r for r in rows if str(r.get("execution_type") or "live").lower().startswith(kind)]

    from forven.evidence_quality import stop_issue
    from forven.trade_payload import parse_trade_signal_data

    for r in rows[:cap]:
        if str(r.get("execution_type")).lower() in ("paper", "paper_challenger") and r.get("status") == "CLOSED":
            if issue := stop_issue(r, parse_trade_signal_data(r.get("signal_data"))):
                r["evidence_issue"] = issue

    out = [
        {
            "id": r.get("display_id") or r.get("id"),
            "strategy": r.get("strategy_name") or r.get("strategy_id") or r.get("strategy"),
            "asset": r.get("asset") or r.get("symbol"),
            "direction": r.get("direction"),
            "status": r.get("status"),
            "execution_type": r.get("execution_type"),
            "entry_price": r.get("entry_price"),
            "exit_price": r.get("exit_price"),
            "pnl_pct": None if r.get("evidence_issue") else r.get("pnl_pct"),
            "pnl_usd": None if r.get("evidence_issue") else r.get("pnl_usd"),
            **({"excluded_pending_review": r["evidence_issue"]} if r.get("evidence_issue") else {}),
            "opened_at": r.get("opened_at"),
            "closed_at": r.get("closed_at"),
        }
        for r in rows[:cap]
    ]
    result: dict = {"count": len(out), "trades": out}
    if kind in {"live", "paper"}:
        result["execution_type"] = kind
    return _json.dumps(result, indent=2, default=str)


@register_tool(
    name="get_settings_overview",
    description=(
        "Read the current app settings (risk/pipeline/gate thresholds, execution "
        "mode, regime gating, data/lab/notification config). Secrets are never "
        "included. Use to answer 'what is X set to?' before pointing the user at "
        "the Settings page to change it."
    ),
    input_schema={"type": "object", "properties": {}, "required": []},
    permissions={"brain", None},
)
def _tool_get_settings_overview() -> str:
    from forven.api_core import get_settings
    from forven.portfolio_status import portfolio_status_snapshot

    sensitive = ("key", "token", "secret", "webhook", "password", "private", "wallet", "address")
    settings = get_settings() or {}
    snapshot = portfolio_status_snapshot()
    out = {"live_capacity": snapshot["live_capacity"], "effective_risk_limits_pct": snapshot["risk_limits"]}
    for k, v in settings.items():
        kl = str(k).lower()
        # Booleans like hyperliquid_has_key / *_configured are safe and useful.
        if any(s in kl for s in sensitive) and not isinstance(v, bool):
            continue
        out.setdefault(k, v)
    blob = _json.dumps(out, indent=2, default=str)
    if len(blob) > 20000:
        blob = blob[:20000] + "\n… (truncated)"
    return blob


@register_tool(
    name="get_ops_overview",
    description=(
        "One-shot operational snapshot: system mode, generation pause state, "
        "kill-switch, pending approvals, scheduler jobs, recent health alerts, and "
        "notification stats. Use for 'is everything OK?', 'anything waiting on me?', "
        "and diagnosing why nothing seems to be happening."
    ),
    input_schema={"type": "object", "properties": {}, "required": []},
    permissions={"brain", None},
)
def _tool_get_ops_overview() -> str:
    out: dict = {}
    try:
        from forven.control_plane.ops import get_system_mode_status

        mode = get_system_mode_status() or {}
        out["system"] = {
            "mode": mode.get("system_mode"),
            "paused": mode.get("paused"),
            "generation_paused": mode.get("generation_paused"),
        }
    except Exception as exc:
        out["system_error"] = str(exc)

    try:
        from forven.portfolio_status import portfolio_status_snapshot

        snapshot = portfolio_status_snapshot()
        out["risk"] = {
            "kill_switch_active": snapshot["kill_switch_active"],
            "daily_halt": snapshot["daily_halt"],
            "account_equity": snapshot["account_equity"],
            "equity_available": snapshot["equity_available"],
            "daily_pnl_pct": snapshot["daily_pnl_pct"],
            "drawdown_pct": snapshot["drawdown_pct"],
            "risk_limits": snapshot["risk_limits"],
            "live_capacity": snapshot["live_capacity"],
        }
    except Exception as exc:
        out["risk_error"] = str(exc)

    try:
        from forven.control_plane.approvals import get_approvals_list

        pending = get_approvals_list(status="pending_approval", limit=10) or []
        out["approvals"] = {
            "pending_count": len(pending),
            "pending": [
                {
                    "id": a.get("id"),
                    "type": a.get("approval_type"),
                    "target": a.get("target_id"),
                    "created_at": a.get("created_at"),
                }
                for a in pending[:10]
            ],
        }
    except Exception as exc:
        out["approvals_error"] = str(exc)

    try:
        from forven.scheduler import get_jobs

        jobs = get_jobs() or []
        out["scheduler"] = [
            {
                "name": j.get("name"),
                "enabled": j.get("enabled"),
                "schedule": j.get("schedule_expr"),
                "next_run_at": j.get("next_run_at"),
            }
            for j in jobs[:30]
        ]
    except Exception as exc:
        out["scheduler_error"] = str(exc)

    try:
        from forven.health_alerts import recent_alerts

        out["recent_alerts"] = recent_alerts(limit=5)
    except Exception as exc:
        out["alerts_error"] = str(exc)

    try:
        from forven.notifications import get_notification_stats, list_notifications

        items = list_notifications(limit=5, actionable=True)
        out["notifications"] = {
            "stats": get_notification_stats(),
            "actionable": [
                {"title": n.get("title"), "severity": n.get("severity"), "created_at": n.get("created_at")}
                for n in (items or [])[:5]
            ],
        }
    except Exception as exc:
        out["notifications_error"] = str(exc)

    return _json.dumps(out, indent=2, default=str)


@register_tool(
    name="list_hypotheses",
    description=(
        "List recent trading ideas (idea records) and the pipeline stages of the "
        "strategies built from each, optionally filtered by a search string. Use for "
        "'what ideas were tried?', 'what came of my idea?'."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "search": {"type": "string", "description": "Optional search string."},
            "limit": {"type": "integer", "description": "Max rows (default 20, max 50)."},
        },
        "required": [],
    },
    permissions={"brain", None},
)
def _tool_list_hypotheses(search: str = "", limit: int = 20, **_ignored) -> str:
    from forven.hypotheses import list_hypotheses

    try:
        cap = max(1, min(int(limit or 20), 50))
    except (TypeError, ValueError):
        cap = 20
    rows = list_hypotheses(search=(str(search or "").strip() or None), limit=cap)
    ids = [str(row.get("id")) for row in rows if row.get("id")]
    stages: dict[str, dict[str, int]] = {}
    if ids:
        placeholders = ",".join("?" for _ in ids)
        with get_db() as conn:
            for row in conn.execute(
                f"SELECT hypothesis_id, stage, COUNT(*) AS n FROM strategies "
                f"WHERE hypothesis_id IN ({placeholders}) GROUP BY hypothesis_id, stage",
                tuple(ids),
            ).fetchall():
                stages.setdefault(str(row["hypothesis_id"]), {})[str(row["stage"])] = int(row["n"])
    out = [
        {
            "id": h.get("id"),
            "display_id": h.get("display_id"),
            "title": h.get("title"),
            "source_type": h.get("source_type"),
            "created_at": h.get("created_at"),
            "strategy_stages": stages.get(str(h.get("id")), {}),
        }
        for h in rows
    ]
    return _json.dumps({"count": len(out), "ideas": out}, indent=2, default=str)


@register_tool(
    name="list_bots",
    description=(
        "List Bot Factory bots: name, model, execution mode (paper/live), runtime "
        "status, open positions, closed trades, realized PnL."
    ),
    input_schema={"type": "object", "properties": {}, "required": []},
    # risk-manager: read-only introspection for the scheduled risk audit.
    permissions={"brain", "role:risk-manager", None},
)
def _tool_list_bots() -> str:
    # The UI adds model checks and wallet equity. Neither belongs in this read.
    from forven.db import list_bots

    bots = list_bots() or []
    out = [
        {
            "id": b.get("id"),
            "name": b.get("name"),
            "model": b.get("model"),
            "execution_mode": b.get("execution_mode"),
            "runtime_status": b.get("runtime_status") or b.get("status"),
            "open_positions": b.get("open_positions"),
            "closed_trades": b.get("closed_trades"),
            "realized_pnl": b.get("realized_pnl"),
            "live_wallet": b.get("live_wallet"),
        }
        for b in bots[:50]
    ]
    return _json.dumps({"count": len(out), "bots": out}, indent=2, default=str)


@register_tool(
    name="list_agent_tasks",
    description=(
        "List recent agent tasks (research, strategy development, repairs, ...): "
        "agent, title, status, cost. Optional status filter (e.g. pending, running, "
        "completed, failed). Use for 'what are the agents doing?'."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "Optional status filter."},
            "limit": {"type": "integer", "description": "Max rows (default 20, max 50)."},
        },
        "required": [],
    },
    permissions={"brain", None},
)
def _tool_list_agent_tasks(status: str = "", limit: int = 20) -> str:
    from forven.api_domains.tasks import get_agent_tasks

    try:
        cap = max(1, min(int(limit or 20), 50))
    except (TypeError, ValueError):
        cap = 20
    want = str(status or "").strip().lower()
    rows = get_agent_tasks() or []
    if want:
        rows = [r for r in rows if str(r.get("status") or "").lower() == want]
    out = [
        {
            "id": t.get("display_id") or t.get("id"),
            "agent": t.get("agent_id"),
            "type": t.get("type"),
            "title": str(t.get("title") or "")[:120],
            "status": t.get("status"),
            "strategy_id": t.get("strategy_id"),
            "created_at": t.get("created_at"),
            "cost_usd": t.get("cost_usd"),
            "error": (str(t.get("error"))[:160] if t.get("error") else None),
        }
        for t in rows[:cap]
    ]
    return _json.dumps({"count": len(out), "tasks": out}, indent=2, default=str)


# ---------------------------------------------------------------------------
# Action tools (operator-authorized for direct use)
# ---------------------------------------------------------------------------

@register_tool(
    name="assistant_create_strategy",
    description=(
        "Create a new tradable strategy from the operator's natural-language idea. "
        "Writes the idea down as an idea record, then registers the strategy in "
        "the 'quick_screen' stage so it can be backtested and run through the gauntlet. "
        f"`strategy_type` MUST be an existing family (e.g. {_COMMON_FAMILIES}) — do not "
        "invent a type. Composite param sets mixing indicators are fine. Returns the new "
        "strategy id. After creating, you may call assistant_run_backtest on it."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "idea": {
                "type": "string",
                "description": "The operator's idea / thesis in their own words (becomes the idea record).",
            },
            "name": {"type": "string", "description": "Short human-readable strategy name."},
            "strategy_type": {
                "type": "string",
                "description": f"An existing strategy family. Common: {_COMMON_FAMILIES}.",
            },
            "symbol": {"type": "string", "description": "Asset: BTC, ETH, SOL, ..."},
            "timeframe": {"type": "string", "description": "Timeframe: 15m, 1h, 4h, 1d (default 1h)."},
            "params": {"type": "object", "description": "Strategy params dict for the chosen family."},
            "notes": {"type": "string", "description": "Optional notes about the strategy."},
        },
        "required": ["idea", "name", "strategy_type", "symbol", "params"],
    },
    permissions={"brain", None},
)
def _tool_assistant_create_strategy(
    idea: str,
    name: str,
    strategy_type: str,
    symbol: str,
    params: dict,
    timeframe: str = "1h",
    notes: str = "",
) -> str:
    from forven.brain import create_strategy, resolve_brain_provider_model
    from forven.hypotheses import create_hypothesis
    from forven.strategies.certification import certify_execution_strategy

    strategy_type = str(strategy_type or "").strip()
    symbol = str(symbol or "").strip().upper()
    timeframe = str(timeframe or "1h").strip() or "1h"
    name = str(name or "").strip() or f"{symbol} {strategy_type}"
    if not isinstance(params, dict):
        return "Error: params must be an object/dict of strategy parameters."
    if not strategy_type or not symbol:
        return "Error: strategy_type and symbol are required."

    # Certify the family/params BEFORE writing the idea so an invalid type
    # never leaves an orphan idea record behind.
    certification = certify_execution_strategy(strategy_type, params)
    cert_error = certification.format_error(context="creation")
    if certification.unregistered_runtime_type or cert_error:
        return (
            f"Cannot create strategy: '{strategy_type}' is not a registered family or the "
            f"params are invalid. Pick an existing family ({_COMMON_FAMILIES}). "
            f"Detail: {cert_error or 'unregistered runtime type'}"
        )

    try:
        provider, model_id = resolve_brain_provider_model()
    except Exception:
        provider, model_id = ("openai", None)

    idea_text = str(idea or "").strip() or f"Operator idea for a {strategy_type} strategy on {symbol}."
    try:
        hypothesis = create_hypothesis(
            title=name[:120],
            market_thesis=idea_text[:2000],
            mechanism=(
                f"{strategy_type} signals on {symbol} {timeframe}. "
                f"Params: {_json.dumps(params)[:400]}"
            ),
            source_type="operator_manual",
            origin_role="operator",
            origin_model=provider,
            origin_model_id=model_id,
            target_assets=[symbol],
            target_timeframes=[timeframe],
            novelty_score=0.0,
        )
    except Exception as exc:
        return f"Could not write the idea record: {exc}"

    hyp_id = str(hypothesis.get("id") or "").strip()
    if not hyp_id:
        return "Could not write the idea record (no id returned)."

    result = create_strategy(
        strategy_id="",
        name=name,
        strategy_type=strategy_type,
        symbol=symbol,
        params=params,
        timeframe=timeframe,
        notes=str(notes or "")[:1000],
        model=provider,
        model_id=model_id,
        hypothesis_id=hyp_id,
    )
    if not isinstance(result, dict):
        return "Error creating strategy: unexpected response."
    if result.get("error"):
        return f"Error creating strategy: {result['error']}"
    sid = str(result.get("id") or "").strip()
    stage = str(result.get("status") or result.get("stage") or "quick_screen").strip()
    if not sid:
        return "Error creating strategy: no id returned."
    return _json.dumps(
        {
            "ok": True,
            "strategy_id": sid,
            "stage": stage,
            "hypothesis_id": hyp_id,
            "name": name,
            "type": strategy_type,
            "symbol": symbol,
            "timeframe": timeframe,
            "message": (
                f"Created {sid} ({name}) in stage '{stage}'. "
                f"Run assistant_run_backtest with strategy_id={sid} to see how it performs."
            ),
        },
        indent=2,
    )


@register_tool(
    name="assistant_run_backtest",
    description=(
        "Run a LOCAL backtest for a strategy by id using its stored type/symbol/"
        "timeframe/params. Optional overrides: timeframe, bars. Returns headline metrics."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "string", "description": "Strategy id, e.g. S00719"},
            "timeframe": {"type": "string", "description": "Optional timeframe override."},
            "bars": {"type": "integer", "description": "Optional bar-count override."},
        },
        "required": ["strategy_id"],
    },
    permissions={"brain", None},
)
def _tool_assistant_run_backtest(
    strategy_id: str,
    timeframe: str | None = None,
    bars: int | None = None,
) -> str:
    sid = str(strategy_id or "").strip()
    if not sid:
        return "Error: strategy_id is required."
    with get_db() as conn:
        row = conn.execute(
            "SELECT type, runtime_type, symbol, timeframe, params FROM strategies WHERE id = ?",
            (sid,),
        ).fetchone()
    if not row:
        return f"No strategy found with id {sid}."
    strategy_type = row["runtime_type"] or row["type"]
    asset = row["symbol"] or "BTC"
    tf = timeframe or row["timeframe"] or "1h"
    params = _json.loads(row["params"]) if row["params"] else {}

    from forven.strategies.backtest import backtest_strategy

    result = backtest_strategy(
        strategy_id=sid,
        asset=asset,
        strategy_type=strategy_type,
        params=params,
        bars=bars,
        timeframe=tf,
        persist_legacy_run=False,
        regime_gate=False,
    )
    if result.get("error"):
        return f"Backtest error: {result['error']}"
    m = result.get("metrics", {})
    return _json.dumps(
        {
            "strategy_id": sid,
            "timeframe": tf,
            "total_trades": m.get("total_trades", 0),
            "win_rate": m.get("win_rate", 0),
            "sharpe": m.get("sharpe", 0),
            "profit_factor": m.get("profit_factor", 0),
            "max_drawdown_pct": m.get("max_drawdown_pct", 0),
            "total_return_pct": m.get("total_return_pct", 0),
            "avg_bars_held": m.get("avg_bars_held", 0),
        },
        indent=2,
    )


# ---------------------------------------------------------------------------
# Drop Zone tools submit canonical workflow requests without promoting or
# substituting local screening thresholds for the operator's current settings.
# ---------------------------------------------------------------------------

@register_tool(
    name="assistant_register_strategy_file",
    description=(
        "Register a custom strategy .py file (already written to "
        "forven/strategies/custom/) into the 'quick_screen' stage so it can be "
        "backtested and enqueued. `file_path` must be an absolute path. Returns the "
        "new strategy id and stage. Use assistant_create_strategy instead when "
        "building from a built-in family + params (no file needed)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Absolute path to the .py in forven/strategies/custom/"},
            "session_id": {"type": "string", "description": "Optional drop-zone session id to group the work."},
        },
        "required": ["file_path"],
    },
    permissions={"brain", None},
)
def _tool_assistant_register_strategy_file(file_path: str, session_id: str | None = None) -> str:
    from forven.strategies.intake import register_custom_strategy_file

    fp = str(file_path or "").strip()
    if not fp:
        return "Error: file_path is required (absolute path to a .py in forven/strategies/custom/)."
    try:
        res = register_custom_strategy_file(
            file_path=fp, source="in_app_agent", session_id=(session_id or None)
        )
    except Exception as exc:  # ValueError for bad files; surface plainly
        return f"Could not register strategy file: {exc}"
    return _json.dumps(res, indent=2, default=str)


@register_tool(
    name="assistant_enqueue_candidate",
    description=(
        "Queue or reuse the registered candidate's canonical Quick Screen and Gauntlet workflow. "
        "Use the saved dataset and settings. An enqueued result is pending, not a gate pass. "
        "Read get_gate_report for progress, measurements and repair instructions. "
        "Never starts a competing backtest or bypasses a gate."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "string", "description": "Strategy id (e.g. S00719), in quick_screen."},
            "dataset_id": {"type": "string", "description": "Optional 'SYMBOL/QUOTE-timeframe', e.g. BTC/USDT-1h."},
            "trade_mode": {"type": "string", "description": "Optional: both | long_only | short_only."},
        },
        "required": ["strategy_id"],
    },
    permissions={"brain", None},
)
def _tool_assistant_enqueue_candidate(
    strategy_id: str,
    dataset_id: str | None = None,
    trade_mode: str | None = None,
) -> str:
    import importlib

    service = importlib.import_module("forven.agent_queue")
    result = service.enqueue_candidate(strategy_id, dataset_id=dataset_id, trade_mode=trade_mode)
    return _json.dumps(result, default=str)
