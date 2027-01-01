"""Forven backtesting client — connects Forven agents to the backtesting control plane.

By default the backtesting service runs on 127.0.0.1:8003, but this
is configurable with FORVEN_BACKTEST_API.
It exposes an AI Dropzone control plane for autonomous strategy
discovery, backtesting, optimization, and validation.

Key integration points:
- /api/backtesting/bootstrap — fetch config before first action
- /api/backtesting/run — start a backtest/run session
- /api/backtesting/runs — list past runs
- /api/backtesting/outcomes — get run outcomes
- /api/backtesting/status — get service status

Strategy operations (create, backtest, optimize, verdict) go through
the /backtesting/run endpoint with tool_name and arguments.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import logging
import os
import sqlite3
import time
from urllib.parse import quote

import httpx

from forven.db import kv_get, kv_set

log = logging.getLogger("forven.backtesting")

# ── Configuration ────────────────────────────────────────────────────

_BACKTEST_API_ENV = "FORVEN_BACKTEST_API"
_DEFAULT_FORVEN_BASE = "http://127.0.0.1:8003"
_DEFAULT_FORVEN_API = f"{_DEFAULT_FORVEN_BASE}/api"


def _resolve_backtesting_api_base_url(base_url: str | None = None) -> str:
    raw = str(base_url or "").strip()
    if not raw:
        for key in (
            _BACKTEST_API_ENV,
            "FORVEN_BACKTEST_API_URL",
            "FORVEN_BACKTESTING_API_URL",
            "FORVEN_BACKTEST_BASE_URL",
            "FORVEN_BACKTEST_BASE",
            "FORVEN_BACKTEST_REMOTE_API",
            "FORVEN_BACKTEST_RESULTS_REMOTE_API",
        ):
            candidate = str(os.getenv(key) or "").strip()
            if candidate:
                raw = candidate
                break
    if not raw:
        # Respect the active local API base first, so backtesting tools can
        # follow whichever backend port the stack is currently using.
        client_base = str(os.getenv("FORVEN_CLIENT_BASE") or "").strip()
        if client_base:
            raw = client_base
    if not raw:
        port = str(os.getenv("FORVEN_PORT") or "").strip()
        if port.isdigit():
            raw = f"http://127.0.0.1:{port}"
    if not raw:
        # Fall back to settings remote_engine_url when env var is unset.
        try:
            from forven.db import kv_get as _kv
            import json as _json
            settings_raw = _kv("settings")
            if settings_raw:
                settings = _json.loads(settings_raw) if isinstance(settings_raw, str) else settings_raw
                if settings.get("remote_engine_enabled") and settings.get("remote_engine_url"):
                    raw = str(settings["remote_engine_url"]).strip()
        except Exception:
            pass
    if not raw:
        raw = _DEFAULT_FORVEN_API
    if not raw.startswith(("http://", "https://")):
        raw = f"http://{raw}"
    raw = raw.rstrip("/")
    if not raw.endswith("/api"):
        raw = f"{raw}/api"
    return raw


def _resolve_backtesting_service_url(api_base_url: str) -> str:
    normalized = str(api_base_url or "").rstrip("/")
    if normalized.endswith("/api"):
        return normalized[:-4]
    return normalized


FORVEN_API = _resolve_backtesting_api_base_url()
FORVEN_BASE = _resolve_backtesting_service_url(FORVEN_API)

# Cache bootstrap for 10 minutes
BOOTSTRAP_CACHE_TTL = 600


def _build_api_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = str(os.getenv("FORVEN_API_KEY") or "").strip()
    if api_key:
        headers["x-api-key"] = api_key
    operator_key = str(os.getenv("FORVEN_OPERATOR_KEY") or "").strip()
    if operator_key:
        headers["x-operator-key"] = operator_key
    return headers


def _normalize_api_base(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    text = text.rstrip("/")
    if text.endswith("/api"):
        return text
    return f"{text}/api"


# ── Client ───────────────────────────────────────────────────────────

def _route_is_missing(resp) -> bool:
    """True for the router's own 404, false for a 404 a handler raised."""
    if resp.status_code != 404:
        return False
    try:
        payload = resp.json()
    except Exception:
        return True
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return detail in (None, "", "Not Found")


class BacktestingClient:
    """HTTP client for the backtesting AI Dropzone API.
    
    Uses direct /backtesting endpoints instead of session-based API.
    """

    def __init__(self, base_url: str | None = None, timeout: float = 300.0):
        resolved_base_url = _resolve_backtesting_api_base_url(base_url)
        self.base_url = resolved_base_url
        self.service_base_url = _resolve_backtesting_service_url(resolved_base_url)
        self.timeout = timeout
        self._client = httpx.Client(
            base_url=resolved_base_url,
            timeout=timeout,
            headers=_build_api_headers(),
        )

    def close(self):
        self._client.close()

    # ── Bootstrap & Discovery ────────────────────────────────────────

    def bootstrap(self) -> dict:
        """Fetch the bootstrap payload (cached in KV for 10 min)."""
        cached = kv_get("backtesting:bootstrap")
        if cached and time.time() - cached.get("_cached_at", 0) < BOOTSTRAP_CACHE_TTL:
            return cached

        resp = self._client.get("/backtesting/bootstrap")
        resp.raise_for_status()
        data = resp.json()
        data["_cached_at"] = time.time()
        kv_set("backtesting:bootstrap", data)
        return data

    def capabilities(self) -> dict:
        """Fetch machine-friendly capabilities doc."""
        resp = self._client.get("/backtesting/capabilities")
        resp.raise_for_status()
        return resp.json()

    def prompt_packs(self) -> dict:
        """Fetch available prompt packs."""
        resp = self._client.get("/backtesting/prompt-packs")
        resp.raise_for_status()
        return resp.json()

    def health(self) -> dict:
        """Check backtesting API health."""
        try:
            resp = httpx.get(f"{self.service_base_url}/health", timeout=5)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            return {"status": "error", "error": str(e)}

    # ── Backtesting Operations ───────────────────────────────────────

    def list_datasets(self, symbol_filter: str = "", timeframe_filter: str = "") -> dict:
        """List available backtesting datasets."""
        resp = self._client.get("/backtesting/datasets", params={
            "symbol": symbol_filter,
            "timeframe": timeframe_filter,
        })
        # Handle 404 - return empty list if endpoint doesn't exist
        if resp.status_code == 404:
            return {"datasets": []}
        resp.raise_for_status()
        payload = resp.json()

        # Compatibility: some backend versions require exact symbol matches
        # (e.g. "BTC/USDT") and return empty for partial filters like "BTC".
        if not symbol_filter or not isinstance(payload, dict):
            return payload
        datasets = payload.get("datasets")
        if isinstance(datasets, list) and datasets:
            return payload

        fallback = self._client.get("/backtesting/datasets", params={
            "symbol": "",
            "timeframe": timeframe_filter,
        })
        if fallback.status_code == 404:
            return payload
        fallback.raise_for_status()
        fallback_payload = fallback.json()
        if not isinstance(fallback_payload, dict):
            return payload
        rows = fallback_payload.get("datasets")
        if not isinstance(rows, list):
            return payload

        needle = str(symbol_filter).strip().upper()
        if needle:
            rows = [
                row for row in rows
                if needle in str((row or {}).get("symbol", "")).upper()
            ]
        fallback_payload["datasets"] = rows
        return fallback_payload

    def create_strategy(
        self,
        name: str,
        type: str = "backtest",
        hypothesis_id: str | None = None,
        indicators: list = None,
        entry_conditions: list = None,
        exit_conditions: list = None,
        notes: str = "",
        filters: list = None,
        params: dict | None = None,
        symbol: str = "",
        timeframe: str = "1h",
        parent_strategy_id: str | None = None,
    ) -> dict:
        """Create a new strategy."""
        payload = {
            "name": name,
            "type": type,
            "symbol": symbol,
            "timeframe": timeframe,
        }
        if hypothesis_id:
            payload["hypothesis_id"] = hypothesis_id
        if parent_strategy_id:
            payload["parent_strategy_id"] = parent_strategy_id
        if params is not None:
            # PARAMS-1: params and rule-blobs are no longer mutually exclusive —
            # the old branch silently DROPPED indicators/entry/exit/filters
            # whenever a params dict was also supplied, which is how custom
            # strategies lost their configuration on the way to the API. Blobs
            # are merged into params (the API persists blobs from inside params)
            # without clobbering explicit keys.
            merged = dict(params)
            for key, value in (
                ("indicators", indicators),
                ("entry_conditions", entry_conditions),
                ("exit_conditions", exit_conditions),
                ("filters", filters),
            ):
                if value and key not in merged:
                    merged[key] = value
            payload["params"] = merged
            if notes:
                payload["notes"] = notes
        else:
            # Backward compatibility: wrap rule-blob fields in params for the API.
            # This mirrors the fix in forven/routers/backtesting.py to support
            # certified strategy families (stochastic, williams_r, etc.) that
            # reject direct rule-blob fields.
            rule_fields = {
                "indicators": indicators or [],
                "entry_conditions": entry_conditions or [],
                "exit_conditions": exit_conditions or [],
                "notes": notes,
            }
            if filters:
                rule_fields["filters"] = filters
            payload["params"] = rule_fields

        # HTTP does not carry the agent worker's context. A second write
        # after POST is too late: a workflow can already be screening by then.
        from forven.agents.context import _current_agent_id_var, _current_task_display_id_var
        from forven.strategies.candidate_checks import creation_preview_time

        agent = _current_agent_id_var.get()
        task = _current_task_display_id_var.get()
        if agent and agent != "brain" and task and creation_preview_time():
            from starlette.requests import HTTPConnection

            from forven.api_security import is_loopback_host, require_operator_access

            host = httpx.URL(self.base_url).host
            if not host or not is_loopback_host(host):
                raise ValueError(
                    "A remote engine cannot verify this creation task. Use register_strategy locally."
                )
            # Enforce the same API and operator credentials as the router,
            # using the actual client headers, never anything in the payload.
            require_operator_access(HTTPConnection({"type": "http", "headers": self._client.headers.raw}))
            return register_backtesting_strategy(payload, worker_task=(agent, task))

        resp = self._client.post("/backtesting/strategies", json=payload)
        resp.raise_for_status()
        return resp.json()

    def run_backtest(
        self,
        strategy_id: str,
        dataset_id: str,
        parameters: dict = None,
        fee_bps: float = 4.5,
        slippage_bps: float = 2.0,
        initial_capital: float | None = None,
        leverage: float | None = None,
        execution_controls: dict | None = None,
        objective: str = "sharpe_ratio",
        timeframe: str | None = None,
        trade_mode: str | None = None,
        request_source: str | None = None,
        origin_agent_id: str | None = None,
        origin_task_id: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        bars: int | None = None,
    ) -> dict:
        """Run a backtest for a strategy on a dataset."""
        payload = {
            "strategy_id": strategy_id,
            "dataset_id": dataset_id,
            "fee_bps": fee_bps,
            "slippage_bps": slippage_bps,
            "objective": objective,
        }
        # A sent timeframe overrides the dataset id's and the strategy's stored
        # one, so send it only when the caller names one (it used to default 1h).
        if timeframe:
            payload["timeframe"] = timeframe
        if parameters:
            payload["parameters"] = parameters
        if initial_capital is not None:
            payload["initial_capital"] = initial_capital
        if leverage is not None:
            payload["leverage"] = leverage
        if isinstance(execution_controls, dict):
            for key, value in execution_controls.items():
                if value is not None:
                    payload[key] = value
        if trade_mode:
            payload["trade_mode"] = trade_mode
        if start_date:
            payload["start"] = start_date
        if end_date:
            payload["end"] = end_date
        if bars:
            payload["bars"] = int(bars)
        if request_source:
            payload["request_source"] = request_source
        if origin_agent_id:
            payload["origin_agent_id"] = origin_agent_id
        if origin_task_id:
            payload["origin_task_id"] = origin_task_id
        
        resp = self._client.post("/backtesting/run", json=payload)
        resp.raise_for_status()
        return resp.json()

    def start_run(
        self,
        objective: str = "Discover profitable trading strategies",
        symbol_filter: str | None = None,
        timeframe_filter: str | None = None,
        prompt_pack: str = "explore",
        max_iterations: int = 50,
        **kwargs,
    ) -> dict:
        """Start a new AI-driven backtesting run (AI Dropzone session)."""
        payload = {
            "objective": objective,
            "symbol_filter": symbol_filter,
            "timeframe_filter": timeframe_filter,
            "prompt_pack": prompt_pack,
            "max_iterations": max_iterations,
        }
        payload.update(kwargs)
        
        resp = self._client.post("/backtesting/run", json=payload)
        resp.raise_for_status()
        return resp.json()

    def run_optimization(
        self,
        strategy_id: str,
        dataset_id: str,
        parameter_ranges: dict,
        objective: str = "sharpe_ratio",
        n_trials: int = 50,
        **kwargs,
    ) -> dict:
        """Run parameter optimization."""
        payload = {
            "strategy_id": strategy_id,
            "dataset_id": dataset_id,
            "parameter_ranges": parameter_ranges,
            "objective": objective,
            "n_trials": n_trials,
        }
        for key, value in kwargs.items():
            if value is not None:
                payload[key] = value
        resp = self._client.post("/backtesting/optimize", json=payload)
        resp.raise_for_status()
        return resp.json()

    def run_verdict(
        self,
        strategy_id: str,
        dataset_id: str,
        tests: list = None,
    ) -> dict:
        """Run validation tests (walk-forward, monte carlo, etc.)."""
        payload = {
            "strategy_id": strategy_id,
            "dataset_id": dataset_id,
        }
        if tests:
            payload["tests"] = tests

        # Only a 404 from the router (the path is not served here) sends the
        # request on to the next spelling. The handler's own 404 means the
        # strategy has no recorded backtest: retrying it on two more paths
        # turned one clear answer into three "missing route" errors.
        resp = self._client.post("/backtesting/verdict/run", json=payload)
        if _route_is_missing(resp):
            resp = self._client.post("/verdict/run", json=payload)
        if _route_is_missing(resp):
            resp = httpx.post(
                f"{self.service_base_url.rstrip('/')}/verdict/run",
                json=payload,
                timeout=self.timeout,
                headers=dict(self._client.headers),
            )
        resp.raise_for_status()
        return resp.json()

    def get_results(self, result_id: str, include_trades: bool = False, include_equity_curve: bool = False) -> dict:
        """Get one backtest result; trades and the equity curve only when asked for.

        The detail route is ``/api/results/{id}``. This used to call
        ``/backtesting/results/{id}``, which does not exist, so every lookup
        came back 404 and agents spent rounds retrying it (2026-10-28).
        """
        resp = self._client.get(f"/results/{quote(str(result_id), safe='')}")
        resp.raise_for_status()
        result = resp.json()
        if isinstance(result, dict):
            if not include_trades:
                result.pop("trades", None)
            if not include_equity_curve:
                result.pop("equity_curve", None)
        return result

    # ── Legacy Compatibility ─────────────────────────────────────────

    def list_runs(self, limit: int = 20) -> list:
        """List past backtest runs (legacy compatibility)."""
        resp = self._client.get("/backtesting/runs", params={"limit": limit})
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else data.get("runs", [])

    def get_outcomes(self) -> dict:
        """Get run outcomes (legacy compatibility)."""
        resp = self._client.get("/backtesting/outcomes")
        resp.raise_for_status()
        return resp.json()


@contextmanager
def _registration_writer(ref: str, receipt: dict) -> Iterator[sqlite3.Connection]:
    """Keep the verified registration inputs current through the container commit."""
    from fastapi import HTTPException

    from forven.db import kv_write_scope
    from forven.strategies.candidate_checks import verify_registration_sources
    from forven.strategy_creation import current_challenge, interrupt_registration

    try:
        with kv_write_scope() as conn:
            yield conn
            try:
                verify_registration_sources(conn, current_challenge(ref), receipt)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        reason = str(exc.detail) if isinstance(exc, HTTPException) else "The strategy registration could not commit."
        try:
            interrupt_registration(ref, receipt, reason)
        except sqlite3.Error:
            # The completed, unlinked receipt already prevents a retry.
            log.exception("Could not record the registration rollback for %s", ref)
        raise


def register_backtesting_strategy(
    data: dict, *, name: str | None = None, symbol: str = "", timeframe: str = "1h",
    hypothesis_id: str | None = None, worker_task: tuple[str, str] | None = None,
) -> dict:
    """Mint through the same gates for the public route and local creation worker.

    Only a worker can supply worker_task. Never extract its identity from data,
    including when a caller provides fields named like our provenance columns.
    """
    import json

    from fastapi import HTTPException

    from forven import api_core as core
    from forven.db import create_strategy_container, get_db, parent_strategy_lineage_error
    from forven.hypotheses import require_hypothesis
    from forven.strategies.certification import (
        EXECUTION_CERTIFIED_FAMILIES,
        certification_status_reason,
        certify_execution_strategy,
        resolve_initial_stage,
    )
    from forven.util import untestable_status_reason

    strategy_name = str(name or data.get("name") or "").strip()

    strategy_symbol = str(data.get("symbol", symbol) or "").upper()
    strategy_timeframe = str(data.get("timeframe", timeframe) or "1h")
    linked_hypothesis_id = str(data.get("hypothesis_id", hypothesis_id) or "").strip() or None
    parent_strategy_id = str(data.get("parent_strategy_id") or "").strip() or None
    if linked_hypothesis_id:
        try:
            linked_hypothesis_id = str(require_hypothesis(linked_hypothesis_id)["id"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    strategy_params = data.get("params")
    if strategy_params is None:
        # Backward compatibility for rule-based payloads sent by agent tools.
        rule_fields = ("indicators", "entry_conditions", "exit_conditions", "filters", "notes")
        strategy_params = {k: data[k] for k in rule_fields if k in data}
    if strategy_params is None:
        strategy_params = {}
    if not isinstance(strategy_params, dict):
        raise HTTPException(status_code=422, detail="params must be an object")

    strategy_type = core._resolve_backtesting_strategy_type(
        explicit_type=data.get("type") or data.get("strategy_type"),
        strategy_name=strategy_name,
        params=strategy_params,
        payload={
            "name": strategy_name,
            "indicators": data.get("indicators"),
            "entry_conditions": data.get("entry_conditions"),
            "exit_conditions": data.get("exit_conditions"),
            "filters": data.get("filters"),
            "params": strategy_params,
        },
    )
    if not strategy_type:
        raise HTTPException(
            status_code=422,
            detail=(
                "Unable to infer strategy type. Provide 'type' explicitly "
                "(macd, rsi_momentum, bollinger, keltner, ema_cross, stochastic)."
            ),
        )

    # SYMBOL-1: reject a fabricated/unrepairable EXPLICIT symbol with a clean 422
    # instead of the old silent BTC/USDT reroute (create_strategy_container now
    # raises ValueError as the backstop for other callers).
    if strategy_symbol and strategy_symbol != "GENERIC":
        from forven.db import normalize_strategy_symbol_strict

        if normalize_strategy_symbol_strict(strategy_symbol, strategy_params) is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"unknown_symbol: {strategy_symbol!r} is not a resolvable market "
                    "symbol (expected e.g. 'BTC/USDT' or a bare base asset). The "
                    "strategy was NOT created — do not substitute a proxy symbol; "
                    "if the required substrate has no dataset, leave the idea "
                    "without a strategy until the data exists."
                ),
            )

    certification = certify_execution_strategy(strategy_type, strategy_params)
    certification_error = certification.format_error(context="creation")
    if certification.unregistered_runtime_type:
        raise HTTPException(status_code=422, detail=certification_error)

    # PARAMS-1: a class-backed custom type minted with EMPTY params is almost
    # always an upstream param-loss bug (S06100 persisted params={} while its
    # full spec sat in prose notes) — the container then runs on class defaults
    # that don't match the documented mechanism, or crashes the runner. Certified
    # families keep the legacy allowance (engine defaults are their documented
    # behavior).
    if not strategy_params and certification.family_type not in EXECUTION_CERTIFIED_FAMILIES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"empty_params: custom strategy type '{strategy_type}' requires a "
                "non-empty params dict (the parameters documented in notes must be "
                "serialized into 'params'). The strategy was NOT created."
            ),
        )

    target_stage = resolve_initial_stage(certification)
    status_reason = certification_status_reason(certification)
    note_lines: list[str] = []
    if isinstance(data.get("notes"), str) and str(data.get("notes")).strip():
        note_lines.append(str(data.get("notes")).strip())

    # RISK-PARITY-1: tell the author AT MINT which declared risk controls the
    # engine will not enforce (top-level percent-unit fields with no
    # execution_profile coverage). time_stop_bars is exempted here because
    # create_strategy_container lifts it into the profile; the rest must either
    # be enforced inside generate_signals or set in execution_profile with
    # explicit percent units. Warning only — in-code enforcement is legitimate,
    # so this must never block creation.
    risk_warning = None
    try:
        from forven.strategies.backtest import validate_backtest_risk_controls
        from forven.strategies.sizing import lift_unambiguous_risk_params

        risk_warning = validate_backtest_risk_controls(
            lift_unambiguous_risk_params(certification.canonical_params)
        )
        if risk_warning:
            risk_warning = (
                f"{risk_warning} If the strategy class enforces these itself inside "
                "generate_signals, this warning can be ignored."
            )
            note_lines.append(f"Risk-control notice: {risk_warning}")
    except Exception:
        log.exception("create-time risk-control check failed (skipping) for %s", strategy_name)

    # Data-availability gate: create the strategy in the graveyard as untestable
    # (not in quick_screen) when it references an enrichment feed that GENUINELY
    # can't be provided for its symbol — otherwise it climbs the gauntlet as a
    # silent 0-trade phantom (see S05577; funding-family strategies on OHLCV-only
    # data). On-disk only (auto_fetch=False) so the create path never blocks on
    # network I/O, and we only divert UNFETCHABLE feeds (e.g. liquidations):
    # fetchable-but-not-yet-downloaded feeds are left for the backtest precheck to
    # auto-fetch. A probe error also diverts the candidate; it must not enter
    # quick_screen on unknown inputs.
    if target_stage == "quick_screen" and strategy_symbol and strategy_symbol.upper() != "MULTI":
        try:
            from forven.strategies.data_availability import evaluate_data_availability

            avail = evaluate_data_availability(
                strategy_type,
                strategy_symbol,
                strategy_timeframe,
                auto_fetch=False,
                params=certification.canonical_params,
            )
            if avail.blocked and (avail.missing_unfetchable or not avail.missing_fetchable):
                target_stage = "archived"
                status_reason = untestable_status_reason("no_data", avail.error)
        except Exception as exc:
            log.exception(
                "create-time data-availability check failed (archiving as untestable) for %s",
                strategy_name,
            )
            target_stage = "archived"
            status_reason = untestable_status_reason(
                "no_data", f"data-availability check unavailable: {exc}"
            )

    if status_reason:
        note_lines.append(f"Untestable — created in the graveyard: {status_reason}")

    receipt = None
    if worker_task:
        from forven.strategy_creation import verify_challenge_registration

        try:
            receipt = verify_challenge_registration(
                worker_task[1], hypothesis_id=linked_hypothesis_id, kind=strategy_type,
                params=certification.canonical_params, market=strategy_symbol, timeframe=strategy_timeframe,
                parent_strategy_id=parent_strategy_id, stage=target_stage,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    with _registration_writer(worker_task[1], receipt) if receipt and worker_task else get_db() as conn:
        lineage_error = parent_strategy_lineage_error(conn, parent_strategy_id)
        if lineage_error:
            raise HTTPException(status_code=422, detail=f"{lineage_error}. The strategy was NOT created.")
        strategy_id, _display_id, _base_id = create_strategy_container(
            conn=conn,
            # Name is generated by container logic: {ASSET}-{TYPE}-{ID}
            name=str(name or data.get("name") or "").strip(),
            type_=strategy_type,
            symbol=strategy_symbol,
            timeframe=strategy_timeframe,
            params=certification.canonical_params,
            stage=target_stage,
            hypothesis_id=linked_hypothesis_id,
            parent_strategy_id=parent_strategy_id,
            origin_task_id=worker_task[1] if worker_task else None,
            status_reason=status_reason,
        )
        row = conn.execute(
            "SELECT * FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()
        if worker_task:
            from forven.db import kv_read_scope
            from forven.strategies.candidate_checks import CREATION_TASK_TYPES, validate_agent_registration
            from forven.research_missions import commission_record
            from forven.strategy_creation import (
                _creation_task, declared_registration_error, link_challenge_registration, observed_selection_end,
            )

            # The INSERT holds the writer lock. Recheck ownership and the
            # actual stored market before committing either side of the link.
            agent, ref = worker_task
            task = _creation_task(conn, ref)
            if (task is None or task["type"] not in CREATION_TASK_TYPES
                    or task["agent_id"] != agent or task["status"] != "running"):
                raise HTTPException(status_code=409, detail="The agent no longer owns this creation task.")
            with kv_read_scope(connection=conn):
                if error := validate_agent_registration(agent, ref, symbol=row["symbol"]):
                    raise HTTPException(status_code=409, detail=error)
                if error := declared_registration_error(ref, linked_hypothesis_id, candidate=row, receipt=receipt):
                    raise HTTPException(status_code=409, detail=error)
                if receipt:
                    link_challenge_registration(task["id"], strategy_id, receipt)
                elif commission_record.lookup(conn, task, active=True):
                    try:
                        end = observed_selection_end(ref)
                        if end is None:
                            raise ValueError("The study cutoff is unavailable.")
                        commission_record.register(conn, task, row, observed_end=end.isoformat())
                    except ValueError as exc:
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
            if receipt:
                # The scheduled hypothesis records the authoring call. The
                # configured model may have changed or never handled this task.
                conn.execute(
                    """UPDATE strategies SET origin_agent_id=?, origin_model=(
                           SELECT origin_model_id FROM hypotheses WHERE id=?
                       ) WHERE id=?""", (agent, linked_hypothesis_id, strategy_id),
                )
            else:
                conn.execute(
                    """UPDATE strategies SET origin_agent_id=?, origin_model=(
                           SELECT COALESCE(NULLIF(model_id, ''), model) FROM agents WHERE id=?
                       ) WHERE id=?""", (agent, agent, strategy_id),
                )
            conn.execute(
                "UPDATE agent_tasks SET strategy_id=COALESCE(strategy_id, ?) WHERE id=?",
                (strategy_id, task["id"]),
            )
        conn.execute(
            """
            UPDATE strategies
            SET hypothesis_id = ?,
                notes = ?,
                updated_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
            WHERE id = ?
            """,
            (linked_hypothesis_id, "\n".join(note_lines).strip() or None, strategy_id),
        )

    if not row:
        log.error(
            "create_strategy_container returned strategy_id=%s but row not found",
            strategy_id,
        )
        raise HTTPException(status_code=500, detail="Failed to create strategy container")

    # Kick off the gauntlet workflow so the strategy can actually advance past
    # quick_screen. Without this the gauntlet step-loop has nothing to drive: no
    # robustness artifacts are produced and every gauntlet->paper attempt is
    # rejected with "No gauntlet metrics available", freezing the funnel. Mirrors
    # the lifecycle creation path (strategy_lifecycle.create_lifecycle_strategy).
    # Idempotent (de-dupes on strategy_id + definition_version) and best-effort:
    # a failure here must never fail the strategy creation.
    gauntlet_workflow_id = None
    if target_stage == "quick_screen":
        try:
            from forven.gauntlet.settings import build_settings_snapshot
            from forven.gauntlet.store import create_or_get_workflow

            snapshot = build_settings_snapshot()
            workflow_cfg = snapshot.get("workflow") if isinstance(snapshot.get("workflow"), dict) else {}
            if bool(workflow_cfg.get("auto_quick_screen_enabled", True)):
                workflow = create_or_get_workflow(
                    strategy_id=strategy_id,
                    created_by="agent",
                    settings_snapshot=snapshot,
                )
                gauntlet_workflow_id = workflow.get("id")
        except Exception:
            log.exception("Failed to create gauntlet workflow for %s", strategy_id)

    return {
        "ok": True,
        "strategy_id": strategy_id,
        "name": row["name"],
        "type": strategy_type,
        # The STORED symbol (post-repair), never the raw request string — the
        # old echo let the response claim one symbol while the DB held another.
        "symbol": row["symbol"],
        "timeframe": strategy_timeframe,
        # The STORED params (create_strategy_container may have lifted
        # time_stop_bars into execution_profile) — not the pre-store canonical
        # dict, so the response never diverges from the DB row.
        "params": json.loads(row["params"] or "{}"),
        "status": target_stage,
        "stage": target_stage,
        "certified": certification.certified,
        "certification_error": certification_error,
        # Set when the strategy was created straight into the graveyard because
        # it cannot be fairly tested; fix the cause and create a new strategy.
        "untestable_reason": status_reason,
        "risk_warning": risk_warning,
        "gauntlet_workflow_id": gauntlet_workflow_id,
        **({"trade_check": (
            f"{receipt['trades']} trades on {row['symbol']} {strategy_timeframe} (minimum {receipt['minimum']}). "
            f"{receipt['screen']}. " + " ".join(receipt["screen_failures"])
        ).strip()} if receipt else {}),
    }


# ── Singleton & Utilities ───────────────────────────────────────────

_client: BacktestingClient | None = None


def get_client() -> BacktestingClient:
    global _client
    resolved_base = _resolve_backtesting_api_base_url()
    if _client is None:
        _client = BacktestingClient(base_url=resolved_base)
    elif _client.base_url.rstrip("/") != resolved_base.rstrip("/"):
        try:
            _client.close()
        except Exception:
            pass
        _client = BacktestingClient(base_url=resolved_base)
    return _client


def is_available() -> bool:
    """Check if backtesting API is reachable."""
    try:
        result = get_client().health()
        return result.get("status") != "error"
    except Exception:
        return False
