"""Backtesting and code execution tool handlers."""

import json
import logging
import re
import time
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from forven.db import agent_task_is_mission, get_db, parent_strategy_lineage_error
from forven.strategy_creation import current_challenge, declared_registration_error, require_declared_idea
from forven.verdict_engine import build_strategy_verdict_blob, get_overall_verdict

from forven.agents.context import _current_agent_id_var, _current_strategy_id_var, _current_task_display_id_var
from forven.agents.tool_registry import register_tool

_PARENT_STRATEGY_ID_DESCRIPTION = (
    "When this candidate mutates an existing strategy, that strategy's id (e.g. S10418); "
    "it is recorded as this strategy's parent. Omit for a fresh variant."
)
_HYPOTHESIS_ID_DESCRIPTION = (
    "The idea this strategy tests: the hypothesis_id returned by create_hypothesis, or the "
    "one your task names. Required inside a strategy-creation task."
)
_MISSING_IDEA_ERROR = (
    "Error: this task creates strategies from a written idea. Write it first with "
    "create_hypothesis (or use the hypothesis_id your task names) and pass that hypothesis_id."
)

log = logging.getLogger("forven.agents.runner")


def _parse_json_object(raw: object) -> dict:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _format_strategy_validation_failure(result: dict, original_code: str) -> str:
    execution = result.get("execution_result") if isinstance(result, dict) else {}
    execution = execution if isinstance(execution, dict) else {}
    lint_issues = result.get("lint_issues") if isinstance(result, dict) else []
    lint_issues = lint_issues if isinstance(lint_issues, list) else []
    stdout = str(execution.get("stdout") or "").strip()
    stderr = str(execution.get("stderr") or "").strip()
    returncode = execution.get("returncode")
    timed_out = bool(execution.get("timed_out"))

    lines = ["Validation failed:"]
    if lint_issues:
        lines.append(f"Lint issues: {'; '.join(str(item) for item in lint_issues[:5])}")
    if returncode not in (None, 0):
        lines.append(f"Exit code: {returncode}")
    if timed_out:
        lines.append("Execution timed out.")
    if stdout:
        lines.append(f"Harness output: {stdout[:1200]}")
    if stderr:
        lines.append(f"Error: {stderr[:1200]}")
    if result.get("code") and result["code"] != original_code:
        lines.append("Auto-fixed/normalized code is available. Try again with the corrected version.")
    if len(lines) == 1:
        lines.append("No validation details were returned by the sandbox.")
    return "\n".join(lines)


def _current_candidate_provenance() -> dict[str, str | None]:
    agent_id = str(_current_agent_id_var.get() or "").strip()
    task_display_id = str(_current_task_display_id_var.get() or "").strip()
    if not agent_id:
        return {
            "origin_agent_id": None,
            "origin_task_id": None,
            "origin_model": None,
        }
    origin_model = None
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT model, model_id FROM agents WHERE id = ?",
                (agent_id,),
            ).fetchone()
        if row:
            origin_model = str(row["model_id"] or row["model"] or "").strip() or None
    except Exception:
        origin_model = None
    return {
        "origin_agent_id": agent_id,
        "origin_task_id": task_display_id or None,
        "origin_model": origin_model,
    }


def _persist_strategy_provenance(strategy_id: str, provenance: dict[str, str | None]) -> None:
    normalized_strategy_id = str(strategy_id or "").strip()
    if not normalized_strategy_id or not provenance.get("origin_agent_id"):
        return
    with get_db() as conn:
        conn.execute(
            """
            UPDATE strategies
            SET origin_agent_id = ?,
                origin_task_id = ?,
                origin_model = ?
            WHERE id = ?
            """,
            (
                provenance.get("origin_agent_id"),
                provenance.get("origin_task_id"),
                provenance.get("origin_model"),
                normalized_strategy_id,
            ),
        )


def _persist_task_strategy_link(strategy_id: str, cited_skills: list[str]) -> None:
    """Link the running develop task to its created strategy and record skill citations.

    Outcome closure (forven.skill_outcomes) walks agent_tasks by strategy_id and
    reads output_data.cited_skills. Develop tasks are created BEFORE the strategy
    exists (strategy_id is NULL at assign time), so without this backfill the
    task chain is invisible to closure and cited skills never get their
    confidence adjusted by real outcomes.
    """
    normalized_strategy_id = str(strategy_id or "").strip()
    task_display_id = str(_current_task_display_id_var.get() or "").strip()
    if not normalized_strategy_id or not task_display_id:
        return
    citations = [str(item).strip() for item in cited_skills if str(item or "").strip()][:10]
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT id, output_data FROM agent_tasks WHERE display_id = ?",
                (task_display_id,),
            ).fetchone()
            if not row or agent_task_is_mission(conn, row["id"]):
                return
            conn.execute(
                "UPDATE agent_tasks SET strategy_id = COALESCE(strategy_id, ?) WHERE id = ?",
                (normalized_strategy_id, row["id"]),
            )
            if citations:
                payload = _parse_json_object(row["output_data"])
                existing = payload.get("cited_skills")
                merged = list(dict.fromkeys(
                    [*(existing if isinstance(existing, list) else []), *citations]
                ))
                payload["cited_skills"] = merged
                conn.execute(
                    "UPDATE agent_tasks SET output_data = ? WHERE id = ?",
                    (json.dumps(payload), row["id"]),
                )
    except Exception as exc:
        log.warning("cited_skills persistence failed for task %s: %s", task_display_id, exc)


_TOOL_CALL_SECONDS = 120.0  # tool_registry.execute_tool timeout
_TOOL_CALL_MARGIN_SECONDS = 10.0


def _candidate_trade_gate(strategy_id: str, *, started_at: float, untestable_reason: str | None = None) -> str:
    """Check a strategy-creation task's candidate right after registration.

    Returns an agent-facing ``Error: ...`` when the candidate cannot count
    (archived as untestable at intake, or too few trades on its own market and
    timeframe), a short trade note when it passed, or "" when this is not a
    creation task or the check could not run.
    """
    from forven.strategies.candidate_checks import (
        CANDIDATE_TRADE_CHECK_MAX_SECONDS,
        REJECTED_CANDIDATE_STATUSES,
        check_candidate_trades,
        current_task_is_creation_task,
        reject_unfit_candidate,
        withdraw_no_signal_candidate,
    )
    from forven.strategy_creation import paired_registration_error

    task_display_id = str(_current_task_display_id_var.get() or "").strip()
    if not strategy_id or not current_task_is_creation_task(task_display_id):
        return ""
    if untestable_reason:
        with get_db() as conn:
            conn.execute(
                "UPDATE agent_tasks SET strategy_id = NULL WHERE display_id = ? AND strategy_id = ?",
                (task_display_id, strategy_id),
            )
        if restriction := paired_registration_error(task_display_id):
            return (
                f"Error: candidate {strategy_id} was archived at intake as {untestable_reason}. "
                f"{restriction} Correct an implementation error using the declared idea, or report why "
                "the assigned market could not be tested."
            )
        fix = (
            "move it to a market whose data is current (list_local_datasets lists them)"
            if untestable_reason.startswith(("untestable:dead_market", "untestable:not_a_market"))
            else "fix the code"
        )
        return (
            f"Error: candidate {strategy_id} registered but was archived at intake as "
            f"{untestable_reason}. It does not count as this task's candidate; {fix} and "
            "register a corrected version under a new type_name."
        )
    remaining = _TOOL_CALL_SECONDS - _TOOL_CALL_MARGIN_SECONDS - (time.monotonic() - started_at)
    check = check_candidate_trades(strategy_id, budget_seconds=min(CANDIDATE_TRADE_CHECK_MAX_SECONDS, remaining))
    if check.status == "too_few_trades":
        return withdraw_no_signal_candidate(strategy_id, check, task_display_id)
    if check.status in REJECTED_CANDIDATE_STATUSES:
        return reject_unfit_candidate(strategy_id, check, task_display_id)
    if check.status == "ok":
        note = (
            f" Trade check: {check.trades} trades on {check.symbol} {check.timeframe} over the "
            f"registration preview (minimum {check.min_trades})."
        )
        if check.screen:
            note += f" Quick-screen preview on that window: {check.screen}."
        if check.screen_failures:
            if restriction := paired_registration_error(task_display_id):
                return (
                    note + " It would most likely FAIL the quick screen: " + "; ".join(check.screen_failures)
                    + f". {restriction} Keep this result and report which test failed. Do not register another variant."
                )
            note += (
                " It would most likely FAIL the quick screen: " + "; ".join(check.screen_failures)
                + ". Revise the idea (another market, side, timeframe or slower settings) and register "
                "the corrected version under a new type_name, or say in your final answer that the "
                "idea did not hold up."
            )
        elif check.screen:
            note += (
                " It clears the quick screen's profitability checks; the gauntlet still runs its "
                "robustness tests and the held-back data check."
            )
        return note
    # Fails open (the quick screen still screens it); log so a skipped check is
    # distinguishable from a passed one when reading the yield numbers.
    log.info("candidate trade check skipped for %s: %s", strategy_id, check.detail)
    return ""


def _load_strategy_context(strategy_id: str) -> tuple[dict, dict]:
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT id, name, type, symbol, timeframe, metrics, verdict FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()
    if not row:
        return {}, {}
    payload = dict(row)
    return payload, _parse_json_object(payload.get("metrics"))


def _persist_agent_backtest(
    *,
    strategy_id: str,
    asset: str,
    strategy_type: str,
    timeframe: str,
    params: dict,
    result: dict,
    fitness: float,
    generation_preview: bool = False,
) -> tuple[bool, str | None]:
    strategy_row, _strategy_metrics = _load_strategy_context(strategy_id)
    if not strategy_row:
        return False, None

    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        metrics = {}
    persisted_metrics = dict(metrics)
    persisted_metrics["fitness"] = float(fitness)

    now_iso = datetime.now(timezone.utc).isoformat()
    job_id = f"agent_bt_{uuid4().hex[:12]}"
    result_id = f"{strategy_id}-{str(asset or '').lower()}-{int(time.time() * 1000)}"
    symbol = str(asset or strategy_row.get("symbol") or "").strip().upper()
    resolved_timeframe = str(timeframe or strategy_row.get("timeframe") or "1h").strip() or "1h"
    strategy_name = str(strategy_row.get("name") or strategy_id).strip() or strategy_id
    config_payload = {
        "strategy_id": strategy_id,
        "strategy_name": strategy_name,
        "strategy": strategy_id,
        "symbol": symbol,
        "timeframe": resolved_timeframe,
        "params": params if isinstance(params, dict) else {},
        "job_id": job_id,
        "source": "agent_tool",
        "tool": "run_backtest",
    }
    if generation_preview:
        config_payload["what_if"] = True

    from forven.api_core import _persist_backtest_result_row, _write_backtest_result_artifacts
    _persist_backtest_result_row(
        result_id=result_id,
        strategy_id=strategy_id,
        result_type="backtest",
        symbol=symbol,
        timeframe=resolved_timeframe,
        start_date=str(result.get("start_date") or "").strip() or None,
        end_date=str(result.get("end_date") or "").strip() or None,
        metrics=persisted_metrics,
        config=config_payload,
        created_at=now_iso,
    )

    try:
        from forven.quant_skills_extractor import record_backtest_for_learning

        record_backtest_for_learning(
            strategy_id=strategy_id,
            asset=symbol,
            strategy_type=str(strategy_type or strategy_row.get("type") or "").strip(),
            params=params if isinstance(params, dict) else {},
            metrics=persisted_metrics,
            fitness=float(fitness),
            strategy_name=strategy_name,
            config=config_payload,
        )
    except Exception:
        pass

    try:
        _write_backtest_result_artifacts(
            result_id, job_id, result.get("trades"),
            equity_curve=result.get("equity_curve"),
            benchmark_curve=result.get("benchmark_curve"),
            in_sample_trades=result.get("is_trades"),
        )
    except Exception:
        pass

    return True, result_id


def _persist_agent_verdict(strategy_id: str, verdict_result: dict) -> bool:
    strategy_row, metrics = _load_strategy_context(strategy_id)
    if not strategy_row:
        return False

    raw_tests = verdict_result.get("tests")
    if not isinstance(raw_tests, dict):
        return False

    verdict_tests = _parse_json_object(metrics.get("verdict_tests"))
    previous = _parse_json_object(strategy_row.get("verdict"))
    previous_summary = _parse_json_object(previous.get("summary"))
    incoming_summary = _parse_json_object(verdict_result.get("summary"))
    result_identity = incoming_summary.get("resolved_result_id")
    if (
        not result_identity
        or previous_summary.get("resolved_result_id") != result_identity
        or previous.get("engine_version") != verdict_result.get("engine_version")
    ):
        # A subset from a new experiment must not relabel old tests as current.
        verdict_tests = {}
    normalized_tests, verdict_blob = build_strategy_verdict_blob(verdict_result)
    merged_tests = dict(verdict_tests)
    merged_tests.update(normalized_tests)
    metrics["verdict_tests"] = merged_tests
    verdict_blob["tests"] = merged_tests

    # Recompute the overall status over the MERGED test set. The incoming
    # verdict may cover only a subset of tests (the tool lets callers select
    # them); without this recompute a passing subset overwrites an earlier
    # full-suite FAIL as the strategy's persisted overall verdict — that is
    # exactly how S05838 got a "pass" blob while its own merged tests still
    # showed sample_size FAIL (2026-07-04).
    merged_dict_tests = {k: v for k, v in merged_tests.items() if isinstance(v, dict)}
    overall = get_overall_verdict(merged_dict_tests)
    verdict_blob["status"] = overall
    statuses = [
        str(payload.get("status") or "pending").strip().lower()
        for payload in merged_dict_tests.values()
    ]
    summary = dict(verdict_blob["summary"]) if isinstance(verdict_blob.get("summary"), dict) else {}
    summary["overall"] = overall
    summary["pass_count"] = statuses.count("pass")
    summary["warn_count"] = statuses.count("warn")
    summary["fail_count"] = statuses.count("fail")
    verdict_blob["summary"] = summary
    updated_at = datetime.now(timezone.utc).isoformat()

    from forven.db import get_db

    with get_db() as conn:
        conn.execute(
            "UPDATE strategies SET metrics = ?, verdict = ?, updated_at = ? WHERE id = ?",
            (
                json.dumps(metrics),
                json.dumps(verdict_blob),
                updated_at,
                strategy_id,
            ),
        )
    return True


def _sandbox_runtime_type_for(strategy_type: str) -> str:
    """Resolve an agent-registered TYPE_NAME to the runtime the worker executes.

    Agent registrations are sandbox-only: the declared TYPE_NAME never enters the
    parent registry, only its ``imported__`` runtime does. Without this, an agent
    backtesting the candidate it just registered got an orphan error, so develop
    tasks could not check their own work before finishing.
    """
    normalized = str(strategy_type or "").strip()
    if not normalized or normalized.startswith("imported__"):
        return normalized
    from forven.strategies.registry import _TYPE_MAP

    if normalized in _TYPE_MAP:
        return normalized
    try:
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT runtime_type FROM strategies
                WHERE type = ? AND COALESCE(runtime_type, '') LIKE 'imported__%'
                ORDER BY created_at DESC LIMIT 1
                """,
                (normalized,),
            ).fetchone()
    except Exception:
        return normalized
    return str(row["runtime_type"]) if row and row["runtime_type"] else normalized


@register_tool(
    name="run_backtest",
    description=(
        # The old text promised "any strategy family ... accepted"; the engine
        # (correctly) rejects families with no registered runtime class as
        # orphans, and agents filed the mismatch as an infra bug (2026-07-06,
        # oi_expansion_momentum). The contract must match the gate.
        "Quick backtest of a strategy family with parameters you pass (asset + strategy_type + "
        "params); nothing needs saving first. For a saved strategy (an S-id) use "
        "forven_run_backtest. strategy_type must be a REGISTERED runtime family: "
        "a pre-built param family or a custom class registered under "
        "forven/strategies/custom/. A family with no registered class is rejected as "
        "an orphan (it would silently produce zero signals) — register the class "
        "first, or compose from known param families. Assigned researchers call create_hypothesis "
        "before this tool. Generation previews end before confirmation. Returns metrics "
        "(Sharpe, win rate, profit factor, max drawdown, "
        "fitness score) and a quick-screen preview listing the checks it would fail. "
        "For a new rule without a registered class, use strategy_type=rule_engine with params.spec. "
        "A spec has indicators [{id, kind, params}], entry_long and exit_long (or short) groups "
        "with logic='and' or 'or' and conditions [{left, op, right}]. Operands are price, volume, "
        "indicator names or numbers. Use operators such as >, <, crosses_above or crosses_below."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "asset": {"type": "string", "description": "Coin symbol: BTC, ETH, SOL, or other valid dataset symbol"},
            "timeframe": {"type": "string", "description": "Chart timeframe: 1m, 5m, 15m, 1h, 4h, 1d (default 1h)"},
            "strategy_type": {
                "type": "string",
                "description": (
                    "Strategy family name — a pre-built param family or a registered "
                    "custom class TYPE_NAME. Unregistered/invented family names are "
                    "rejected (no runtime class = zero signals)."
                ),
            },
            "params": {"type": "object", "description": "Strategy parameters dict — any params your strategy needs"},
            "compare_entry_filter": {
                "type": "boolean",
                "description": (
                    "For an internal two-market research assignment only. For an assigned discovery "
                    "challenge, use rule_engine on 4h with params={\"assigned_probe\":true} to replay "
                    "the assigned signal exactly. For a new filter, supply only params.spec. "
                    "The control removes the last condition of each active AND entry group "
                    "for the control. Test both versions at regular and doubled costs on the assigned "
                    "dates and markets. Omit bars, dates and as_of. Only the assigned primary market "
                    "can be registered, regardless of the result."
                ),
            },
            "bars": {"type": "integer", "description": "Number of bars to test. Defaults to the quick screen duration. Strategy creation excludes the independent confirmation period."},
            "start_date": {"type": "string", "description": "Optional inclusive UTC window start."},
            "end_date": {"type": "string", "description": "Optional inclusive UTC window end."},
            "as_of": {"type": "string", "description": "Optional point-in-time data cutoff."},
        },
        "required": ["asset", "strategy_type", "params"],
    },
)
def _tool_run_backtest(params: dict) -> str:
    """Run a strategy backtest."""
    try:
        from forven.strategies.backtest import backtest_strategy
        from forven.strategies.candidate_checks import candidate_window, creation_preview_time
        from forven.strategies.fitness import score_strategy

        if not isinstance(params, dict):
            return "Backtest error: invalid parameters payload"

        asset = params.get("asset")
        strategy_type = params.get("strategy_type")
        backtest_params = params.get("params")
        if not asset or not strategy_type or not isinstance(backtest_params, dict):
            return "Backtest error: asset, strategy_type, and params are required"
        from forven.symbols import normalize_symbol

        symbol_check = normalize_symbol(str(asset))
        if not symbol_check.ok and re.fullmatch(r"[A-Za-z0-9/_-]+", str(asset).strip()):
            return f"Backtest error: {symbol_check.reason}"
        if symbol_check.repaired:
            # A dataset id passed as the asset ("SUI/USDT-1h"): test the pair.
            asset = symbol_check.symbol
        strategy_type = _sandbox_runtime_type_for(str(strategy_type))

        # Use the strategy ID from task context, falling back to agent ID
        sid = _current_strategy_id_var.get()
        if not sid:
            sid = _current_agent_id_var.get() or "agent-backtest"

        timeframe = str(params.get("timeframe") or "1h").strip() or "1h"
        bars = params.get("bars")
        options = {"bars": bars, "start_date": params.get("start_date"), "end_date": params.get("end_date")}
        created = creation_preview_time()
        challenge = None
        if created:
            try:
                plan = require_declared_idea(_current_task_display_id_var.get())
                challenge = plan.experiment if plan else None
            except ValueError as exc:
                return f"Backtest error: {exc}"
        if challenge and (params.get("compare_entry_filter") is not True
                          or backtest_params.get("assigned_probe") is not True
                          or set(params) != {"asset", "timeframe", "strategy_type", "compare_entry_filter", "params"}):
            return "Backtest error: the frozen assignment permits only its exact paired assigned_probe request."
        as_of = params.get("as_of")
        if strategy_type == "rule_engine" and "assigned_probe" in backtest_params and not params.get("compare_entry_filter"):
            return "Backtest error: an assigned probe requires compare_entry_filter=true."
        if params.get("compare_entry_filter"):
            from forven.agents.context import _current_tools_context_var
            from forven.strategies.candidate_checks import compare_entry_filter
            from forven.strategy_creation import CREATION_AGENT_ID, paired_assignment, record_preview

            assignment = paired_assignment(str(_current_task_display_id_var.get() or "").strip())
            if (not created or not assignment or assignment[0] != symbol_check.symbol
                    or _current_agent_id_var.get() != CREATION_AGENT_ID
                    or _current_tools_context_var.get() != "develop"):
                return "Backtest error: comparison requires the assigned market in an internal two-market task."
            target, peer, lead = assignment
            replay = set(backtest_params) == {"assigned_probe"} and backtest_params["assigned_probe"] is True
            if replay and not lead["trials"]:
                return "Backtest error: this task has no assigned discovery challenge."
            if (strategy_type != "rule_engine" or (not replay and set(backtest_params) != {"spec"}) or as_of is not None
                    or any(value is not None for value in options.values())):
                return "Backtest error: supply only a rule_engine spec or the assigned probe and omit dates, bars and as_of."
            spec = backtest_params.get("spec")
            study = compare_entry_filter(
                spec, target=target, peer=peer, timeframe=timeframe, created=created,
                assigned=lead if replay else None,
            )
            if challenge:
                from forven.strategy_creation import challenge_report_complete

                # The audit log preserves only the first 500 characters. Prefix
                # the tool response without changing the signed report or its digest.
                complete = challenge_report_complete(_current_task_display_id_var.get(), study)
                study = {"ok": complete, **study}
                if challenge.registration_block:
                    study["registration_block"] = challenge.registration_block
            elif any("normal" in observations for observations in study["markets"].values()):
                if not record_preview(kind="entry_filter", trials=2, request={
                    **({"assigned_probe": lead} if replay else {}),
                    "spec": spec, "target": target, "peer": peer, "timeframe": timeframe,
                    "start": study["start"], "last_open": study["last_open"],
                }):
                    return "Backtest error: cannot verify the original assignment for this comparison."
            # The worker caps each output line separately. A single long
            # JSON line lost the second market and the replay parameters.
            return json.dumps(study, allow_nan=False, indent=1)
        if created:
            from forven.dataeng.coverage import canonical_market_symbol
            from forven.transition_evidence import evidence_timestamp

            asset = canonical_market_symbol(str(asset)) or asset
            options = candidate_window(asset, timeframe, created_at=created, **options)
            if as_of is not None:
                pin, requested = evidence_timestamp(created), evidence_timestamp(as_of)
                if not pin or not requested:
                    return "Backtest error: invalid preview timestamp"
                as_of = min(pin, requested).isoformat()
            else:
                as_of = created
        elif not bars and not params.get("start_date") and not params.get("end_date"):
            # No window asked for: test the quick screen's own window, so the
            # preview below matches what the pipeline will judge.
            from forven.evolution import _bars_for_validation_timeframe

            options["bars"] = _bars_for_validation_timeframe(timeframe)
        result = backtest_strategy(
            strategy_id=sid,
            asset=asset,
            strategy_type=strategy_type,
            params=backtest_params,
            timeframe=timeframe,
            persist_legacy_run=False,
            regime_gate=False,
            sync_strategy_state=False,
            as_of=as_of,
            **options,
        )

        if result.get("error"):
            return f"Backtest error: {result['error']}"
        if created:
            from forven.strategy_creation import record_backtest_preview

            record_backtest_preview(kind="run_backtest", result=result, request={
                "asset": asset, "strategy_type": strategy_type, "params": backtest_params,
                "timeframe": timeframe, "as_of": as_of, **options,
            })

        metrics = result.get("metrics", {})
        fitness = score_strategy(metrics)
        persisted = False
        result_id = None
        try:
            persisted, result_id = _persist_agent_backtest(
                strategy_id=str(sid),
                asset=str(asset),
                strategy_type=str(strategy_type),
                timeframe=timeframe,
                params=backtest_params,
                result=result,
                fitness=fitness,
                generation_preview=bool(created),
            )
        except Exception as exc:
            log.warning("Agent backtest persistence failed for %s: %s", sid, exc)

        from forven.strategies.candidate_checks import _effective_trades, quick_screen_preview

        screen, screen_failures = quick_screen_preview(metrics)
        return json.dumps({
            "result_id": result_id,
            "persisted": persisted,
            "window": f"{result.get('start_date') or '?'} to {result.get('end_date') or '?'}",
            "quick_screen_preview": screen,
            "quick_screen_failures": screen_failures,
            # A split backtest reports its OOS leg at the top level. A
            # fair-sample registration counts both legs on these same dates.
            **({"quick_screen_trades": _effective_trades(metrics)} if created and metrics else {}),
            "total_trades": metrics.get("total_trades", None if created else 0),
            "win_rate": f"{metrics.get('win_rate', 0):.1%}",
            "sharpe": metrics.get("sharpe", 0),
            "profit_factor": metrics.get("profit_factor", 0),
            "max_drawdown": f"{metrics.get('max_drawdown_pct', 0):.2%}",
            "total_return": f"{metrics.get('total_return_pct', 0):.2%}",
            "fitness": fitness,
            "avg_bars_held": metrics.get("avg_bars_held", 0),
        }, indent=2)
    except Exception as e:
        return f"Backtest failed: {e}"

# AI-01 review (2026-07-25): explicit, recorded decision about the ruleset —
# do not re-litigate this without reading the alternative that was rejected.
#
# `run_code` is a NUMERIC SCRATCHPAD, not an inspection tool. The AST guard it
# runs is `ast_guard`'s strategy-module allowlist, so `from forven.db import
# get_db`, `import sqlite3`, `import os`, `import pathlib` and friends are all
# rejected; pandas/numpy/scipy/sklearn arithmetic is what survives.
#
# The rejected alternative was to widen the import allowlist in the 'interactive'
# tools_context so the full-stack-engineer's diagnosis workflow could keep using
# run_code to poke at the live system. It was rejected because the widening it
# needs is exactly the capability set this system has already been burned by:
# `forven.db` in an LLM-authored script is a WRITE path to strategies/trades/
# settings, and an agent writing that table out-of-band (bypassing the approval
# gate) is a defect class this repo has shipped a fix for before. A sandbox that
# denies the network but hands the child the live database is not a sandbox.
#
# Diagnosis therefore uses the tools built for it — read_file, the log tools,
# and the read-only inspect/query tools — which are permission-gated and audited
# per call. The rejection message below names them so an agent that reaches for
# run_code out of habit redirects in one round instead of retrying.
#
# FOLLOW-UP (not this group's file): bot.py:596 still tells the full-stack
# engineer to use "run_code for diagnosis". That line should be dropped.
_RUN_CODE_SCOPE_HINT = (
    "run_code is a numeric scratchpad: only pandas/numpy/scipy/sklearn/pandas_ta, "
    "pure-computation stdlib and forven.strategies.base / .indicators / .composite / "
    ".builtin may be imported (no plain 'import forven', no inspect). "
    "It cannot inspect the system: use read_strategy_source for a strategy's code, "
    "read_file for workspace notes, and the log and status tools for the rest."
)


@register_tool(
    name="run_code",
    description=(
        "Execute Python code in a sandboxed subprocess with resource limits (30s CPU, 512MB RAM). "
        "Use for strategy-logic and numeric data analysis ONLY — this is a computation scratchpad, "
        "not a system-inspection tool (use read_file and the log/status tools for that). "
        "Outbound network access is denied and the child runs in a throwaway working directory. "
        "The source is statically scanned first: imports are restricted to an allowlist "
        "(pandas/numpy/scipy/sklearn/pandas_ta + pure-computation stdlib + forven.strategies.base, "
        ".indicators, .composite and .builtin) and dynamic-execution / filesystem primitives are "
        "rejected. Code that imports "
        "os, sqlite3, pathlib, requests or forven.db WILL be refused."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python code to execute"},
        },
        "required": ["code"],
    },
)
def _tool_run_code(code: str) -> str:
    """Execute Python code in sandbox with self-healing validation.

    If the code looks like a strategy class, run it through the self-healer first
    (lint + auto-fix + test harness). Otherwise, execute directly in sandbox.
    """
    # AI-01 (audit 2026-07-25): the AST guard used to run ONLY when the submitted
    # source looked like a strategy ("BaseStrategy"/"generate_signal" substring),
    # so any other LLM-authored Python — the common case for this tool — reached
    # the interpreter with NO static validation at all. The strategy heuristic
    # below chooses WHICH EXTRA validation runs; it must never decide WHETHER the
    # guard runs. Imported fresh from forven.sandbox.ast_guard so the tool always
    # gets the current ruleset (the guard was hardened for ANNOT-EVAL-1 the same
    # day). Not a complete trust boundary on its own — the subprocess isolation in
    # forven.sandbox.run_code is the real one — but it closes the obvious
    # os/eval/file-read/exfil one-liners before anything executes.
    #
    # The guard is UNCONDITIONAL and context-independent — see the scope note
    # above the decorator for why the ruleset is not widened per tools_context.
    from forven.sandbox.ast_guard import scan_source

    report = scan_source(code)
    if not report.ok:
        findings = "; ".join(
            f"line {f.lineno}: {f.message}" for f in report.findings[:5]
        )
        log.warning("run_code rejected by AST guard: %s", findings)
        return f"AST guard blocked execution: {findings}\n{_RUN_CODE_SCOPE_HINT}"

    # Check if this looks like strategy code
    is_strategy_code = "BaseStrategy" in code or "generate_signal" in code

    if is_strategy_code:
        try:
            from forven.selfheal import validate_strategy_code
            validation = validate_strategy_code(code)
            if validation["valid"]:
                return f"Strategy code validated successfully.\n{validation['execution_result']['stdout']}"
            else:
                output = "Strategy validation FAILED:\n"
                if validation["lint_issues"]:
                    output += f"Lint issues: {'; '.join(validation['lint_issues'][:5])}\n"
                exec_r = validation["execution_result"]
                # The harness prints its diagnostics (incl. the full exception
                # from generate_signal/instantiation) to STDOUT before exiting
                # non-zero; dropping stdout here left agents staring at a
                # truncated mystery ("type obje...") across five consecutive
                # register failures (2026-07-06 H01614 report).
                if exec_r.get("stdout"):
                    output += f"Harness output: {str(exec_r['stdout']).strip()[:1200]}\n"
                if exec_r["stderr"]:
                    output += f"Error: {exec_r['stderr'][:500]}\n"
                if validation["code"] != code:
                    output += "\nAuto-fixed code available (lint issues resolved)."
                return output
        except Exception as e:
            log.debug("Self-heal failed, falling back to direct execution: %s", e)

    # Direct sandbox execution
    from forven.sandbox import run_code
    result = run_code(code)
    output = result["stdout"]
    if result["stderr"]:
        output += f"\nSTDERR: {result['stderr']}"
    if result["timed_out"]:
        output += "\n(TIMED OUT)"
    if result["returncode"] != 0:
        output += f"\nExit code: {result['returncode']}"
    return output or "(no output)"

def _agent_registration_error(*, symbol: object = None) -> str | None:
    from forven.strategies.candidate_checks import validate_agent_registration

    reason = validate_agent_registration(
        str(_current_agent_id_var.get() or "").strip(),
        str(_current_task_display_id_var.get() or "").strip(),
        symbol=symbol,
    )
    return f"Error: {reason}" if reason else None


def _dead_market_error(symbol: object, timeframe: object) -> str | None:
    """Agent-facing error when a new strategy targets no market, or one whose data stopped for good."""
    from forven.creation_markets import non_market_reason
    from forven.dataeng.dead_markets import dead_market_error, dead_market_reason

    not_market = non_market_reason(symbol)
    if not_market:
        return f"Error: {not_market}."
    reason = dead_market_reason(symbol, timeframe)
    return f"Error: {dead_market_error(reason)}" if reason else None


def _resolve_idea_for_registration(raw_hypothesis_id: object) -> tuple[str | None, str | None]:
    """(canonical hypothesis id or None, agent-facing error or None)."""
    from forven.hypotheses import require_hypothesis
    from forven.strategies.candidate_checks import current_task_is_creation_task

    requested = str(raw_hypothesis_id or "").strip()
    if not requested:
        task_display_id = str(_current_task_display_id_var.get() or "").strip()
        if current_task_is_creation_task(task_display_id):
            return None, _MISSING_IDEA_ERROR
        return None, None
    try:
        hypothesis_id = str(require_hypothesis(requested)["id"])
        if error := declared_registration_error(_current_task_display_id_var.get(), hypothesis_id):
            return None, f"Error: {error}"
        return hypothesis_id, None
    except ValueError as exc:
        return None, f"Error: {exc}"


def _idea_suffix(hypothesis_id: str | None) -> str:
    return f" for idea {hypothesis_id}" if hypothesis_id else ""


@register_tool(
    name="register_strategy",
    description=(
        "Validate and register a new custom strategy type. Writes the Python module to the custom/ directory, "
        "validates it via lint + sandbox test, and reloads the registry so it's immediately available for "
        "backtesting via run_backtest. The code must extend BaseStrategy from forven.strategies.base and "
        "export STRATEGY_CLASS and TYPE_NAME. Implement name/asset/strategy_type/default_params as properties "
        "or class attributes; generate_signal(df) must return a scalar Signal for the latest bar. Use "
        "generate_signals(df) for aligned vectorized output: DirectionalSignals or an entry/exit "
        "Series tuple (a four-Series directional tuple is also accepted). Do not return a single "
        "Series. Pass the hypothesis_id of the idea the strategy tests."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Full Python source code of the strategy module. Must import and extend BaseStrategy, implement generate_signal(df) returning a scalar Signal for the latest bar, and export module-level STRATEGY_CLASS and TYPE_NAME. Prefer inheriting BaseStrategy.__init__; an override must accept (strategy_id, params=None) and call super()."},
            "type_name": {"type": "string", "description": "Unique type name for the strategy (e.g., 'fisher_momentum', 'qqe_trend'). Alphanumeric and underscores only."},
            "hypothesis_id": {"type": "string", "description": _HYPOTHESIS_ID_DESCRIPTION},
            "cited_skills": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Names of learned quant skills (from the LEARNED KNOWLEDGE context block) that informed this design. Cited skills get their confidence adjusted when this strategy later graduates or dies, so cite honestly — only skills you actually applied.",
            },
            "parent_strategy_id": {"type": "string", "description": _PARENT_STRATEGY_ID_DESCRIPTION},
        },
        "required": ["code", "type_name"],
    },
    permissions={"role:strategy-developer", None},
)
def _tool_register_strategy(params: dict) -> str:
    """Validate, save to custom/ directory, and register a new strategy type."""
    from pathlib import Path

    from forven.strategy_creation import PairedMarketError

    started_at = time.monotonic()
    code = params.get("code", "")
    type_name = params.get("type_name", "")
    if not code or not type_name:
        return "Error: 'code' and 'type_name' are required"

    if not type_name.replace("_", "").isalnum():
        return "Error: type_name must be alphanumeric with underscores only"

    registration_error = _agent_registration_error()
    if registration_error:
        return registration_error
    hypothesis_id, idea_error = _resolve_idea_for_registration(params.get("hypothesis_id"))
    if idea_error:
        return idea_error
    try:
        if current_challenge(_current_task_display_id_var.get()):
            return "Error: register the frozen primary with forven_create_strategy and its exact prototype_params."
    except ValueError as exc:
        return f"Error: {exc}"
    provenance = _current_candidate_provenance()
    # Check lineage before the module is written: a rejected parent must not
    # leave a saved file that blocks a corrected retry under the same type_name.
    parent_strategy_id = str(params.get("parent_strategy_id") or "").strip() or None
    with get_db() as conn:
        lineage_error = parent_strategy_lineage_error(conn, parent_strategy_id)
    if lineage_error:
        return f"Error: {lineage_error}"

    # Validate strategy code via self-healer (lint + sandbox test harness)
    try:
        from forven.selfheal import validate_strategy_code
        result = validate_strategy_code(code)
        if not result["valid"]:
            return _format_strategy_validation_failure(result, code)
        # Use the (possibly auto-fixed) code
        final_code = result.get("code") or code
    except Exception as e:
        return f"Validation error: {e}"

    # Save to custom/ directory
    import os
    custom_dir = os.path.join(os.path.dirname(__file__), "..", "strategies", "custom")
    os.makedirs(custom_dir, exist_ok=True)

    # Ensure __init__.py exists
    init_path = os.path.join(custom_dir, "__init__.py")
    if not os.path.exists(init_path):
        with open(init_path, "w", encoding="utf-8") as f:
            f.write('"""Custom strategies — agent-generated modules."""\n')

    filepath = os.path.join(custom_dir, f"{type_name}.py")
    try:
        with open(filepath, "x", encoding="utf-8") as f:
            f.write(final_code)
    except FileExistsError:
        return f"Error: strategy module '{type_name}' already exists; use a unique type_name"

    # Intake validates the file in the sandbox worker and moves it to imported/;
    # it never enters this process's registry. REG-RACE-1: do NOT reset the
    # registry here — that emptied it for every live strategy until a ~30s
    # rediscovery, and the scanner dropped their entries and exit checks.
    try:
        from forven.strategies.registry import discover, _TYPE_MAP
        from forven.strategies.intake import register_custom_strategy_file

        registration = register_custom_strategy_file(
            file_path=filepath,
            source="agent_register",
            hypothesis_id=hypothesis_id,
            # Write the origin task atomically with the strategy row so a crash
            # between creation and the _persist_strategy_provenance backfill below
            # can't orphan the creation task from its strategy.
            origin_task_id=provenance.get("origin_task_id"),
            parent_strategy_id=parent_strategy_id,
        )
        registered_strategy_id = str(registration.get("strategy_id") or "").strip()
        runtime_type = str(registration.get("runtime_type") or type_name).strip()
        if registration.get("sandbox_only"):
            # Intake deliberately moves agent source to imported/ and keeps its
            # class OUT of the trusted parent map. Its durable container and
            # namespaced runtime are the registration result, not a warning.
            if not registered_strategy_id or not runtime_type.startswith("imported__"):
                return "Error: sandbox intake did not return a strategy container and isolated runtime."
        else:
            discover()
            if type_name not in _TYPE_MAP:
                return f"Error: type '{type_name}' was not registered; inspect the intake result before retrying."
        current_strategy_id = str(_current_strategy_id_var.get() or "").strip()
        target_strategy_id = registered_strategy_id or current_strategy_id
        if target_strategy_id:
            with get_db() as conn:
                conn.execute(
                    """
                    UPDATE strategies
                    SET runtime_type = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (runtime_type, datetime.now(timezone.utc).isoformat(), target_strategy_id),
                )
            _persist_strategy_provenance(target_strategy_id, provenance)
            cited_skills = params.get("cited_skills")
            _persist_task_strategy_link(
                target_strategy_id,
                cited_skills if isinstance(cited_skills, list) else [],
            )
        if registered_strategy_id:
            trade_note = _candidate_trade_gate(
                registered_strategy_id,
                started_at=started_at,
                untestable_reason=str(registration.get("untestable_reason") or "").strip() or None,
            )
            if trade_note.startswith("Error:"):
                return trade_note
            return (
                f"Strategy type '{type_name}' registered successfully as "
                f"{registered_strategy_id}{_idea_suffix(hypothesis_id)}.{trade_note}"
            )
        return (
            f"Strategy type '{type_name}' registered successfully{_idea_suffix(hypothesis_id)}, "
            "but no strategy container id was returned."
        )
    except PairedMarketError as exc:
        # Intake restores a refused module. Remove this call's unchanged draft
        # so automatic intake cannot later register it without its task link.
        draft = Path(filepath)
        if draft.is_file() and not draft.is_symlink() and draft.read_text(encoding="utf-8") == final_code:
            draft.unlink()
        return f"Error: {exc}"
    except Exception as e:
        return f"File saved but registry reload failed: {e}. The strategy may still work on next restart."


@register_tool(
    name="lint_code",
    description="Lint Python code with ruff and return issues. Also attempts auto-fix.",
    input_schema={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python code to lint"},
        },
        "required": ["code"],
    },
)
def _tool_lint_code(code: str) -> str:
    """Lint Python code with ruff."""
    from forven.sandbox import lint_code
    result = lint_code(code)
    if result["passed"]:
        return "Code passed linting (no issues)."
    issues = "\n".join(result["issues"][:20])
    output = f"Lint issues found:\n{issues}"
    if result["fixed_code"]:
        output += f"\n\nAuto-fixed code:\n```python\n{result['fixed_code'][:3000]}\n```"
    return output

@register_tool(
    name="optimize_strategy",
    description=(
        "Optimize a saved strategy's parameters with Forven's own grid (grid search + walk-forward), "
        "reading its search space from the strategy. Returns best params and validation status. "
        "To search ranges you choose on a specific dataset, use forven_run_optimization."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "string", "description": "Strategy ID to optimize"},
            "asset": {"type": "string", "description": "Coin symbol (optional, auto-detected)"},
            "strategy_type": {"type": "string", "description": "Strategy type (optional, auto-detected)"},
        },
        "required": ["strategy_id"],
    },
)
def _tool_optimize_strategy(params: dict) -> str:
    """Run parameter optimization on a strategy."""
    from forven.strategies.candidate_checks import candidate_window, creation_preview_time
    from forven.strategies.optimizer import optimize_strategy

    options = {}
    try:
        if created := creation_preview_time():
            plan = require_declared_idea(_current_task_display_id_var.get())
            if plan and plan.experiment:
                return "Optimization error: parameter search is outside this frozen discovery comparison."
            row, _ = _load_strategy_context(params["strategy_id"])
            # The optimizer resolves both fields from the strategy if either is absent.
            market = params.get("asset") if params.get("strategy_type") and params.get("asset") else row.get("symbol")
            if not market:
                return "Optimization error: a known market is required for a generation preview"
            timeframe = str(row.get("timeframe") or "1h")
            options = candidate_window(market, timeframe, created_at=created)
            options.update(timeframe=timeframe, as_of=created)
    except Exception as exc:
        return f"Optimization error: {exc}"
    result = optimize_strategy(
        strategy_id=params["strategy_id"],
        asset=params.get("asset"),
        strategy_type=params.get("strategy_type"),
        **options,
    )
    if result.get("error"):
        return f"Optimization error: {result['error']}"
    feedback = json.dumps({
        "best_params": result["best_params"],
        "best_fitness": result["best_fitness"],
        "wfa_verdict": result["wfa_verdict"],
        "validated": result["validated"],
        "top_results": [
            {"params": r["params"], "fitness": r["fitness"]}
            for r in result.get("top_results", [])
        ],
    }, indent=2)
    if created:
        from forven.strategy_creation import record_preview, record_selection_end
        from forven.transition_evidence import is_nonresult_validation_row

        # Unlike forven_run_optimization, this local grid has no result row.
        if result.get("ok") is not False and not is_nonresult_validation_row(result.get("best_metrics"), result):
            record_selection_end(timeframe, options["end_date"])
            record_preview(kind="optimize_strategy", trials=result.get("n_trials") or 1, request={
                "strategy_id": params["strategy_id"], "asset": result.get("asset") or market,
                "strategy_type": result.get("strategy_type") or params.get("strategy_type"), **options,
            })
    return feedback


# Forven availability cache — avoid repeated health checks that waste time
_backtesting_available: bool | None = None
_backtesting_checked_at: float = 0
_BACKTESTING_SUCCESS_CACHE_TTL = 90  # seconds
_BACKTESTING_FAILURE_CACHE_TTL = 8   # seconds


def _check_backtesting_available() -> bool:
    """Check Forven availability with short failure TTL for quick recovery."""
    global _backtesting_available, _backtesting_checked_at
    import time as _time
    now = _time.monotonic()
    ttl = (
        _BACKTESTING_SUCCESS_CACHE_TTL
        if _backtesting_available
        else _BACKTESTING_FAILURE_CACHE_TTL
    )
    if _backtesting_available is not None and (now - _backtesting_checked_at) < ttl:
        return _backtesting_available
    from forven.backtesting import is_available
    _backtesting_available = is_available()
    _backtesting_checked_at = now
    return _backtesting_available


_BACKTESTING_FALLBACK_MSG = (
    "Forven Backtesting is not reachable. Do NOT debug connectivity — "
    "use your local tools instead: run_backtest, optimize_strategy, "
    "list_local_datasets. These provide equivalent backtesting capabilities."
)




# Certified strategy families that don't require rule-blob configuration
CERTIFIED_STRATEGY_FAMILIES = {
    "stochastic", "stoch", "williams_r", "wr", "rsi", "rsi_momentum",
    "ema_cross", "ema", "macd", "bb", "bollinger", "atr", "adx", "orb"
}


def _is_certified_strategy_family(strategy_type: str, strategy_name: str = "") -> bool:
    """Check if the strategy TYPE resolves to a known param family.

    Certified families use built-in indicators and don't require rule-blob
    configuration (indicators, entry_conditions, exit_conditions, filters).

    PARAMS-1: uses the server's canonical exact/longest-prefix family resolution
    — the old SUBSTRING match against a hand list ('ema', 'bb', 'wr', ...)
    misrouted novel composites whose name merely CONTAINED a token (e.g.
    'taker_ema_cross_inflection_v2') into the certified branch, silently
    dropping their rule-blob configuration. The strategy NAME is deliberately
    no longer consulted: names embed asset/type/id fragments and were pure
    false-positive surface.
    """
    try:
        from forven.strategies.params import is_known_strategy_family

        return is_known_strategy_family(strategy_type)
    except Exception:
        # Fallback: exact-token match only (never substring).
        strategy_type_lower = str(strategy_type or "").lower().strip()
        return strategy_type_lower in CERTIFIED_STRATEGY_FAMILIES

_DATASET_TOOLS = frozenset({"forven_run_backtest", "forven_run_optimization", "forven_run_verdict"})


def _dataset_id_error(dataset_id: object) -> str | None:
    """Agent-facing error for a dataset_id that names no market Forven has data for.

    The backend turns any word into a symbol and asks Binance for it, so a
    post-mortem that passed dataset_id "list" queued a backtest on LIST/USDT
    that could only fail (2026-10-28 T91454). Checked against the same catalog
    list_local_datasets shows; when that catalog cannot be read, nothing is
    refused here.
    """
    import importlib

    from forven.symbols import normalize_symbol, parse_dataset_id

    raw = str(dataset_id or "").strip()
    if not raw:
        return "Error: dataset_id is required; pick one from list_local_datasets."
    try:
        rows = importlib.import_module("forven.api_domains.data").get_datasets_stub()
    except Exception:
        return None
    rows = [row for row in rows or [] if isinstance(row, dict)]
    if not rows or any(str(row.get("id") or "").strip() == raw for row in rows):
        return None
    symbol_part, _timeframe = parse_dataset_id(raw)
    check = normalize_symbol(symbol_part)
    if not check.ok:
        return (
            f"Error: '{raw}' is not a dataset id ({check.reason}). "
            "Pick a dataset_id from list_local_datasets."
        )
    base = check.symbol.split("/")[0]
    known_bases = set()
    for row in rows:
        known = normalize_symbol(str(row.get("symbol") or ""))
        if known.ok:
            known_bases.add(known.symbol.split("/")[0])
    if base not in known_bases:
        return (
            f"Error: Forven has no data for {check.symbol} (from dataset_id '{raw}'). "
            "Pick a dataset_id from list_local_datasets, or fetch the market first with "
            "fetch_exchange_data if it really exists."
        )
    return None


def _http_error_hint(tool_name: str, status_code: object, params: dict) -> str:
    """What to do next after a 404, so the agent does not retry the same call."""
    if status_code != 404:
        return ""
    if tool_name == "forven_run_verdict":
        return (
            f" No backtest of {params.get('strategy_id')} on {params.get('dataset_id')} is recorded yet: "
            "run forven_run_backtest on that dataset first, then the verdict."
        )
    if tool_name == "forven_get_results":
        return " Pass the result_id that forven_run_backtest returned, not a strategy id."
    return ""


def _generation_dataset_window(params: dict, options: dict, created_at: str) -> tuple[str, str, dict]:
    """Match the route's dataset and interval precedence before choosing a reserve."""
    from forven.api_core import _get_strategy_row_by_id
    from forven.backtest_dataset_ids import resolve_backtest_dataset
    from forven.strategies.candidate_checks import candidate_window

    dataset = resolve_backtest_dataset(params["dataset_id"])
    if dataset.error:
        raise ValueError(dataset.error)
    timeframe = str(params.get("timeframe") or "").strip() or dataset.timeframe
    if not timeframe:
        strategy = _get_strategy_row_by_id(params["strategy_id"]) or {}
        timeframe = str(strategy.get("timeframe") or "1h")
    window = candidate_window(
        dataset.symbol, timeframe, created_at=created_at, bars=options.get("bars"),
        start_date=options.get("start_date"), end_date=options.get("end_date"),
    )
    return dataset.symbol, timeframe, window


def _check_generation_result(result_id: str, created_at: str) -> str:
    """A result lookup or verdict cannot become an undated preview."""
    from forven.gauntlet.preview import generation_calendar
    from forven.strategy_creation import record_selection_end

    with get_db() as conn:
        row = conn.execute(
            "SELECT symbol, timeframe, end_date, result_type FROM backtest_results "
            "WHERE result_id=? AND deleted_at IS NULL", (result_id,),
        ).fetchone()
    if row and row["result_type"] in ("backtest", "optimization") and row["symbol"]:
        calendar = generation_calendar(row["symbol"], row["timeframe"], created_at=created_at)
        if calendar.contains_screen(row["timeframe"], row["end_date"]):
            record_selection_end(row["timeframe"], row["end_date"])
            return row["end_date"]
    raise ValueError("This task can only review results ending before independent confirmation")


def _tool_backtesting(tool_name: str, params: dict) -> str:
    """Execute a Forven Backtesting tool. Routes to the backtesting client."""
    from forven.backtesting import get_client

    try:
        challenge = current_challenge(_current_task_display_id_var.get())
        if challenge:
            if tool_name != "forven_create_strategy":
                return "The frozen comparison permits only the assigned paired run_backtest before registration."
            if params.get("parent_strategy_id"):
                return json.dumps({"error": "A parent strategy was not assigned to this comparison."})
            challenge.check_candidate(
                params.get("strategy_type"), params.get("params"), params.get("symbol"), params.get("timeframe"),
            )
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    # The assigned registration is always local. Do not probe a remote API
    # before the worker client's loopback and operator-access checks.
    if not challenge and not _check_backtesting_available():
        return _BACKTESTING_FALLBACK_MSG

    if tool_name in _DATASET_TOOLS:
        dataset_error = _dataset_id_error(params.get("dataset_id"))
        if dataset_error:
            return dataset_error

    client = get_client()

    try:
        from forven.strategies.candidate_checks import creation_preview_time

        created = creation_preview_time() if tool_name != "forven_create_strategy" else None
        if created:
            require_declared_idea(_current_task_display_id_var.get())
        if tool_name == "forven_create_strategy":
            started_at = time.monotonic()
            strategy_type = params.get("strategy_type") or params.get("type", "backtest")
            strategy_name = params.get("name", "")
            registration_error = _agent_registration_error(symbol=params.get("symbol") or "")
            if registration_error:
                return json.dumps({"error": registration_error})
            hypothesis_id, idea_error = _resolve_idea_for_registration(params.get("hypothesis_id"))
            if idea_error:
                return json.dumps({"error": idea_error})
            dead_error = _dead_market_error(params.get("symbol"), params.get("timeframe") or "1h")
            if dead_error:
                return json.dumps({"error": dead_error})
            provenance = None if challenge else _current_candidate_provenance()
            parent_strategy_id = str(params.get("parent_strategy_id") or "").strip() or None

            # Check if this is a certified strategy family that doesn't need rule-blobs
            if _is_certified_strategy_family(strategy_type, strategy_name):
                # Certified families: only send core fields, NOT rule-blobs
                result = client.create_strategy(
                    name=params["name"],
                    type=strategy_type,
                    hypothesis_id=hypothesis_id,
                    notes=params.get("notes", ""),
                    params=params.get("params"),
                    symbol=params.get("symbol", ""),
                    timeframe=params.get("timeframe", "1h"),
                    parent_strategy_id=parent_strategy_id,
                )
            else:
                # Custom strategies: send full rule-blob configuration
                result = client.create_strategy(
                    name=params["name"],
                    type=strategy_type,
                    hypothesis_id=hypothesis_id,
                    indicators=params.get("indicators"),
                    entry_conditions=params.get("entry_conditions"),
                    exit_conditions=params.get("exit_conditions"),
                    filters=params.get("filters"),
                    notes=params.get("notes", ""),
                    params=params.get("params"),
                    symbol=params.get("symbol", ""),
                    timeframe=params.get("timeframe", "1h"),
                    parent_strategy_id=parent_strategy_id,
                )
            # Ensure consistent ID return format for backward compatibility
            if isinstance(result, dict) and "id" not in result and "strategy_id" in result:
                result["id"] = result["strategy_id"]
            if isinstance(result, dict):
                created_id = str(result.get("id") or result.get("strategy_id") or "")
                # The scheduled local writer already bound the authoring receipt.
                if provenance is not None:
                    _persist_strategy_provenance(created_id, provenance)
                # Link the running creation task as register_strategy does: the
                # runner only counts a creation task as successful once linked.
                cited_skills = params.get("cited_skills")
                _persist_task_strategy_link(created_id, cited_skills if isinstance(cited_skills, list) else [])
                reason = result.get("untestable_reason")
                if challenge:
                    # The local writer requires a verified pre-registration check. Never
                    # spend a tenth preview or apply the generic variant-retry protocol.
                    if not created_id or not result.get("trade_check") or reason:
                        return json.dumps({"error": "The assigned registration did not supply its trade check. Stop."})
                    trade_note = result["trade_check"]
                elif reason and require_declared_idea(_current_task_display_id_var.get()):
                    trade_note = _candidate_trade_gate(created_id, started_at=started_at, untestable_reason=reason)
                else:
                    trade_note = _candidate_trade_gate(created_id, started_at=started_at)
                if trade_note.startswith("Error:"):
                    return json.dumps({"error": trade_note})
                if trade_note:
                    result["trade_check"] = trade_note.strip()
        elif tool_name == "forven_run_backtest":
            overrides, run_options = _split_backtest_run_options(params)
            timeframe = params.get("timeframe")
            if created:
                from forven.api_core import get_settings
                from forven.db import kv_get

                # The remote compatibility route currently discards the requested dates.
                if kv_get("forven:settings", {}).get("remote_engine_enabled"):
                    return "Use run_backtest for a dated local preview during strategy creation."
                _, timeframe, window = _generation_dataset_window(params, run_options, created)
                run_options.update(window)
                settings = get_settings()
                run_options.setdefault("fee_bps", settings.get("backtest_fee_bps", 4.5))
                run_options.setdefault("slippage_bps", settings.get("backtest_slippage_bps", 2.0))
            result = client.run_backtest(
                strategy_id=params["strategy_id"],
                dataset_id=params["dataset_id"],
                parameters=overrides,
                fee_bps=run_options.get("fee_bps", 4.5),
                slippage_bps=run_options.get("slippage_bps", 2.0),
                start_date=run_options.get("start_date"),
                end_date=run_options.get("end_date"),
                bars=run_options.get("bars"),
                # No "1h" default: a sent timeframe beats the dataset id's, so an
                # omitted one must stay None for the route to resolve it.
                timeframe=timeframe,
                request_source="agent_tool",
                origin_agent_id=str(_current_agent_id_var.get() or "").strip() or None,
                origin_task_id=str(_current_task_display_id_var.get() or "").strip() or None,
            )
            if created and isinstance(result, dict) and not result.get("error"):
                from forven.strategy_creation import record_backtest_preview

                record_backtest_preview(kind=tool_name, result=result, request={
                    "strategy_id": params["strategy_id"], "dataset_id": params["dataset_id"],
                    "parameters": overrides, "timeframe": timeframe, **run_options,
                })
            result = _summarize_backtest_payload(result, creation=bool(created))
        elif tool_name == "forven_run_optimization":
            parameter_ranges = params.get("parameter_ranges")
            if not isinstance(parameter_ranges, dict):
                parameter_ranges = {}
            options = {}
            if created:
                from forven.strategy_creation import record_selection_end

                market, timeframe, window = _generation_dataset_window(params, params, created)
                options = dict(symbol=market, timeframe=timeframe, start=window["start_date"], end=window["end_date"])
                # The worker can finish after this task. Reserve the dates at submission.
                record_selection_end(timeframe, window["end_date"])
            result = client.run_optimization(
                strategy_id=params["strategy_id"],
                dataset_id=params["dataset_id"],
                parameter_ranges=parameter_ranges,
                objective=params.get("objective", "sharpe_ratio"),
                n_trials=params.get("n_trials", 50),
                **options,
            )
        elif tool_name == "forven_run_verdict":
            result = client.run_verdict(
                strategy_id=params["strategy_id"],
                dataset_id=params["dataset_id"],
                tests=params.get("tests"),
            )
            if created:
                _check_generation_result((result.get("summary") or {}).get("resolved_result_id"), created)
            try:
                # A selection-only preview cannot replace a saved strategy's
                # measured verdict, even when its own dates were verified.
                persisted = not created and _persist_agent_verdict(
                    str(params["strategy_id"]),
                    result if isinstance(result, dict) else {},
                )
                if isinstance(result, dict):
                    result["persisted_strategy_metrics"] = bool(persisted)
            except Exception as exc:
                log.warning(
                    "Agent verdict persistence failed for %s: %s",
                    params.get("strategy_id"),
                    exc,
                )
        elif tool_name == "forven_get_results":
            if created:
                from forven.gauntlet.preview import verify_preview_end

                permitted_end = _check_generation_result(params["result_id"], created)
            result = client.get_results(
                result_id=params["result_id"],
                include_trades=params.get("include_trades", False),
                include_equity_curve=params.get("include_equity_curve", False),
            )
            if created:
                # Remote result lookup may return a different run with the same ID.
                verify_preview_end({**result, "end_date": result.get("end") or result.get("end_date")}, permitted_end)
        else:
            return f"Unknown backtesting tool: {tool_name}"

        # Truncate large results
        output = json.dumps(result, indent=2)
        if len(output) > 8000:
            output = output[:8000] + "\n... (truncated)"
        return output

    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code if e.response is not None else "?"
        detail = ""
        if e.response is not None:
            try:
                payload = e.response.json()
                if isinstance(payload, dict):
                    detail = str(payload.get("detail") or "").strip()
                elif payload is not None:
                    detail = str(payload).strip()
            except Exception:
                detail = str(e.response.text or "").strip()
        hint = _http_error_hint(tool_name, status_code, params)
        if detail:
            return f"Backtesting tool error ({tool_name}): HTTP {status_code} - {detail}{hint}"
        return f"Backtesting tool error ({tool_name}): HTTP {status_code}{hint}"
    except Exception as e:
        if challenge:
            return json.dumps({"error": str(getattr(e, "detail", e))[:400]})
        return f"Backtesting tool error ({tool_name}): {e}"


# ── Register Forven Backtesting tools (routed through _tool_backtesting) ──

_BACKTEST_TRADES_SHOWN = 3


_BACKTEST_RUN_OPTION_KEYS = ("start_date", "end_date", "bars", "fee_bps", "slippage_bps")
_BACKTEST_RUN_OPTION_ALIASES = {"start": "start_date", "end": "end_date"}


def _split_backtest_run_options(params: dict) -> tuple[dict | None, dict]:
    """Separate run options (window, costs) from strategy parameter overrides.

    Agents put start_date/end_date/bars inside ``parameters``, where they became
    strategy params nothing reads: the run silently kept the stored window and
    looked like an out-of-sample test that never happened (#163583, #163694,
    #163943). A top-level value wins over one found in ``parameters``.
    """
    raw = params.get("parameters")
    overrides = dict(raw) if isinstance(raw, dict) else {}
    options: dict = {}
    for key in list(overrides):
        name = _BACKTEST_RUN_OPTION_ALIASES.get(key, key)
        if name in _BACKTEST_RUN_OPTION_KEYS:
            value = overrides.pop(key)
            if value not in (None, ""):
                options[name] = value
    for key in _BACKTEST_RUN_OPTION_KEYS:
        if params.get(key) not in (None, ""):
            options[key] = params[key]
    return (overrides or None), options


def _summarize_backtest_payload(result: object, *, creation: bool = False) -> object:
    """Put a backtest's metrics first and keep only its last few trades.

    The full trade list came first and agents read only the first 5,000
    characters of a tool result, so most results reached them without any
    metrics (2026-10: 29 of 721 showed a Sharpe).
    """
    if not isinstance(result, dict):
        return result
    trades = result.get("trades")
    metrics = result.get("metrics")
    summary: dict = {}
    if isinstance(metrics, dict):
        from forven.strategies.candidate_checks import _effective_trades, quick_screen_preview

        if creation:
            summary["quick_screen_trades"] = _effective_trades(metrics)
        summary["metrics"] = metrics
        screen, screen_failures = quick_screen_preview(metrics)
        if screen:
            summary["quick_screen_preview"] = screen
            summary["quick_screen_failures"] = screen_failures
    for key, value in result.items():
        if key not in ("metrics", "trades", "equity_curve"):
            summary[key] = value
    if isinstance(trades, list):
        summary["trade_count"] = len(trades)
        summary["last_trades"] = trades[-_BACKTEST_TRADES_SHOWN:]
    return summary


def _make_jbt_handler(name: str):
    """Create a handler that delegates to _tool_backtesting with a fixed tool name."""
    def handler(params: dict) -> str:
        return _tool_backtesting(name, params)
    return handler


register_tool(
    name="forven_create_strategy",
    description=(
        "Create a tradable strategy from an existing Forven strategy family (e.g. orb, macd, "
        "rsi_momentum, ema_cross, bollinger, stochastic, williams_r) with your params. The type must be "
        "backed by a registered runtime class; anything else is rejected with HTTP 422 and nothing is "
        "created. To vary a sibling's parameters, pass that sibling's strategy type. For new logic, write "
        "a strategy module and call register_strategy, which creates the strategy itself."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Unique strategy name"},
            "hypothesis_id": {"type": "string", "description": _HYPOTHESIS_ID_DESCRIPTION},
            "strategy_type": {
                "type": "string",
                "description": (
                    "Existing strategy family backed by a registered runtime class, e.g. orb, macd, "
                    "rsi_momentum, ema_cross, bollinger, stochastic, williams_r. Unregistered types "
                    "are rejected; use register_strategy for new logic."
                ),
            },
            "symbol": {"type": "string", "description": "Trading symbol, e.g. BTC/USDT"},
            "timeframe": {"type": "string", "description": "Chart timeframe: 1m, 5m, 15m, 1h, 4h, 1d"},
            "params": {"type": "object", "description": "Parameters for this family. Unknown rule-blob params and invalid values are rejected."},
            "notes": {"type": "string", "description": "Notes explaining the strategy logic"},
            "parent_strategy_id": {"type": "string", "description": _PARENT_STRATEGY_ID_DESCRIPTION},
        },
        "required": ["name", "strategy_type", "symbol", "params"],
    },
    permissions={"role:strategy-developer", None},
)(_make_jbt_handler("forven_create_strategy"))

register_tool(
    name="forven_run_backtest",
    description=(
        "Backtest a saved strategy (strategy_id) on a dataset (dataset_id from list_local_datasets) "
        "with realistic fees (4.5 bps) and slippage (2 bps). Returns full performance metrics: "
        "Sharpe, Sortino, win rate, profit factor, max drawdown, total return, trade count. "
        "For a quick test of a family and params without saving, use run_backtest."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "string", "description": "Strategy ID to test"},
            "dataset_id": {"type": "string", "description": "Dataset ID to test on"},
            "timeframe": {
                "type": "string",
                "description": (
                    "Chart timeframe override: 1m, 5m, 15m, 1h, 4h, 1d. Omit it to use the "
                    "dataset id's timeframe, else the strategy's stored one."
                ),
            },
            "parameters": {"type": "object", "description": "Optional strategy parameter overrides"},
            "fee_bps": {"type": "number", "description": "Fee in basis points (default 4.5, Hyperliquid taker)"},
            "slippage_bps": {"type": "number", "description": "Slippage in basis points (default 2.0)"},
            "start_date": {
                "type": "string",
                "description": "Window start, YYYY-MM-DD. Omit for the standard backtest window.",
            },
            "end_date": {"type": "string", "description": "Window end, YYYY-MM-DD."},
            "bars": {"type": "integer", "description": "Number of most recent bars to test instead of a date window."},
        },
        "required": ["strategy_id", "dataset_id"],
    },
)(_make_jbt_handler("forven_run_backtest"))

register_tool(
    name="forven_run_optimization",
    description=(
        "Optimize a saved strategy over parameter ranges you choose, on one dataset (dataset_id from "
        "list_local_datasets), using Optuna. Max 200 trials. Returns best parameters and metric "
        "improvement. To use the strategy's own search space with walk-forward checks, use "
        "optimize_strategy."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "string", "description": "Strategy ID to optimize"},
            "dataset_id": {"type": "string", "description": "Dataset ID"},
            "timeframe": {"type": "string", "description": "Chart timeframe: 1m, 5m, 15m, 1h, 4h, 1d (default 1h)"},
            "parameter_ranges": {"type": "object", "description": "Param ranges e.g. {'sma_window': [10, 50]}"},
            "objective": {"type": "string", "description": "Metric: sharpe_ratio, total_return, sortino_ratio, calmar_ratio"},
            "n_trials": {"type": "integer", "description": "Number of trials (default 50, max 200)"},
        },
        "required": ["strategy_id", "dataset_id", "parameter_ranges"],
    },
)(_make_jbt_handler("forven_run_optimization"))

register_tool(
    name="forven_run_verdict",
    description=(
        "Run the backtesting verdict engine to validate a strategy. Tests: sample_size, "
        "statistical_significance, walk_forward, monte_carlo, parameter_stability, "
        "cost_stress, regime_performance. Returns pass/warn/fail per test."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "string", "description": "Strategy ID to validate"},
            "dataset_id": {"type": "string", "description": "Dataset ID"},
            "tests": {"type": "array", "description": "Specific tests to run (default all)", "items": {"type": "string"}},
        },
        "required": ["strategy_id", "dataset_id"],
    },
)(_make_jbt_handler("forven_run_verdict"))

register_tool(
    name="forven_get_results",
    description="Get detailed results from a Forven backtest, including optional trade list and equity curve.",
    input_schema={
        "type": "object",
        "properties": {
            "result_id": {"type": "string", "description": "Result ID to retrieve"},
            "include_trades": {"type": "boolean", "description": "Include individual trades (default false)"},
            "include_equity_curve": {"type": "boolean", "description": "Include equity curve (default false)"},
        },
        "required": ["result_id"],
    },
)(_make_jbt_handler("forven_get_results"))

