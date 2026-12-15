"""Zero-dependency HTTP client + high-level harness for the Forven backend.

Targets the same REST API the MCP server and the Svelte/Tauri frontend use
(default http://127.0.0.1:8003). Stdlib only (urllib) so it runs in any Python
3.11+ environment supported by Forven — no httpx/requests needed.

Endpoint map mirrors forven/mcp_server/server.py (the proven set):
  GET  /api/health
  GET  /api/ai-dropzone/context
  GET  /api/quant-skills
  GET  /api/ai-dropzone/sessions[/{id}]
  POST /api/ai-dropzone/sessions[/{id}/close]
  GET  /api/strategies                         (?status=)
  GET  /api/strategies/{id}/container
  GET  /api/lifecycle/strategies/{id}/gate-report
  GET  /api/lifecycle/pipeline/activity
  GET  /api/data/readiness/strategy/{id}
  POST /api/data/readiness
  GET  /api/backtesting/runs                    (?limit=)
  GET  /api/results/{id}                        (and ?strategy=&limit=)
  GET  /api/robustness/results/{id}
  GET  /api/probation[/strategies/{id}]
  POST /api/strategies/intake/register-file
  POST /api/lifecycle/strategies/{id}/enqueue
  POST /api/backtesting/run
  POST /api/backtesting/optimize
  POST /api/backtesting/verdict/run
  POST /api/strategies/{id}/promote
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterable

from forven.agent.errors import access_denied, backtest_failure, http_hint
from forven.agent.paths import route_id
from forven.agent.promotions import promotion_request

DEFAULT_BASE_URL = "http://127.0.0.1:8003"

# Lifecycle stage names (pass as to_status to promote()).
STAGE_QUICK_SCREEN = "quick_screen"
STAGE_GAUNTLET = "gauntlet"
STAGE_PAPER = "paper"

# Optional estimates for offline comparison, shared with the TypeScript helper.
# Read get_gate_report for the active preset and authoritative measurements.
QUICK_SCREEN_THRESHOLDS = {
    "min_profit_factor": 1.0,    # whole window; aim >=1.3 ("fitness")
    "min_sharpe": 0.0,           # whole window must be above
    "max_sharpe": 5.0,           # leak guard, either slice
    "max_drawdown_pct": 0.30,
    "min_trades": 20,            # whole window, after widening
    "min_oos_sharpe": -0.5,      # the out-of-sample slice must be above
    "min_total_return_pct": 0.0,
}


class ForvenAPIError(RuntimeError):
    """Raised on a non-2xx response. Carries status code and response body."""

    def __init__(self, status: int, body: str, method: str, path: str):
        self.status = status
        self.body = body
        self.method = method
        self.path = path
        super().__init__(f"{method} {path} -> HTTP {status}: {body[:500]}")


class ForvenAgentClient:
    """Blocking, stdlib-only client for the Forven REST API.

    Args:
        base_url: backend origin (default env FORVEN_API_URL or :8003).
        api_key / operator_key: optional auth headers (env FORVEN_API_KEY /
            FORVEN_OPERATOR_KEY). Protected operator routes, including gate
            reports, require both keys even on a loopback installation.
        timeout: per-request seconds (backtests are slow; default 300).
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        operator_key: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        self.base_url = (base_url or os.environ.get("FORVEN_API_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key or os.environ.get("FORVEN_API_KEY") or ""
        self.operator_key = operator_key or os.environ.get("FORVEN_OPERATOR_KEY") or ""
        self.timeout = float(timeout)

    # ── transport ──────────────────────────────────────────────────────
    def _request(self, method: str, path: str, params: dict | None = None,
                 body: dict | None = None, timeout: float | None = None) -> Any:
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        data = json.dumps(body).encode() if body is not None else None
        headers = {"accept": "application/json"}
        if data is not None:
            headers["content-type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        # urllib copies ordinary headers to redirects, even to another origin.
        if self.api_key:
            req.add_unredirected_header("x-api-key", self.api_key)
        if self.operator_key:
            req.add_unredirected_header("x-operator-key", self.operator_key)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode()) if raw else None
        except urllib.error.HTTPError as exc:
            raise ForvenAPIError(exc.code, exc.read().decode(errors="replace"), method, path) from None

    def get(self, path: str, params: dict | None = None, timeout: float | None = None) -> Any:
        return self._request("GET", path, params=params, timeout=timeout)

    def post(self, path: str, body: dict | None = None, timeout: float | None = None) -> Any:
        return self._request("POST", path, body=body or {}, timeout=timeout)

    # ── read tools ─────────────────────────────────────────────────────
    def health(self) -> Any:
        return self.get("/api/health", timeout=15)

    def get_context(self) -> Any:
        return self.get("/api/ai-dropzone/context")

    def get_quant_skills(self, regime: str | None = None, skill_type: str | None = None,
                         limit: int = 10, min_confidence: float = 0.5) -> Any:
        return self.get("/api/quant-skills", params={
            "regime": regime, "skill_type": skill_type,
            "limit": limit, "min_confidence": min_confidence})

    def list_sessions(self, limit: int = 20, include_closed: bool = True) -> Any:
        return self.get("/api/ai-dropzone/sessions",
                        params={"limit": limit, "include_closed": str(include_closed).lower()})

    def get_session(self, session_id: str) -> Any:
        return self.get(f"/api/ai-dropzone/sessions/{route_id(session_id)}")

    def list_strategies(self, status: str | None = None) -> Any:
        return self.get("/api/strategies", params={"status": status})

    def get_strategy(self, strategy_id: str) -> Any:
        """Full container for a strategy (includes status/stage/params/metrics)."""
        return self.get(f"/api/strategies/{route_id(strategy_id)}/container")

    def get_recent_runs(self, limit: int = 20) -> Any:
        return self.get("/api/backtesting/runs", params={"limit": limit})

    def get_result(self, result_id: str) -> Any:
        return self.get(f"/api/results/{route_id(result_id)}")

    def get_robustness_result(self, result_id: str) -> Any:
        """Read one persisted validation run."""
        return self.get(f"/api/robustness/results/{route_id(result_id)}")

    def get_probation(self, strategy_id: str | None = None) -> Any:
        """Read operator probation evidence without changing trading state."""
        if strategy_id is None:
            return self.get("/api/probation")
        return self.get(f"/api/probation/strategies/{route_id(strategy_id)}")

    def data_census(self, stream: str | None = None, limit_worst: int = 50) -> Any:
        """Freshness SLA census of every stored series (GET /api/data/sla)."""
        return self.get("/api/data/sla", params={"stream": stream, "limit_worst": limit_worst})

    def paper_pool(self) -> Any:
        """Paper occupancy, limits, the evidence-ranked queue and the door in force."""
        return self.get("/api/lifecycle/paper-pool")

    def readmit_candidates(self, days: int = 30, limit: int = 100) -> Any:
        """Recent archives the research paper door would no longer have stopped (report only)."""
        return self.get("/api/lifecycle/paper-pool/readmit-candidates", params={"days": days, "limit": limit})

    def requeue(self, strategy_ids: list[str]) -> Any:
        """Operator action: send the listed archives back through the research paper door."""
        return self.post("/api/lifecycle/paper-pool/requeue", {"strategy_ids": list(strategy_ids)})

    def live_recheck(self, run: bool = False) -> Any:
        """The report-only live re-check against the new live gate (``run`` re-computes it)."""
        if run:
            return self.post("/api/lifecycle/paper-pool/live-recheck", {})
        return self.get("/api/lifecycle/paper-pool/live-recheck")

    def get_gate_report(self, strategy_id: str) -> dict:
        """The current transition, measurements, waits and actions from the real gate."""
        from forven.agent.reports import fetch_gate_report

        return fetch_gate_report(self.get, strategy_id)

    def get_pipeline_activity(self) -> dict:
        """Live inventory including pending, running and completed validation work."""
        return self.get("/api/lifecycle/pipeline/activity")

    def get_data_readiness(self, strategy_id: str | None = None, *, symbol: str | None = None,
                           timeframe: str | None = None, streams: Iterable[str] | None = None,
                           history_days: int | None = None, strategy_type: str | None = None,
                           code: str | None = None) -> Any:
        """The data contract: verdict ready / needs_data / blocked plus one row
        per requirement (candles, history, freshness, every feed) with a fix.

        Pass ``strategy_id`` for a registered strategy, or ``symbol`` +
        ``timeframe`` (+ ``streams`` like ``["funding", "oi"]``, ``code`` to scan
        a draft's source) for an idea. Check it before writing a strategy that
        reads anything beyond candles.
        """
        if strategy_id:
            return self.get(f"/api/data/readiness/strategy/{route_id(strategy_id)}")
        if not symbol or not timeframe:
            raise ValueError("pass strategy_id, or symbol and timeframe")
        body: dict[str, Any] = {"symbol": symbol, "timeframe": timeframe}
        for key, value in (("streams", list(streams) if streams else None), ("history_days", history_days),
                           ("strategy_type", strategy_type), ("code", code)):
            if value:
                body[key] = value
        return self.post("/api/data/readiness", body)

    def get_status(self, strategy_id: str, *, timeout: float | None = None) -> dict:
        """Poll one current gate. The stored stage can outlive a failed workflow."""
        from forven.agent.reports import fetch_gate_report

        def read(path: str) -> Any:
            return self.get(path, timeout=timeout) if timeout is not None else self.get(path)

        report = fetch_gate_report(read, strategy_id)
        stage = report.get("stage")
        status = report.get("lifecycle_status")
        if report.get("legacy"):
            container = report.get("container") or {}
            for row in (container.get("configuration"), container.get("strategy"), container):
                if isinstance(row, dict):
                    status = status or row.get("status")
        snapshot = {
            "id": report["strategy_id"], "stage": stage, "status": status or stage,
            "gate_status": report.get("status"), "gate_reason": report.get("gate_reason"),
            "workflow": report.get("workflow"), "next_actions": report.get("next_actions", []),
            **{key: report[key] for key in (
                "pipeline_stage", "gate_reason_code", "manual_action_required", "next_action",
                "blockers", "untestable_code", "execution", "profitability_deferred", "testing_notice",
            ) if key in report},
        }
        if report.get("ok") is False:
            snapshot["error"] = report.get("error") or "Gate report unavailable."
        return snapshot

    # ── write tools ────────────────────────────────────────────────────
    def create_session(self, label: str = "", actor: str = "ai-agent", objective: str = "") -> Any:
        return self.post("/api/ai-dropzone/sessions",
                         {"label": label, "actor": actor, "objective": objective})

    def close_session(self, session_id: str) -> Any:
        return self.post(f"/api/ai-dropzone/sessions/{route_id(session_id)}/close")

    def register_file(self, file_path: str, session_id: str | None = None,
                      source: str = "ai_agent") -> Any:
        body: dict[str, Any] = {"file_path": file_path, "source": source}
        if session_id:
            body["session_id"] = session_id
        return self.post("/api/strategies/intake/register-file", body)

    def run_backtest(self, strategy_id: str, dataset_id: str, *, trade_mode: str | None = None,
                     parameters: dict | None = None, timeframe: str | None = None,
                     start: str | None = None, end: str | None = None,
                     leverage: float | None = None, session_id: str | None = None,
                     compact: bool = False) -> Any:
        body: dict[str, Any] = {"strategy_id": strategy_id, "dataset_id": dataset_id,
                                "request_source": "ai_agent"}
        for k, v in (("trade_mode", trade_mode), ("parameters", parameters), ("timeframe", timeframe),
                     ("start", start), ("end", end), ("leverage", leverage), ("session_id", session_id)):
            if v is not None:
                body[k] = v
        res = self.post("/api/backtesting/run", body)
        return self.compact_result(res) if compact else res

    def run_optimization(self, strategy_id: str, dataset_id: str, *, parameter_ranges: dict | None = None,
                         objective: str | None = None, n_trials: int | None = None, **kwargs: Any) -> Any:
        body: dict[str, Any] = {"strategy_id": strategy_id, "dataset_id": dataset_id}
        for k, v in (("parameter_ranges", parameter_ranges), ("objective", objective), ("n_trials", n_trials)):
            if v is not None:
                body[k] = v
        for k, v in kwargs.items():
            if v is not None:
                body[k] = v
        return self.post("/api/backtesting/optimize", body)

    def run_verdict(self, strategy_id: str, dataset_id: str, tests: list | None = None) -> Any:
        body: dict[str, Any] = {"strategy_id": strategy_id, "dataset_id": dataset_id}
        if tests:
            body["tests"] = tests
        return self.post("/api/backtesting/verdict/run", body)

    def promote(self, strategy_id: str, to_status: str, *, from_status: str | None = None,
                reason: str = "", force: bool = False) -> Any:
        body = promotion_request(to_status, from_status, reason, force)
        return self.post(f"/api/strategies/{route_id(strategy_id)}/promote", body)

    # ── high-level helpers ─────────────────────────────────────────────
    @staticmethod
    def compact_result(result: Any) -> dict:
        """Reduce a backtest result to its in_sample/out_of_sample headline metrics."""
        if error := backtest_failure(result):
            return error
        m = result.get("metrics") if isinstance(result.get("metrics"), dict) else result
        keys = ("profit_factor", "sharpe", "total_trades", "max_drawdown_pct",
                "win_rate", "total_return_pct")
        out: dict[str, Any] = {"result_id": result.get("result_id"),
                               "asset": result.get("asset"), "trade_mode": result.get("trade_mode")}
        for side in ("in_sample", "out_of_sample"):
            sub = m.get(side) if isinstance(m, dict) and isinstance(m.get(side), dict) else {}
            out[side] = {k: sub.get(k) for k in keys}
        return out

    @staticmethod
    def quick_screen(compact: dict, thresholds: dict | None = None) -> dict:
        """Pre-screen a compact backtest against the quick-screen gate (whole window).

        Returns {"pass": bool, "reasons": [..failing checks..]}. Profit factor and
        Sharpe of the whole window are the slices' trade-weighted averages (the
        gate itself reads the summed gross profit and loss).
        """
        if isinstance(compact, dict) and compact.get("error"):
            return {"pass": None, "reasons": [compact["error"]]}
        t = {**QUICK_SCREEN_THRESHOLDS, **(thresholds or {})}
        reasons: list[str] = []

        def num(x):
            return x if isinstance(x, (int, float)) else None

        sides = [compact.get(side) or {} for side in ("in_sample", "out_of_sample")] if isinstance(compact, dict) else []
        trades = [num(s.get("total_trades")) or 0 for s in sides]
        total = sum(trades)

        def weighted(key):
            pairs = [(num(s.get(key)), n) for s, n in zip(sides, trades) if num(s.get(key)) is not None and n > 0]
            weight = sum(n for _v, n in pairs)
            return sum(v * n for v, n in pairs) / weight if weight else None

        pf, sh = weighted("profit_factor"), weighted("sharpe")
        returns = [num(s.get("total_return_pct")) for s in sides]
        ret = None
        if any(r is not None for r in returns):
            ret = 1.0
            for r in returns:
                ret *= 1.0 + (r or 0.0)
            ret -= 1.0
        drawdowns = [num(s.get("max_drawdown_pct")) for s in sides if num(s.get("max_drawdown_pct")) is not None]
        dd = max(drawdowns) if drawdowns else None
        if total < t["min_trades"]:
            reasons.append(
                f"whole-window total_trades {total} < {t['min_trades']} (the gauntlet widens the window before judging)"
            )
        if pf is None or pf < t["min_profit_factor"]:
            reasons.append(f"whole-window profit_factor {pf} < {t['min_profit_factor']}")
        if sh is None or sh <= t["min_sharpe"]:
            reasons.append(f"whole-window sharpe {sh} not above {t['min_sharpe']}")
        if dd is None or dd >= t["max_drawdown_pct"]:
            reasons.append(f"max_drawdown_pct {dd} >= {t['max_drawdown_pct']}")
        if ret is None or ret < t["min_total_return_pct"]:
            reasons.append(f"whole-window total_return_pct {ret} < {t['min_total_return_pct']}")
        for side, s in zip(("in_sample", "out_of_sample"), sides):
            side_sharpe = num(s.get("sharpe"))
            if side_sharpe is not None and side_sharpe > t["max_sharpe"]:
                reasons.append(f"{side} sharpe {side_sharpe} > {t['max_sharpe']} (implausible: check for a leak)")
        oos_sharpe = num(sides[1].get("sharpe")) if len(sides) == 2 else None
        if oos_sharpe is not None and trades[1] > 0 and oos_sharpe <= t["min_oos_sharpe"]:
            reasons.append(f"out_of_sample sharpe {oos_sharpe} not above {t['min_oos_sharpe']}")
        return {"pass": not reasons, "reasons": reasons}

    def enqueue_candidate(self, file_path: str, dataset_id: str, *, session_id: str | None = None,
                          thresholds: dict | None = None, trade_mode: str | None = None,
                          parameters: dict | None = None) -> dict:
        """Register and request the canonical workflow. Enqueued does not mean passed.

        A supplied threshold override applies only to the offline quick_screen
        helper. A caller wishing to experiment must do so before enqueueing.
        """
        verdict: dict[str, Any] = {"file": file_path, "dataset_id": dataset_id, "enqueued": False}
        if thresholds:
            return {**verdict, "error": "Use quick_screen() for local estimates. Enqueue uses server settings."}
        reg = self.register_file(file_path, session_id=session_id)
        if not isinstance(reg, dict) or not reg.get("strategy_id"):
            message = reg.get("error") if isinstance(reg, dict) else None
            return {**verdict, "error": message or "Registration returned no strategy ID. Check the file and retry."}
        sid = reg["strategy_id"]
        verdict.update(strategy_id=sid, lookahead_blocked=reg.get("lookahead_blocked"))
        if reg.get("lookahead_blocked") or reg.get("untestable_reason") or reg.get("stage") in {"archived", "rejected"}:
            return {**verdict, "error": reg.get("untestable_reason") or "Registration blocked. Review the gate report."}
        body = {"dataset_id": dataset_id, "trade_mode": trade_mode, "parameters": parameters, "session_id": session_id}
        response = self.post(f"/api/lifecycle/strategies/{route_id(sid)}/enqueue",
                             {k: v for k, v in body.items() if v is not None})
        if not isinstance(response, dict) or response.get("strategy_id") != sid or type(response.get("enqueued")) is not bool:
            return {**verdict, "error": "Unexpected queue response. Read gate-report before submitting again."}
        return {**verdict, **response}

    def get_breadth(self, strategy_id: str) -> Any:
        """The stored breadth test: the strategy's frozen rule on 15 coins (sealed data)."""
        return self.get(f"/api/strategies/{route_id(strategy_id)}/breadth")

    def breadth(self, strategy_id: str, *, refresh: bool = False, wait: bool = True,
                timeout: float = 1800.0, interval: float = 15.0) -> Any:
        """Start (or reuse) a breadth test; with ``wait``, poll until it finishes."""
        state = self.post(f"/api/strategies/{route_id(strategy_id)}/breadth?refresh={'true' if refresh else 'false'}")
        deadline = time.time() + timeout
        while wait and isinstance(state, dict) and state.get("status") == "running" and time.time() < deadline:
            time.sleep(interval)
            state = self.get_breadth(strategy_id)
        return state

    def wait_for_paper(self, strategy_ids: Iterable[str], *, timeout: float = 3600.0,
                       interval: float = 90.0) -> dict:
        """Stop on paper, a terminal gate decision, or a required operator action.

        Preserve the last stage, gate decision and next steps on timeout.
        """
        if not math.isfinite(interval) or interval <= 0 or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Use a positive polling interval and a non-negative timeout.")
        pending = list(dict.fromkeys(sid.strip() for sid in strategy_ids if sid.strip()))
        if not pending:
            raise ValueError("Pass at least one strategy ID.")
        paper = {"paper", "paper_trading"}
        live = {"probation", "live_graduated", "deployed", "live"}
        terminal = paper | live | {"archived", "rejected", "failed", "backtest_failed"}
        stopped = {"blocked_merit", "awaiting_operator", "untestable", "reference"}
        started = time.monotonic()

        def time_left() -> float:
            # Subtract elapsed time so a rounded deadline cannot extend the request.
            return timeout - (time.monotonic() - started)

        last: dict[str, dict] = {}
        while pending and time_left() > 0:
            remaining = []
            for sid in pending:
                budget = time_left()
                if budget <= 0:
                    remaining.append(sid)
                    continue
                try:
                    row = self.get_status(sid, timeout=min(self.timeout, budget))
                except ForvenAPIError as exc:
                    if access_denied(exc.status, exc.body) or (400 <= exc.status < 500 and exc.status not in (408, 429)):
                        raise
                    row = {"id": sid, "stage": None, "status": None, "error": f"HTTP {exc.status}",
                           "next_actions": [http_hint(exc.status, exc.body)]}
                except (TimeoutError, urllib.error.URLError) as exc:
                    if not isinstance(getattr(exc, "reason", exc), TimeoutError):
                        raise
                    row = {"id": sid, "stage": None, "status": None,
                           "error": "Gate check timed out. Check the API in Diagnostics."}
                if row.get("error") and row["error"] != "strategy_not_found" and not row.get("stage") and sid in last:
                    # Retain the last known location, never old permissions or decisions.
                    row.update(stage=last[sid].get("stage"), status=last[sid].get("status"))
                last[sid] = row
                stage = str(row.get("stage") or row.get("status") or "").strip().lower()
                if (
                    stage not in terminal and row.get("gate_status") not in stopped
                    and row.get("manual_action_required") is not True and row.get("error") != "strategy_not_found"
                ):
                    remaining.append(sid)
            pending = remaining
            if pending:
                time.sleep(max(0.0, min(interval, time_left())))
        for sid in pending:
            row = last.setdefault(sid, {"id": sid, "stage": None, "status": None})
            row["timed_out"] = True
            if not row.get("next_actions"):
                row["next_actions"] = ["Check the gate report before retrying the wait."]
        for row in last.values():
            stage = str(row.get("stage") or row.get("status") or "").strip().lower()
            if row.get("timed_out"):
                outcome = "timed_out"
            elif row.get("error"):
                outcome = "error"
            elif row.get("manual_action_required") is True or row.get("gate_status") == "awaiting_operator":
                outcome = "manual_action_required"
            elif stage in paper:
                outcome = "paper"
            elif stage in live:
                outcome = "live"
            else:
                outcome = "decision"
            row["wait_outcome"] = outcome
        return last
