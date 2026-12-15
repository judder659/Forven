# SPDX-FileCopyrightText: 2026 Judder <judder@forven.app>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Research tools for clients that connect to Forven over MCP stdio.

FastMCP derives the schemas from the annotated functions in build_server.
The REST backend owns the workflow, evidence and lifecycle decisions.
"""

from __future__ import annotations

import logging
import ntpath
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BeforeValidator

from forven import __version__
from forven.agent.errors import backtest_failure
from forven.agent.paths import route_id
from forven.agent.promotions import promotion_request
from forven.mcp_server.client import ForvenAccessError, ForvenClient

log = logging.getLogger("forven.mcp_server")


# The persisted robustness tests the paper gate reads, and how each one is
# submitted. walk_forward/cost_stress take (strategy_id, symbol, timeframe);
# param_jitter/monte_carlo/regime_split need a baseline backtest result_id.
# cost_stress also gets the baseline when there is one: the rerun replays its
# window, as in the gauntlet. Without it the backend falls back to the stage
# horizon (the last 730 days), a different test from the gauntlet's.
_ROBUSTNESS_TESTS = {
    "walk_forward": {"path": "/api/robustness/walk-forward/submit", "needs": "symbol"},
    "cost_stress": {"path": "/api/robustness/cost-stress/submit", "needs": "symbol", "baseline": True},
    "param_jitter": {"path": "/api/robustness/param-jitter/submit", "needs": "result"},
    "monte_carlo": {"path": "/api/robustness/monte-carlo/submit", "needs": "result_only"},
    "regime_split": {"path": "/api/robustness/regime-split/submit", "needs": "result_only"},
}
_ROBUSTNESS_ALIASES = {
    "wfa": "walk_forward",
    "walkforward": "walk_forward",
    "parameter_stability": "param_jitter",
    "parameter_jitter": "param_jitter",
    "jitter": "param_jitter",
    "cost": "cost_stress",
    "montecarlo": "monte_carlo",
}
_DEFAULT_ROBUSTNESS_TESTS = ["walk_forward", "cost_stress", "param_jitter"]

# get_context returns one section at a time so a harness never has to swallow
# the full blob. 'overview' is the entry point and lists the other sections.
_CONTEXT_SECTIONS: dict[str, tuple[str, ...]] = {
    "overview": (
        "role", "description", "workspace", "file_location",
        "existing_custom_strategies", "prebuilt_families", "creative_freedom",
        "workflow", "gotchas", "sessions", "workspace_error", "template_error", "datasets_error",
    ),
    "template": ("strategy_template", "file_location", "template_error", "workspace_error"),
    "datasets": ("available_datasets", "datasets_error"),
    "params": ("canonical_params", "param_naming_rules", "prebuilt_families", "family_restriction"),
    "gotchas": ("gotchas", "workflow"),
    "endpoints": ("api_endpoints", "sessions"),
}


class _SessionTracker:
    """Sticky Drop Zone session state for one MCP server process.

    - The first write tool call without a session auto-opens one.
    - Every later write call tags to the active session automatically.
    - Passing an explicit session_id to any tool switches the active session
      (resume semantics) without claiming ownership of it.
    - Sessions this process opened are closed on disconnect,
      so an interrupted client never strands an 'active' session. The
      backend idle sweep is the backstop for hard kills.
    """

    def __init__(self, client: ForvenClient) -> None:
        self._client = client
        self.active: str | None = None
        self.owned: list[str] = []

    def adopt(self, session_id: str) -> None:
        sid = str(session_id or "").strip()
        if sid:
            self.active = sid

    def own(self, session_id: str) -> None:
        sid = str(session_id or "").strip()
        if sid:
            self.active = sid
            if sid not in self.owned:
                self.owned.append(sid)

    def release(self, session_id: str) -> None:
        sid = str(session_id or "").strip()
        if sid in self.owned:
            self.owned.remove(sid)
        if self.active == sid:
            self.active = None

    def resolve(self, explicit: str | None, *, auto_label: str) -> str | None:
        """Return the session to tag with, auto-opening one when needed."""
        sid = str(explicit or "").strip()
        if sid:
            self.adopt(sid)
            return sid
        if self.active:
            return self.active
        try:
            created = self._client.post(
                "/api/ai-dropzone/sessions",
                {"label": auto_label[:200], "actor": "mcp-auto", "objective": ""},
            )
            new_id = str((created or {}).get("id") or "").strip()
            if new_id:
                self.own(new_id)
                log.info("Auto-opened Drop Zone session %s", new_id)
                return new_id
        except ForvenAccessError:
            raise
        except Exception as exc:  # legacy servers may lack session tracking
            log.warning("Could not auto-open a Drop Zone session: %s", exc)
        return None

    def close_owned_on_exit(self) -> None:
        """Bound disconnect work and honor the configured client and transport."""
        deadline = time.monotonic() + 5.0
        for sid in list(self.owned):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break  # the backend idle sweep handles interrupted shutdowns
            try:
                self._client.post(f"/api/ai-dropzone/sessions/{route_id(sid)}/close", timeout=remaining)
            except ForvenAccessError:
                break
            except Exception:
                continue
            self.release(sid)
            log.info("Closed Drop Zone session %s on disconnect", sid)


def _metric_view(metrics: dict[str, Any] | None) -> dict[str, Any]:
    """Return the gate-relevant subset of a metrics object."""
    if not isinstance(metrics, dict):
        return {}
    keys = (
        "total_trades",
        "total_return_pct",
        "total_return",
        "sharpe",
        "profit_factor",
        "win_rate",
        "max_drawdown_pct",
        "max_drawdown",
        "robustness",
        "robustness_score",
        "gauntlet_score",
        "backtest_months",
        "trade_mode",
        "position_model",
    )
    return {key: metrics.get(key) for key in keys if key in metrics}


def _compact_backtest_payload(payload: Any) -> Any:
    """Strip bulky trades/equity curves while preserving gate evidence."""
    if error := backtest_failure(payload):
        return error
    metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
    in_sample = metrics.get("in_sample") if isinstance(metrics.get("in_sample"), dict) else {}
    out_of_sample = metrics.get("out_of_sample") if isinstance(metrics.get("out_of_sample"), dict) else metrics
    compact: dict[str, Any] = {
        "result_id": payload.get("result_id"),
        "strategy_id": payload.get("strategy_id"),
        "asset": payload.get("asset"),
        "symbol": payload.get("symbol"),
        "timeframe": payload.get("timeframe"),
        "status": payload.get("status"),
        "error": payload.get("error"),
        "bars": payload.get("bars"),
        "start_date": payload.get("start_date"),
        "end_date": payload.get("end_date"),
        "trade_mode": payload.get("trade_mode") or metrics.get("trade_mode"),
        "position_model": payload.get("position_model") or metrics.get("position_model"),
        "in_sample": _metric_view(in_sample),
        "out_of_sample": _metric_view(out_of_sample),
        "overall": _metric_view(metrics),
    }
    compact["trade_count"] = (
        compact["out_of_sample"].get("total_trades")
        if compact["out_of_sample"]
        else len(payload.get("trades") or [])
    )
    return {key: val for key, val in compact.items() if val not in (None, {}, [])}


def _split_dataset_id(dataset_id: str | None) -> tuple[str | None, str | None]:
    """'BTC/USDT-1h' → ('BTC/USDT', '1h')."""
    raw = str(dataset_id or "").strip()
    if not raw or "-" not in raw:
        return (raw or None), None
    symbol, timeframe = raw.rsplit("-", 1)
    return (symbol.strip() or None), (timeframe.strip() or None)


def _normalize_robustness_tests(tests: list[str] | None) -> list[str]:
    if not tests:
        return list(_DEFAULT_ROBUSTNESS_TESTS)
    out: list[str] = []
    for name in tests:
        key = str(name or "").strip().lower().replace("-", "_")
        key = _ROBUSTNESS_ALIASES.get(key, key)
        if key in _ROBUSTNESS_TESTS and key not in out:
            out.append(key)
    return out


def _managed_reruns(report: dict[str, Any], wanted: list[str]) -> dict[str, str]:
    """Only defer the specific validations already scheduled or awaiting review."""
    if (report.get("workflow") or {}).get("status") != "blocked_runtime":
        return {}
    managed: dict[str, str] = {}
    for blocker in report.get("blockers") or []:
        reruns = blocker.get("validation_reruns") if isinstance(blocker, dict) else None
        if not isinstance(reruns, dict):
            continue
        for key, state in reruns.items():
            if state in ("scheduled", "changed"):
                for test in _normalize_robustness_tests([key]):
                    if test in wanted:
                        managed[test] = state
    return managed


def _matching_baseline(row: Any, strategy_id: str, *, require_owner: bool) -> str | None:
    """Check explicit results and summaries from pre-gate-report servers."""
    if not isinstance(row, dict) or row.get("deleted_at"):
        return None
    owner = row.get("strategy_id") or row.get("lifecycle_strategy_id")
    if (owner or require_owner) and owner != strategy_id:
        return None
    if str(row.get("result_type") or "backtest").strip().lower() != "backtest":
        return None
    for part in (row, row.get("config"), row.get("metrics")):
        if part is None:
            continue
        if not isinstance(part, dict) or part.get("error") or part.get("what_if") or part.get("offline_example"):
            return None
        status = str(part.get("status") or "").strip().lower()
        if status and status not in {"success", "succeeded", "done", "pass", "passed", "completed", "complete"}:
            return None
    return str(row.get("result_id") or row.get("id") or "").strip() or None


def _risk_reduction(value: Any) -> str:
    action = str(value or "").strip().lower()
    if action not in {"pause", "demote"}:
        raise ValueError("Use pause or demote. Only the operator can resume live probation in Forven.")
    return action


_ProbationAction = Annotated[Literal["pause", "demote"], BeforeValidator(_risk_reduction)]


def build_server(client: ForvenClient | None = None) -> FastMCP:
    """Construct the FastMCP server instance with every tool registered.

    Exposed so tests can introspect the tool list without running stdio.
    """
    forven = client or ForvenClient()
    sessions = _SessionTracker(forven)

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[None]:
        # Bind cleanup to the actual server lifetime. A process can host
        # several servers and an injected transport must never be replaced.
        try:
            yield
        finally:
            sessions.close_owned_on_exit()
            if client is None:
                forven.close()

    server = FastMCP(
        name="forven",
        lifespan=lifespan,
        instructions=(
            "Forven AI Drop Zone — design, register, backtest, validate, and "
            "promote trading strategies through the REAL lifecycle gates. "
            "The loop: (1) forven_get_context (overview first, then the "
            "'template' and 'gotchas' sections before writing any code); "
            "(2) forven_get_quant_skills for priors; before using any input "
            "beyond candles, forven_get_data_readiness for the market; "
            "(3) write a strategy .py "
            "into the workspace; (4) forven_register_strategy_file; "
            "(5) use forven_run_gauntlet_candidate for the canonical workflow. "
            "It covers the backtest, screen, optimization and robustness tests. "
            "Do not submit these separately while a workflow is running. "
            "(6) follow forven_get_gate_report and its next_action. Only consider "
            "a non-forced research transition when agent_may_promote is true. "
            "Leave probation and graduation to the operator. Sessions are "
            "automatic for registration, backtests and candidate submission. "
            "Sessions opened by this process close on disconnect. "
            "Never bypass a gate or repeat a held-back test."
        ),
    )

    # FastMCP 1.x otherwise advertises the SDK package version during initialize.
    # It exposes no version argument on the high-level constructor.
    server._mcp_server.version = __version__

    # ── Read-only tools ────────────────────────────────────────────────

    @server.tool(
        name="forven_get_context",
        description=(
            "STEP 1 — orient. Returns one section of the Drop Zone context. "
            "Call with section='overview' (default) first: workspace paths, "
            "the workflow, and the gotchas list that encodes every "
            "registration/gate trap. Then fetch section='template' before "
            "writing a strategy file, section='datasets' to pick data, "
            "section='params' for canonical parameter families, "
            "section='endpoints' for the raw HTTP surface. section='all' "
            "returns the full blob (large)."
        ),
    )
    def forven_get_context(section: str = "overview") -> dict[str, Any]:
        blob = forven.get("/api/ai-dropzone/context")
        if not isinstance(blob, dict):
            return {"error": "context unavailable", "raw": blob}
        key = str(section or "overview").strip().lower()
        if key in ("all", "full", "*"):
            return blob
        keys = _CONTEXT_SECTIONS.get(key)
        if keys is None:
            return {
                "error": f"Unknown section '{section}'.",
                "sections": sorted(_CONTEXT_SECTIONS) + ["all"],
            }
        out = {k: blob[k] for k in keys if k in blob}
        out["section"] = key
        out["sections"] = sorted(_CONTEXT_SECTIONS) + ["all"]
        if key == "overview":
            out["next"] = (
                "Fetch section='template' before writing a strategy file. "
                "The gotchas above are hard-won — violating them wastes a "
                "registration or a gate run."
            )
        return out

    @server.tool(
        name="forven_list_sessions",
        description=(
            "List recent Drop Zone sessions with strategy counts. Sessions "
            "idle beyond the server TTL auto-close. Pass include_closed=false "
            "for open ones only."
        ),
    )
    def forven_list_sessions(limit: int = 20, include_closed: bool = True) -> dict[str, Any]:
        return forven.get(
            "/api/ai-dropzone/sessions",
            params={"limit": limit, "include_closed": str(include_closed).lower()},
        )

    @server.tool(
        name="forven_get_session",
        description=(
            "Fetch a session's detail: tagged strategies and recent backtest "
            "runs. Defaults to this process's active session. Use it to "
            "answer 'what did I try in session X?'."
        ),
    )
    def forven_get_session(session_id: str | None = None) -> dict[str, Any]:
        sid = str(session_id or "").strip() or sessions.active
        if not sid:
            return {"error": "No active session. Pass session_id or make a write call first."}
        return forven.get(f"/api/ai-dropzone/sessions/{route_id(sid)}")

    @server.tool(
        name="forven_list_strategies",
        description=(
            "List registered strategies. Filter by status ('active', "
            "'archived', etc.). Use this to see what's in the lab."
        ),
    )
    def forven_list_strategies(status: str | None = None) -> Any:
        return forven.get("/api/strategies", params={"status": status})

    @server.tool(
        name="forven_get_recent_runs",
        description="Return the last N backtest runs across all strategies.",
    )
    def forven_get_recent_runs(limit: int = 20) -> Any:
        return forven.get("/api/backtesting/runs", params={"limit": limit})

    @server.tool(
        name="forven_get_result",
        description=(
            "Fetch a backtest result by result_id — full metrics, trades, "
            "config. Use after forven_run_backtest (which returns compact "
            "metrics by default) when you need trade-level detail."
        ),
    )
    def forven_get_result(result_id: str) -> dict[str, Any]:
        return forven.get(f"/api/results/{route_id(result_id)}")

    @server.tool(
        name="forven_get_robustness_result",
        description=(
            "Poll an independent persisted validation submitted by "
            "forven_run_robustness. Returns status (running/succeeded/failed) "
            "plus the verdict scorecard once done. Poll every ~15-30s; "
            "walk-forward and param-jitter can take a few minutes."
        ),
    )
    def forven_get_robustness_result(result_id: str) -> dict[str, Any]:
        return forven.get(f"/api/robustness/results/{route_id(result_id)}")

    @server.tool(
        name="forven_get_gate_report",
        description=(
            "STEP 6 — read the current gate, measured values and thresholds, separate evidence "
            "waits from failed_gates, and follow next_action. Never bypass a gate or start live "
            "probation. Omit strategy_id for stage totals, queue depth and scheduler activity."
        ),
    )
    def forven_get_gate_report(strategy_id: str | None = None) -> dict[str, Any]:
        from forven.agent.reports import fetch_gate_report

        if strategy_id is None:
            return forven.get("/api/lifecycle/pipeline/activity")
        return fetch_gate_report(forven.get, strategy_id)

    @server.tool(
        name="forven_get_quant_skills",
        description=(
            "STEP 2 — load curated quant insights before designing. Past "
            "survivors and failures leave hints here; use them to avoid "
            "known dead ends, not as guaranteed edges. regime options: "
            "'trending', 'range_bound', 'volatile'."
        ),
    )
    def forven_get_quant_skills(
        regime: str | None = None,
        skill_type: str | None = None,
        limit: int = 10,
        min_confidence: float = 0.5,
    ) -> Any:
        return forven.get(
            "/api/quant-skills",
            params={
                "regime": regime,
                "skill_type": skill_type,
                "limit": limit,
                "min_confidence": min_confidence,
            },
        )

    @server.tool(
        name="forven_get_data_readiness",
        description=(
            "Check the DATA before writing a strategy that reads anything beyond "
            "candles (funding, oi, basis, iv, ls_ratio, taker, liquidations): "
            "pass symbol + timeframe (+ streams, e.g. ['funding','oi']) for an "
            "idea, or strategy_id for a registered strategy. Returns verdict "
            "ready / needs_data / blocked, a one-sentence summary and one row per "
            "requirement (candles, history depth for the research window + "
            "warmup, freshness, each feed) with a fix. 'blocked' cannot be fixed "
            "by downloading — e.g. liquidation history before its forward-only "
            "capture began — so pick another input instead of building a "
            "strategy that can never trade."
        ),
    )
    def forven_get_data_readiness(
        strategy_id: str | None = None,
        symbol: str | None = None,
        timeframe: str | None = None,
        streams: list[str] | None = None,
        history_days: int | None = None,
        strategy_type: str | None = None,
    ) -> dict[str, Any]:
        sid = str(strategy_id or "").strip()
        if sid:
            return forven.get(f"/api/data/readiness/strategy/{route_id(sid)}")
        if not symbol or not timeframe:
            return {"ok": False, "error": "Pass strategy_id, or symbol and timeframe (e.g. 'BTC/USDT', '1h')."}
        body: dict[str, Any] = {"symbol": symbol, "timeframe": timeframe}
        if streams:
            body["streams"] = list(streams)
        if history_days:
            body["history_days"] = history_days
        if strategy_type:
            body["strategy_type"] = strategy_type
        return forven.post("/api/data/readiness", body)

    # ── Write tools ────────────────────────────────────────────────────

    @server.tool(
        name="forven_create_session",
        description=(
            "Optional — open a labeled Drop Zone session. Usually unnecessary: "
            "a session auto-opens on your first register/backtest call and "
            "everything after tags to it automatically. Use this only to set "
            "a meaningful label/objective up front. The session closes itself "
            "when you disconnect."
        ),
    )
    def forven_create_session(
        label: str = "",
        actor: str = "claude-mcp",
        objective: str = "",
    ) -> dict[str, Any]:
        created = forven.post(
            "/api/ai-dropzone/sessions",
            {"label": label, "actor": actor, "objective": objective},
        )
        if isinstance(created, dict) and created.get("id"):
            sessions.own(str(created["id"]))
            created["note"] = (
                "This is now the active session — subsequent register/backtest "
                "calls tag to it automatically; it closes on disconnect."
            )
        return created

    @server.tool(
        name="forven_close_session",
        description=(
            "Mark a Drop Zone session closed (idempotent). Defaults to this "
            "process's active session. Disconnect closes sessions opened by "
            "this process and leaves borrowed sessions alone."
        ),
    )
    def forven_close_session(session_id: str | None = None) -> dict[str, Any]:
        sid = str(session_id or "").strip() or sessions.active
        if not sid:
            return {"error": "No active session to close."}
        result = forven.post(f"/api/ai-dropzone/sessions/{route_id(sid)}/close")
        sessions.release(sid)
        return result

    @server.tool(
        name="forven_register_strategy_file",
        description=(
            "STEP 4 — register a strategy .py you wrote to the workspace "
            "(absolute path). Returns strategy_id + stage: quick_screen if "
            "it certifies, otherwise archived with an untestable_reason "
            "(crash, lookahead leak, failed certification) — fix the file "
            "and register it again. The strategy_id feeds every later call. "
            "Auto-tags to the active session. NOTE: re-registering a TYPE_NAME "
            "that is still active is rejected; logic edits don't need "
            "re-registration (code loads live), but changed default_params "
            "need a NEW file + TYPE_NAME."
        ),
    )
    def forven_register_strategy_file(
        file_path: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        # ntpath.basename handles both / and \ separators regardless of host OS.
        sid = sessions.resolve(session_id, auto_label=f"auto · register {ntpath.basename(file_path)}")
        body: dict[str, Any] = {"file_path": file_path, "source": "ai_dropzone_mcp"}
        if sid:
            body["session_id"] = sid
        try:
            return forven.post("/api/strategies/intake/register-file", body)
        except Exception as exc:
            message = str(exc)
            hint = None
            if "already registered" in message.lower():
                hint = (
                    "This file/TYPE_NAME is already registered — reuse the existing "
                    "strategy_id. Logic edits apply on the next backtest without "
                    "re-registering; to change default_params, write a NEW file with "
                    "a new TYPE_NAME."
                )
            elif "banned imports" in message.lower() or "security scan" in message.lower():
                hint = (
                    "The AST gate rejected the file. Remove banned imports (ta, os, "
                    "subprocess, ...) and dynamic exec/eval — compute indicators in "
                    "native pandas/numpy."
                )
            if hint:
                return {"ok": False, "error": message, "hint": hint}
            raise

    @server.tool(
        name="forven_run_backtest",
        description=(
            "Optional separate backtest. Do not duplicate a queued workflow. dataset_id is "
            "'SYMBOL-TIMEFRAME' e.g. 'BTC/USDT-1h'. Returns compact "
            "gate-relevant metrics by default (in_sample / out_of_sample); "
            "pass compact=false or use forven_get_result(result_id) for full "
            "trades. parameters overrides default_params for EXPLORATION "
            "only. Validate a separate candidate after changing defaults. Read "
            "the gate report before retrying. data_venue selects stored candles, "
            "'canonical' (default, the Binance USD-M research lake) or a "
            "stored venue series such as 'hyperliquid:perp' / 'okx:spot' "
            "(enrichment streams stay canonical; a venue run never promotes). "
            "Auto-tags to the active session."
        ),
    )
    def forven_run_backtest(
        strategy_id: str,
        dataset_id: str,
        session_id: str | None = None,
        parameters: dict[str, Any] | None = None,
        timeframe: str | None = None,
        start: str | None = None,
        end: str | None = None,
        leverage: float | None = None,
        trade_mode: str | None = None,
        data_venue: str | None = None,
        compact: bool = True,
    ) -> Any:
        sid = sessions.resolve(session_id, auto_label=f"auto · backtest {strategy_id}")
        body: dict[str, Any] = {
            "strategy_id": strategy_id,
            "dataset_id": dataset_id,
            "request_source": "mcp_server",
        }
        if sid:
            body["session_id"] = sid
        if parameters is not None:
            body["parameters"] = parameters
        if timeframe:
            body["timeframe"] = timeframe
        if start:
            body["start"] = start
        if end:
            body["end"] = end
        if leverage is not None:
            body["leverage"] = leverage
        if trade_mode:
            body["trade_mode"] = trade_mode
        if data_venue:
            body["data_venue"] = data_venue
        result = forven.post("/api/backtesting/run", body)
        if not compact:
            return result
        payload = _compact_backtest_payload(result)
        if isinstance(payload, dict) and sid:
            payload["session_id"] = sid
        return payload

    @server.tool(
        name="forven_create_strategy",
        description=(
            "Create a normal certified strategy container using a built-in "
            "execution family. This complements register-file for cases where "
            "the strategy should use an existing family such as rsi_momentum."
        ),
    )
    def forven_create_strategy(
        strategy_type: str,
        symbol: str,
        timeframe: str,
        parameters: dict[str, Any],
        name: str = "",
        hypothesis_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "type": strategy_type,
            "strategy_type": strategy_type,
            "symbol": symbol,
            "timeframe": timeframe,
            "params": parameters,
            "name": name,
        }
        if hypothesis_id:
            body["hypothesis_id"] = hypothesis_id
        return forven.post("/api/backtesting/strategies", body)

    @server.tool(
        name="forven_run_optimization",
        description=(
            "Optional parameter search for a registered strategy. The configured "
            "workflow handles its own optimization. Do not resubmit that work. "
            "Never tune on held-back results."
        ),
    )
    def forven_run_optimization(
        strategy_id: str,
        dataset_id: str,
        parameter_ranges: dict[str, Any] | None = None,
        objective: str | None = None,
        n_trials: int | None = None,
        timeframe: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> Any:
        body: dict[str, Any] = {"strategy_id": strategy_id, "dataset_id": dataset_id}
        if parameter_ranges is not None:
            body["parameter_ranges"] = parameter_ranges
        if objective:
            body["objective"] = objective
        if n_trials is not None:
            body["n_trials"] = n_trials
        if timeframe:
            body["timeframe"] = timeframe
        if start:
            body["start"] = start
        if end:
            body["end"] = end
        return forven.post("/api/backtesting/optimize", body)

    @server.tool(
        name="forven_run_robustness",
        description=(
            "Optional independent persisted tests include walk_forward, "
            "cost_stress, param_jitter by default (also accepts monte_carlo, "
            "regime_split). These write the validation artifacts the paper "
            "gate actually reads — transient probes do not count. Runs in "
            "the background: poll each returned result_id with "
            "forven_get_robustness_result, then check forven_get_gate_report. "
            "dataset_id ('BTC/USDT-1h') defaults to the strategy's stored "
            "symbol/timeframe; param_jitter needs a baseline backtest and "
            "uses the latest eligible backtest unless baseline_result_id "
            "is supplied. Cost stress evaluates the selected window at higher "
            "fees/slippage. Check deferred tests in the gate report. An active "
            "paper engine recheck owns validation until it finishes or needs review."
        ),
    )
    def forven_run_robustness(
        strategy_id: str,
        dataset_id: str | None = None,
        tests: list[str] | None = None,
        baseline_result_id: str | None = None,
    ) -> dict[str, Any]:
        wanted = _normalize_robustness_tests(tests)
        if not wanted:
            return {
                "error": "No recognized tests requested.",
                "available": sorted(_ROBUSTNESS_TESTS),
            }
        symbol, timeframe = _split_dataset_id(dataset_id)
        if not symbol or not timeframe:
            container = forven.get(
                f"/api/strategies/{route_id(strategy_id)}/container",
                params={"result_limit": 1, "trade_limit": 1},
            )
            strat = container.get("strategy") if isinstance(container, dict) else {}
            symbol = symbol or str((strat or {}).get("symbol") or "").strip() or None
            timeframe = timeframe or str((strat or {}).get("timeframe") or "").strip() or None

        report = forven_get_gate_report(strategy_id)
        workflow = report.get("workflow") or {}
        if report.get("ok") is False:
            return {**report, "submitted": {}, "errors": {"strategy": "Check the strategy ID and retry."}}
        if workflow.get("status") in {"pending", "running"} or report.get("status") in {"queued", "collecting", "in_flight"}:
            return {
                "ok": True, "strategy_id": strategy_id, "submitted": {}, "errors": {},
                "status": "workflow_managed", "workflow": workflow,
                "next": "Wait for the current workflow and check forven_get_gate_report before submitting another test.",
            }
        # The paper engine recheck validates this allocation in isolation. A
        # concurrent persisted test would restart its evidence review at commit.
        queue = (report.get("execution") or {}).get("paper_revalidation") or {}
        if queue.get("status") in {"queued", "running", "retry"}:
            return {
                "ok": True, "strategy_id": strategy_id, "submitted": {}, "errors": {},
                "status": "workflow_managed", "workflow": workflow, "paper_revalidation": queue,
                "deferred": {test: queue["status"] for test in wanted},
                "next": "Wait for the paper engine recheck and consult forven_get_gate_report before retrying.",
            }
        deferred = _managed_reruns(report, wanted)
        wanted = [test for test in wanted if test not in deferred]
        if not wanted:
            return {
                "ok": True, "strategy_id": strategy_id, "submitted": {}, "errors": {},
                "status": "workflow_managed", "workflow": workflow, "deferred": deferred,
                "next": "Wait for the workflow to collect the new evidence, then check forven_get_gate_report.",
            }

        baseline = str(baseline_result_id or "").strip() or None
        needs_baseline = any(
            _ROBUSTNESS_TESTS[t]["needs"] in ("result", "result_only") or _ROBUSTNESS_TESTS[t].get("baseline")
            for t in wanted
        )
        if needs_baseline and baseline:
            detail = forven.get(f"/api/results/{route_id(baseline)}", params={"remote_skip": True})
            if _matching_baseline(detail, strategy_id, require_owner=True) != baseline:
                return {
                    "ok": False, "strategy_id": strategy_id, "submitted": {},
                    **({"deferred": deferred} if deferred else {}),
                    "error": "Choose a completed, non-experimental baseline belonging to this strategy.",
                    "next": "Read latest_result in forven_get_gate_report.",
                }
        elif needs_baseline and report.get("legacy"):
            results = forven.get("/api/results", params={"lifecycle_id": strategy_id, "limit": 10, "remote_skip": True})
            rows = results.get("results") if isinstance(results, dict) else results
            for row in rows or []:
                baseline = _matching_baseline(row, strategy_id, require_owner=False)
                if baseline:
                    break
        elif needs_baseline:
            baseline = (report.get("latest_result") or {}).get("result_id")

        submitted: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for test in wanted:
            spec = _ROBUSTNESS_TESTS[test]
            needs = spec["needs"]
            if needs == "symbol":
                if not symbol or not timeframe:
                    errors[test] = "No symbol/timeframe — pass dataset_id like 'BTC/USDT-1h'."
                    continue
                body: dict[str, Any] = {
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe,
                }
                if spec.get("baseline") and baseline:
                    body["baseline_result_id"] = baseline
            elif needs == "result":
                if not baseline:
                    errors[test] = (
                        "Needs a baseline backtest result — run forven_run_backtest "
                        "first or pass baseline_result_id."
                    )
                    continue
                body = {"strategy_id": strategy_id, "result_id": baseline}
            else:  # result_only
                if not baseline:
                    errors[test] = (
                        "Needs a baseline backtest result — run forven_run_backtest "
                        "first or pass baseline_result_id."
                    )
                    continue
                body = {"result_id": baseline}
            try:
                submitted[test] = forven.post(spec["path"], body)
            except ForvenAccessError:
                raise
            except Exception as exc:
                errors[test] = str(exc)

        return {
            "ok": not errors,
            "strategy_id": strategy_id,
            "symbol": symbol,
            "timeframe": timeframe,
            "baseline_result_id": baseline,
            "submitted": submitted,
            "errors": errors,
            **({"deferred": deferred} if deferred else {}),
            "next": (
                "Poll forven_get_robustness_result(result_id) for each submitted "
                "test until status is no longer 'running', then call "
                "forven_get_gate_report to see the updated gate ladder."
                if submitted else "Check the errors and the current gate report before retrying."
            ),
        }

    @server.tool(
        name="forven_promote_strategy",
        description=(
            "Request a gated non-live lifecycle change. Only promote to gauntlet or paper after "
            "forven_get_gate_report returns the matching target_stage and agent_may_promote=true. "
            "Pending approvals and missing evidence are separate from failed_gates. "
            "Other supported targets are quick_screen, archived and rejected. Leave force=false."
        ),
    )
    def forven_promote_strategy(
        strategy_id: str,
        to_status: str,
        from_status: str | None = None,
        reason: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        body = promotion_request(to_status, from_status, reason, force)
        result = forven.post(f"/api/strategies/{route_id(strategy_id)}/promote", body)
        if not isinstance(result, dict):
            raise ValueError("Missing promotion response. Check the strategy stage before retrying.")
        result = {**result, "passed": result.get("ok") is True, "failed_gates": []}
        if not result["passed"]:
            # Do not turn every error message into a measured failure.
            try:
                report = forven_get_gate_report(strategy_id)
            except Exception:
                result["next_actions"] = ["Read forven_get_gate_report before attempting another promotion."]
            else:
                result["next_actions"] = report.get("next_actions", [])
                if not report.get("legacy") and report.get("target_stage") == to_status:
                    result["failed_gates"] = report.get("failed_gates", [])
                    result["blockers"] = report.get("blockers", [])
        return result

    @server.tool(
        name="forven_get_paper_readiness",
        description=(
            "Inspect the current transition. A null paper_ready means the current gate is "
            "outside paper admission. Only request paper when agent_may_start_paper is true."
        ),
    )
    def forven_get_paper_readiness(strategy_id: str) -> dict[str, Any]:
        report = forven_get_gate_report(strategy_id)
        # promotion_ready may refer to Quick Screen or probation. Do not
        # relabel that decision or grant authority for a different stage.
        target = report.get("target_stage")
        applicable = report.get("ok") is True and target == "paper"
        return {
            **report,
            "requested_status": "paper",
            "target_status": target,
            "paper_ready": report.get("promotion_ready") if applicable else None,
            "agent_may_start_paper": applicable and report.get("agent_may_promote") is True,
        }

    @server.tool(
        name="forven_start_paper_session",
        description=(
            "Request paper admission for a Gauntlet strategy through the "
            "normal lifecycle gate. Only call when forven_get_gate_report "
            "shows agent_may_promote=true and target_stage=paper. "
            "Wait for pending work and approvals. Never force."
        ),
    )
    def forven_start_paper_session(
        strategy_id: str,
        reason: str = "MCP paper readiness promotion",
        force: bool = False,
    ) -> dict[str, Any]:
        return forven_promote_strategy(
            strategy_id=strategy_id,
            from_status="gauntlet",
            to_status="paper",
            reason=reason,
            force=force,
        )

    @server.tool(
        name="forven_get_probation",
        description=(
            "Live probation: with strategy_id, one strategy's probation record, "
            "live record since probation began, demotion triggers hit, size "
            "ladder, and (for a paper strategy) its probation entry checks. "
            "Without strategy_id, every strategy in probation plus the ready list. "
            "Read-only."
        ),
    )
    def forven_get_probation(strategy_id: str | None = None) -> dict[str, Any]:
        if strategy_id is not None:
            return forven.get(f"/api/probation/strategies/{route_id(strategy_id)}")
        return forven.get("/api/probation")

    @server.tool(
        name="forven_reduce_probation_risk",
        description=(
            "Pause new live probation entries or demote the strategy to paper. "
            "Existing positions follow their normal exits. Only the operator can resume "
            "entries, start probation, increase size or graduate to full live trading."
        ),
    )
    def forven_reduce_probation_risk(
        strategy_id: str, action: _ProbationAction, reason: str = "",
    ) -> dict[str, Any]:
        sid = route_id(strategy_id)
        if action == "pause":
            return forven.post(f"/api/probation/strategies/{sid}/pause", {"paused": True})
        if action == "demote":
            return forven.post(
                f"/api/probation/strategies/{sid}/demote",
                {"reason": reason or "Demoted through MCP"},
            )
        return {"ok": False, "error": "Use pause or demote. The operator controls resumption in Forven."}

    @server.tool(
        name="forven_run_gauntlet_candidate",
        description=(
            "STEP 5 — queue or reuse canonical Quick Screen and Gauntlet work. Read forven_get_gate_report "
            "for progress and actions. An enqueued response is pending. The configured workflow "
            "owns all required robustness checks. For independent what-if runs use forven_run_backtest "
            "or forven_run_robustness separately. Never bypasses a gate."
        ),
    )
    def forven_run_gauntlet_candidate(
        strategy_id: str,
        dataset_id: str,
        parameters: dict[str, Any] | None = None,
        trade_mode: str | None = None,
        session_id: str | None = None,
        run_robustness: bool = True,
        robustness_tests: list[str] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if force:
            raise ValueError("Agent submissions must pass every configured gate.")
        if robustness_tests:
            raise ValueError("Use forven_run_robustness to choose individual tests. Enqueue uses the configured suite.")
        body = {
            "dataset_id": dataset_id, "trade_mode": trade_mode, "parameters": parameters,
            "session_id": sessions.resolve(session_id, auto_label="MCP candidate evaluation"),
        }
        verdict = forven.post(f"/api/lifecycle/strategies/{route_id(strategy_id)}/enqueue",
                              {k: v for k, v in body.items() if v is not None})
        if not isinstance(verdict, dict) or verdict.get("strategy_id") != strategy_id or type(verdict.get("enqueued")) is not bool:
            raise ValueError("Unexpected queue response. Read forven_get_gate_report before submitting again.")
        # Keep the existing keys. No separate run or promotion has occurred.
        robustness = None
        if run_robustness and verdict["enqueued"]:
            robustness = {"status": "workflow_managed", "workflow_id": verdict.get("workflow_id")}
        return {"backtest": None, "robustness": robustness, "promotion": None, **verdict}

    return server


def main() -> None:
    """Entry point: build the server and run it over stdio."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Keep routine request URLs and identifiers out of the stdio client's logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("mcp.server.lowlevel.server").setLevel(logging.WARNING)
    server = build_server()
    server.run()  # defaults to stdio
