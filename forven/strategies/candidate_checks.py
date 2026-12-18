"""Registration-time checks for agent-created strategy candidates."""

from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from forven.db import get_db

log = logging.getLogger(__name__)

# Task types whose registrations the runner holds to a candidate: a strategy
# creation task must end with a registered strategy. develop_candidate is the
# retired crucible type, kept so tasks in flight at the cutover still resolve.
CREATION_TASK_TYPES = frozenset({"generate_strategies", "develop_candidate"})

# The quick screen's trade floor when the pipeline config cannot be read.
_FALLBACK_MIN_TRADES = 20
_DEFAULT_MIN_FEED_COVERAGE_PCT = 50.0


def _parse_json_object(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _task_numeric_id(task_display_id: str) -> int | None:
    normalized = str(task_display_id or "").strip()
    if not normalized:
        return None
    if normalized.isdigit():
        return int(normalized)
    suffix = normalized[1:] if normalized[:1].upper() == "T" else ""
    return int(suffix) if suffix.isdigit() else None


def get_agent_task(task_display_id: str | None) -> dict[str, Any]:
    """The agent task with this display id (``T123``, ``123``), or ``{}``."""
    normalized_display_id = str(task_display_id or "").strip()
    if not normalized_display_id:
        return {}
    numeric_id = _task_numeric_id(normalized_display_id)
    with get_db() as conn:
        if numeric_id is not None:
            row = conn.execute(
                """
                SELECT id, agent_id, status, type, input_data, created_at
                FROM agent_tasks
                WHERE display_id = ? OR id = ?
                ORDER BY (display_id = ?) DESC, id DESC
                LIMIT 1
                """,
                (normalized_display_id, numeric_id, normalized_display_id),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT id, agent_id, status, type, input_data, created_at
                FROM agent_tasks
                WHERE display_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (normalized_display_id,),
            ).fetchone()
    return dict(row) if row else {}


def get_agent_task_payload(task_display_id: str | None) -> dict[str, Any]:
    """A running agent task's input_data payload, or ``{}``."""
    task = get_agent_task(task_display_id)
    if str(task.get("status") or "").strip() != "running":
        return {}
    return _parse_json_object(task.get("input_data"))


def current_task_is_creation_task(task_display_id: str | None) -> bool:
    """True when the running task is a strategy-creation task."""
    task = get_agent_task(task_display_id)
    if str(task.get("status") or "").strip() != "running":
        return False
    return str(task.get("type") or "").strip() in CREATION_TASK_TYPES


def creation_preview_time(task_display_id: str | None = None) -> str | None:
    """Pin all reads for a generation task, including calls across a quarter roll."""
    from datetime import datetime, timezone

    from forven.agents.context import _current_task_display_id_var, _current_tools_context_var

    task = get_agent_task(task_display_id or _current_task_display_id_var.get())
    developing = not task_display_id and _current_tools_context_var.get() == "develop"
    if not developing and str(task.get("type") or "").strip().lower() not in CREATION_TASK_TYPES:
        return None
    return task.get("created_at") or datetime.now(timezone.utc).isoformat()


def candidate_window(
    symbol: str, timeframe: str, *, created_at: str | None, bars: object = None,
    start_date: object = None, end_date: object = None,
) -> dict[str, Any]:
    """Bound the generation preview while retaining the pre-existing compute cap."""
    from forven.api_core import stage_backtest_duration_days
    from forven.evolution import _bars_for_validation_timeframe
    from forven.gauntlet.preview import preview_window

    return preview_window(
        symbol, timeframe, created_at=created_at, screen_days=stage_backtest_duration_days("quick_screen"),
        max_bars=_bars_for_validation_timeframe(timeframe), bars=bars, start_date=start_date, end_date=end_date,
    )


def compare_entry_filter(
    spec: dict | None, *, target: str, peer: str, timeframe: str, created: str, assigned: dict | None = None,
) -> dict[str, Any]:
    """Freeze both rules, both markets and one common calendar before any outcomes."""
    import pandas as pd

    from forven.api_core import get_settings
    from forven.creation_experiment import assigned_prototype, market_test, without_entry_filter
    from forven.discovery import BTC_REFERENCE, HORIZON, INTERVAL, aligned_btc_close
    from forven.gauntlet.history import _bar
    from forven.market_data import local_market_replay
    from forven.strategies.backtest import backtest_strategy, load_backtest_candles, resolve_leverage
    from forven.strategies.builtin.rule_engine import spec_feed_columns, validate_rule_spec
    from forven.symbols import normalize_symbol

    if assigned is not None:
        if spec is not None or timeframe != INTERVAL or not assigned["trials"]:
            raise ValueError(f"An assigned discovery challenge requires {INTERVAL} and no spec overrides.")
        params = assigned_prototype(assigned["mechanism_id"], horizon=assigned.get("horizon", HORIZON))
        spec = params["spec"]
    else:
        params = {"spec": spec}
    errors = validate_rule_spec(spec)
    if errors:
        raise ValueError(" ".join(errors[:3]))
    control, mode = without_entry_filter(spec)
    if not target or not peer or target == peer or any(
        normalize_symbol(symbol).symbol != symbol for symbol in (target, peer)
    ):
        raise ValueError("A pair of distinct assigned markets is required.")
    settings = get_settings()
    if not settings.get("backtest_include_funding", True):
        raise ValueError("Funding is disabled. This comparison cannot verify net returns.")
    fee = float(settings.get("backtest_fee_bps", 4.5))
    slippage = float(settings.get("backtest_slippage_bps", 2.))
    if not all(math.isfinite(v) and v >= 0 for v in (fee, slippage)):
        raise ValueError("Invalid cost settings.")
    step = pd.Timedelta(_bar(timeframe))
    required = spec_feed_columns(spec)
    markets_to_load = [target, peer]
    if "btc_close" in required:
        if BTC_REFERENCE in markets_to_load or timeframe != INTERVAL:
            raise ValueError("BTC-relative discovery needs two non-BTC markets on 4h candles.")
        markets_to_load.append(BTC_REFERENCE)
    windows = [candidate_window(m, timeframe, created_at=created) for m in markets_to_load]
    start = max(pd.Timestamp(w["start_date"]) for w in windows)
    end = min(pd.Timestamp(w["end_date"]) for w in windows)
    if assigned is not None:
        end = min(end, pd.to_datetime(assigned["end_exclusive"], utc=True) - step)
    if end <= start or (end - start) % step:
        raise ValueError("The assigned markets do not share a usable selection window.")
    rules = {"proposed": params, "control": {**params, "spec": control}}
    leverage = resolve_leverage(params)
    markets = {}

    def load(market: str) -> pd.DataFrame:
        return load_backtest_candles(
            market, timeframe=timeframe, start_date=start.isoformat(), end_date=end.isoformat(),
            as_of=created, warmup_bars=210, offline_example=True, enrich_market_data=True,
        )

    with local_market_replay():
        reference = load(BTC_REFERENCE) if "btc_close" in required else None
        for market in (target, peer):
            try:
                candles = load(market)
                if reference is not None:
                    candles = candles.assign(btc_close=aligned_btc_close(reference, candles.index))
                markets[market] = market_test(
                    market, timeframe, rules, mode, created, start=start, end=end, step=step,
                    fee=fee, slippage=slippage, leverage=leverage, candles=candles,
                    required=required, simulate=backtest_strategy,
                )
            except ValueError as exc:
                markets[market] = {"unavailable": str(exc)}
    return {
        "scope": "selection_only", "start": start.isoformat(), "last_open": end.isoformat(),
        "timeframe": timeframe, "trade_mode": mode, "leverage": leverage, "fee_bps": fee,
        "slippage_bps": slippage, "markets": markets,
        **({"mechanism_id": assigned["mechanism_id"], "prototype_params": params} if assigned else {}),
        "interpretation": (
            "Compare the proposed rule with the same rule minus the last entry filter. "
            "Both slices are research data. Net returns are percentages for each slice. "
            "Alpha is the annualized intercept after market and trend exposure. "
            "A positive difference alone can still lose money. No promotion evidence."
        ),
    }


_DEFAULT_REGISTRATION_DAILY_CAP = 120


def agent_registration_daily_cap() -> int:
    """Agent strategy registrations allowed per UTC day (0 = no cap)."""
    try:
        from forven.research_contract import get_effective_research_settings

        value = get_effective_research_settings().get("agent_registration_daily_cap")
        return max(0, int(float(_DEFAULT_REGISTRATION_DAILY_CAP if value is None else value)))
    except Exception:
        return _DEFAULT_REGISTRATION_DAILY_CAP


def agent_registrations_today() -> int:
    """Strategies registered from agent tasks since the start of the UTC day.

    Candidates archived as untestable (rejected at intake or by the trade
    pre-check, e.g. ``untestable:no_signal``) never reach a merit test, so they
    do not use up the cap.
    """
    from datetime import datetime, timezone

    day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM strategies WHERE origin_task_id IS NOT NULL "
            "AND TRIM(origin_task_id) <> '' AND created_at >= ? "
            "AND NOT (LOWER(COALESCE(stage, '')) = 'archived' "
            "AND LOWER(COALESCE(status_reason, '')) LIKE 'untestable:%')",
            (day_start.isoformat(),),
        ).fetchone()
    return int(row[0] or 0) if row else 0


def registration_cap_error() -> str | None:
    """The agent-facing error once today's agent registrations reach the cap."""
    cap = agent_registration_daily_cap()
    if cap <= 0:
        return None
    try:
        used = agent_registrations_today()
    except Exception as exc:  # noqa: BLE001 - a counting failure never blocks work
        log.debug("registration cap count failed: %s", exc)
        return None
    if used < cap:
        return None
    return (
        f"The daily cap of {cap} agent strategy registrations is reached ({used} today, UTC). "
        "Do not register more today: finish this task by writing up what you found, and keep "
        "the idea for a later task."
    )


def validate_agent_registration(
    agent_id: str | None, task_display_id: str | None, *, symbol: object = None,
) -> str | None:
    """Return an agent-facing error when an in-app agent may not register now.

    Manual, MCP and Brain calls pass. An agent must register from its own
    running task, so strategies are always tied to the work that asked for them,
    and only up to the daily registration cap.
    """
    normalized_agent_id = str(agent_id or "").strip()
    if not normalized_agent_id or normalized_agent_id == "brain":
        return None
    task = get_agent_task(task_display_id)
    if str(task.get("status") or "").strip() != "running":
        return (
            "Agent-created strategies must be registered from a running task. "
            "Register the strategy inside the task that asked for it."
        )
    if str(task.get("agent_id") or "").strip() != normalized_agent_id:
        return "Agent-created strategies must be registered from a task assigned to the current agent."
    if symbol is not None:
        from forven.strategy_creation import paired_registration_error

        if error := paired_registration_error(task_display_id, symbol):
            return error
    return no_signal_attempts_error(task_display_id) or registration_cap_error()


@dataclass(frozen=True)
class CandidateTradeCheck:
    """Outcome of backtesting a new candidate the way the quick screen will.

    ``status`` is ``ok``, ``too_few_trades``, ``short_history`` (an input feed
    covers too little of the window to test it fairly) or ``unavailable`` (the
    check could not run; the candidate is left to the pipeline).
    ``short_feeds`` lists ``(column, first ISO date)`` for thin inputs.
    ``screen`` and ``screen_failures`` preview the quick screen's profitability
    verdict on the same backtest (see ``quick_screen_preview``).
    """

    status: str
    trades: int = 0
    min_trades: int = 0
    symbol: str = ""
    timeframe: str = ""
    detail: str = ""
    short_feeds: tuple[tuple[str, str], ...] = ()
    screen: str = ""
    screen_failures: tuple[str, ...] = ()


REJECTED_CANDIDATE_STATUSES = frozenset({"too_few_trades", "short_history"})


# Registration already spends up to ~60s in sandbox validation and the tool call
# times out at 120s, so the check gets whatever is left, capped here.
CANDIDATE_TRADE_CHECK_MAX_SECONDS = 40.0


def fair_test_min_trades() -> int:
    """Own-timeframe trades a candidate needs before the quick screen can judge it."""
    try:
        from forven.policy import load_pipeline_config

        quick_screen = load_pipeline_config().get("quick_screen") or {}
        return max(1, int(float(quick_screen.get("min_trades") or 0)))
    except Exception:
        return _FALLBACK_MIN_TRADES


def fair_sample_window_days() -> float | None:
    """The quick screen's widest window in days under the fair-sample rule, else None.

    Under ``quick_screen.rule = "fair_sample"`` the quick screen widens a slow
    strategy's window (up to ``max_window_days``) until it holds the trade floor,
    so a registration check on the default window must not reject a candidate
    the quick screen would judge. Under the strict rule (or an install without
    the rule) the fixed window applies and this returns None.
    """
    try:
        from forven.policy import load_pipeline_config

        quick_screen = load_pipeline_config().get("quick_screen") or {}
        if str(quick_screen.get("rule") or "strict").strip().lower() != "fair_sample":
            return None
        from forven.quick_screen_rule import window_ceiling_days

        return float(window_ceiling_days(quick_screen))
    except Exception:
        return None


def required_candidate_trades(min_trades: int, window_days: float | None) -> int:
    """Trades a candidate needs on a ``window_days`` check to reach the floor.

    The fair-sample rule judges the trade rate: a strategy that would reach
    ``min_trades`` over the quick screen's widest window passes, pro rata.
    """
    widest = fair_sample_window_days()
    if widest is None or not window_days or window_days >= widest:
        return min_trades
    return max(1, math.ceil(min_trades * float(window_days) / widest))


def min_feed_coverage_pct() -> float:
    """Percent of the quick-screen window every input feed must cover (0 = off)."""
    try:
        from forven.research_contract import get_effective_research_settings

        value = get_effective_research_settings().get("candidate_min_feed_coverage_pct")
        return max(0.0, min(100.0, float(_DEFAULT_MIN_FEED_COVERAGE_PCT if value is None else value)))
    except Exception:
        return _DEFAULT_MIN_FEED_COVERAGE_PCT


def _effective_trades(metrics: dict) -> int | None:
    """Count trades as the quick screen does. A missing measurement cannot establish zero trades."""
    from forven import quick_screen_rule

    count = (quick_screen_rule.whole_window_trades(metrics) if fair_sample_window_days() is not None
             else quick_screen_rule.largest_sample_trades(metrics))
    return int(count) if count is not None and math.isfinite(count) else None


def quick_screen_preview(metrics: object) -> tuple[str, list[str]]:
    """Summarise a quick-screen-window backtest and the checks it would fail.

    Returns ``(summary, failures)``: whole-window return, Sharpe, profit factor and
    the in-sample/out-of-sample Sharpe when the blob is split, plus the
    profitability failures of ``quick_screen_rule.fair_sample_failures``. Strategy
    creation tasks used to learn only a trade count at registration, so nearly all
    candidates went to a quick screen they visibly failed. ``("", [])`` when
    nothing was measured.
    """
    from forven import quick_screen_rule

    if not isinstance(metrics, dict) or not metrics:
        return "", []
    try:
        from forven.policy import load_pipeline_config

        cfg = load_pipeline_config().get("quick_screen") or {}
    except Exception:  # noqa: BLE001 - a preview never fails on settings
        cfg = {}
    whole = quick_screen_rule.whole_window(metrics)

    observed = quick_screen_rule.screen_measurements(metrics, whole=whole)
    parts = []
    total_return = observed.total_return
    if total_return is not None:
        parts.append(f"return {total_return * 100:+.2f}%")
    sharpe = observed.sharpe
    if sharpe is not None:
        parts.append(f"Sharpe {sharpe:.2f}")
    profit_factor = quick_screen_rule.profit_factor_of(whole)
    if profit_factor is not None:
        parts.append("profit factor inf" if math.isinf(profit_factor) else f"profit factor {profit_factor:.2f}")
    in_sample, out_of_sample = quick_screen_rule._slices(metrics)
    is_sharpe = quick_screen_rule.measured_number(in_sample, "sharpe", "sharpe_ratio")
    oos_sharpe = quick_screen_rule.measured_number(out_of_sample, "sharpe", "sharpe_ratio")
    if is_sharpe is not None and oos_sharpe is not None:
        parts.append(f"in-sample/out-of-sample Sharpe {is_sharpe:.2f}/{oos_sharpe:.2f}")
    failures, missing = quick_screen_rule.fair_sample_assessment(metrics, cfg)
    if missing:
        parts.append(missing)
    if is_sharpe is not None and oos_sharpe is not None and is_sharpe > 0 > oos_sharpe:
        # The robustness score is the OOS/IS Sharpe ratio and must not be negative.
        failures.append("out-of-sample Sharpe is negative while in-sample is positive (robustness below 0)")
    return ", ".join(parts), failures


def check_candidate_trades(strategy_id: str, *, budget_seconds: float = CANDIDATE_TRADE_CHECK_MAX_SECONDS) -> CandidateTradeCheck:
    """Backtest a just-registered candidate on its own market and timeframe.

    Use quick-screen execution settings and keep the entire preview before
    the earliest eligible confirmation period. The actual quick screen
    runs its own sweep and may use a later interval on the chosen market.
    """
    from forven.evolution import _normalize_timeframe
    from forven.strategies.backtest import backtest_strategy, resolve_leverage
    from forven.strategies.registry import resolve_runtime_type
    from forven.work_budget import WorkDeadlineExceeded, work_budget

    with get_db() as conn:
        row = conn.execute(
            "SELECT id, type, runtime_type, symbol, timeframe, params, stage, source_ref, created_at "
            "FROM strategies WHERE id = ?",
            (str(strategy_id or "").strip(),),
        ).fetchone()
    if not row:
        return CandidateTradeCheck("unavailable", detail="strategy not found")
    if str(row["stage"] or "").strip().lower() != "quick_screen":
        # Already archived at registration (lookahead, crash, uncertified): the
        # intake result carries the reason; there is nothing to screen.
        return CandidateTradeCheck("unavailable", detail=f"strategy is {row['stage']}")
    if budget_seconds < 5:
        return CandidateTradeCheck("unavailable", detail="no time left in the tool call")

    min_trades = fair_test_min_trades()
    symbol = str(row["symbol"] or "").strip()
    timeframe = _normalize_timeframe(str(row["timeframe"] or ""), "1h")
    runtime_type, _meta = resolve_runtime_type(str(row["type"] or ""), row["runtime_type"])
    try:
        params = json.loads(row["params"] or "{}")
    except (TypeError, ValueError):
        params = {}
    params = params if isinstance(params, dict) else {}
    try:
        with work_budget(time.monotonic() + float(budget_seconds)):
            created = creation_preview_time() or row["created_at"]
            window = candidate_window(symbol, timeframe, created_at=created)
            result = backtest_strategy(
                strategy_id=str(row["id"]),
                asset=symbol,
                strategy_type=str(runtime_type or row["type"] or ""),
                params=params,
                as_of=created,
                timeframe=timeframe,
                leverage=resolve_leverage(params),
                persist_legacy_run=False,
                regime_gate=False,  # Same entry/exit rules as post_backtest_submit.
                sync_strategy_state=False,
                **window,
            )
            if isinstance(result, dict) and not result.get("error"):
                from forven.strategy_creation import record_backtest_preview

                record_backtest_preview(kind="run_backtest", result=result, request={
                    "asset": symbol, "timeframe": timeframe, "strategy_type": runtime_type or row["type"],
                    "params": params, "as_of": created, **window,
                })
    except WorkDeadlineExceeded:
        return CandidateTradeCheck("unavailable", min_trades=min_trades, symbol=symbol, timeframe=timeframe,
                                   detail=f"check exceeded {budget_seconds:.0f}s")
    except Exception as exc:
        log.warning("candidate trade check failed for %s: %s", strategy_id, exc)
        return CandidateTradeCheck("unavailable", min_trades=min_trades, symbol=symbol, timeframe=timeframe,
                                   detail=str(exc)[:300])
    if not isinstance(result, dict) or result.get("error"):
        detail = str(result.get("error") if isinstance(result, dict) else "no result")[:300]
        return CandidateTradeCheck("unavailable", min_trades=min_trades, symbol=symbol, timeframe=timeframe,
                                   detail=detail)
    metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
    trades = _effective_trades(metrics)
    if trades is None:
        return CandidateTradeCheck("unavailable", min_trades=min_trades, symbol=symbol, timeframe=timeframe,
                                   detail="registration preview did not measure a valid trade count")
    min_trades = required_candidate_trades(min_trades, _window_days(result))
    short_feeds = _short_history_feeds(row, symbol, timeframe, result)
    if short_feeds:
        status = "short_history"
    else:
        status = "ok" if trades >= min_trades else "too_few_trades"
    screen, screen_failures = quick_screen_preview(metrics) if status == "ok" else ("", [])
    return CandidateTradeCheck(
        status, trades=trades, min_trades=min_trades, symbol=symbol, timeframe=timeframe, short_feeds=short_feeds,
        screen=screen, screen_failures=tuple(screen_failures),
    )


def _window_days(result: dict) -> float | None:
    """Days between a backtest result's start and end dates, or None."""
    try:
        from datetime import datetime

        start = datetime.fromisoformat(str(result.get("start_date"))[:19])
        end = datetime.fromisoformat(str(result.get("end_date"))[:19])
    except (TypeError, ValueError):
        return None
    days = (end - start).total_seconds() / 86400.0
    return days if days > 0 else None


def _short_history_feeds(row: Any, symbol: str, timeframe: str, result: dict) -> tuple[tuple[str, str], ...]:
    """Input feeds of the candidate that cover too little of the checked window."""
    from forven.strategies.data_availability import _columns_in_source, short_history_columns
    from forven.strategies.identity import resolve_source_ref

    min_pct = min_feed_coverage_pct()
    start, end = result.get("start_date"), result.get("end_date")
    source_ref = str(row["source_ref"] or "").strip()
    if min_pct <= 0 or not start or not end or not source_ref:
        return ()
    try:
        source_path = resolve_source_ref(source_ref)
        if source_path is None:
            return ()
        source = source_path.read_text(encoding="utf-8")
        columns = _columns_in_source(source)
        if not columns:
            return ()
        short = short_history_columns(
            symbol, timeframe, columns, window_start=start, window_end=end, min_fraction=min_pct / 100.0
        )
    except Exception as exc:
        log.debug("feed coverage check skipped for %s: %s", row["id"], exc)
        return ()
    return tuple((column, first.date().isoformat()) for column, first in sorted(short.items()))


def reject_unfit_candidate(strategy_id: str, check: CandidateTradeCheck, task_display_id: str | None) -> str:
    """Archive a candidate that cannot be fairly screened and release it from its task.

    Returns the agent-facing error. The archive is untestable (not a merit
    failure), so it is no evidence against the idea; unlinking lets the same
    task register a corrected version, and a task that never does ends as a
    fruitless attempt.
    """
    from forven.brain import archive_untestable

    feeds = ", ".join(f"{column} (from {first})" for column, first in check.short_feeds)
    if check.status == "short_history":
        code = "insufficient_history"
        detail = (
            f"input history too short on {check.symbol} {check.timeframe}: {feeds} covers too "
            "little of the quick-screen window"
        )
        advice = (
            "Build the candidate on inputs with history across the whole window, or pick another "
            "idea until the feed has enough history."
        )
    else:
        code = "no_signal"
        detail = (
            f"{check.trades} trades on {check.symbol} {check.timeframe} over the quick-screen "
            f"window (minimum {check.min_trades})"
        )
        advice = (
            "Loosen or remove entry conditions that rarely fire together, and check that every "
            "input column has history across the whole window."
        )
    try:
        archive_untestable(strategy_id, code=code, detail=detail, actor="system")
    except Exception as exc:
        log.warning("could not archive unfit candidate %s: %s", strategy_id, exc)
    display_id = str(task_display_id or "").strip()
    if display_id:
        with get_db() as conn:
            conn.execute(
                "UPDATE agent_tasks SET strategy_id = NULL WHERE display_id = ? AND strategy_id = ?",
                (display_id, strategy_id),
            )
    return (
        f"Error: candidate {strategy_id} registered, but the quick screen could not judge it: "
        f"{detail}. It was archived as untestable:{code} and does not count as this task's "
        f"candidate. {advice} Then register a corrected version under a new type_name."
    )


# A creation task gets this many no-signal withdrawals (too few trades to judge)
# before it must stop and write up what it found instead of registering more.
MAX_NO_SIGNAL_ATTEMPTS = 3
_NO_SIGNAL_ATTEMPTS_KEY = "no_signal_attempts"


def no_signal_attempts(task_display_id: str | None) -> int:
    """No-signal candidates this task has already had withdrawn."""
    payload = get_agent_task_payload(task_display_id)
    try:
        return max(0, int(payload.get(_NO_SIGNAL_ATTEMPTS_KEY) or 0))
    except (TypeError, ValueError):
        return 0


def no_signal_attempts_error(task_display_id: str | None) -> str | None:
    """Agent-facing error once a creation task has used all its no-signal attempts."""
    if not current_task_is_creation_task(task_display_id):
        return None
    used = no_signal_attempts(task_display_id)
    if used < MAX_NO_SIGNAL_ATTEMPTS:
        return None
    return (
        f"This task's {used} candidates all traded too rarely for the quick screen to judge, "
        f"which is the limit of {MAX_NO_SIGNAL_ATTEMPTS}. Do not register more in this task: "
        "finish it by writing up what you tried and why it rarely fires."
    )


def _record_no_signal_attempt(task_display_id: str) -> int:
    with get_db() as conn:
        row = conn.execute(
            "SELECT input_data FROM agent_tasks WHERE display_id = ?", (task_display_id,)
        ).fetchone()
        payload = _parse_json_object(row["input_data"]) if row else {}
        try:
            used = max(0, int(payload.get(_NO_SIGNAL_ATTEMPTS_KEY) or 0)) + 1
        except (TypeError, ValueError):
            used = 1
        payload[_NO_SIGNAL_ATTEMPTS_KEY] = used
        conn.execute(
            "UPDATE agent_tasks SET input_data = ? WHERE display_id = ?",
            (json.dumps(payload), task_display_id),
        )
    return used


def _remove_imported_module(runtime_type: object) -> None:
    """Delete a withdrawn candidate's sandbox module (forven/strategies/imported/<module>.py)."""
    from pathlib import Path

    from forven.strategies.registry import IMPORTED_TYPE_PREFIX

    name = str(runtime_type or "").strip()
    module = name[len(IMPORTED_TYPE_PREFIX):] if name.startswith(IMPORTED_TYPE_PREFIX) else ""
    # Generated slugs only; refuse anything path-shaped.
    if not module or not all(ch.isalnum() or ch == "_" for ch in module):
        return
    import forven.strategies.imported as imported_pkg

    path = Path(imported_pkg.__file__).resolve().parent / f"{module}.py"
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("could not remove withdrawn module %s: %s", path, exc)


def withdraw_no_signal_candidate(strategy_id: str, check: CandidateTradeCheck, task_display_id: str | None) -> str:
    """Undo the registration of a candidate that trades too rarely to be judged.

    The agent gets the trade count and the floor back and must loosen or
    redesign the entry and re-test before registering again, up to
    ``MAX_NO_SIGNAL_ATTEMPTS`` per task. A withdrawn candidate leaves no
    strategy row, so it never reaches the pipeline or the daily cap. A
    candidate the pipeline has already started on is archived as untestable
    instead (``reject_unfit_candidate``).
    """
    display_id = str(task_display_id or "").strip()
    with get_db() as conn:
        busy = conn.execute(
            "SELECT 1 FROM gauntlet_steps st JOIN gauntlet_workflows w ON w.id = st.workflow_id "
            "WHERE w.strategy_id = ? AND st.status = 'running' LIMIT 1",
            (strategy_id,),
        ).fetchone()
        row = conn.execute(
            "SELECT runtime_type, stage FROM strategies WHERE id = ?", (strategy_id,)
        ).fetchone()
        if busy or not row or str(row["stage"] or "").strip().lower() != "quick_screen":
            withdraw = False
        else:
            withdraw = True
            conn.execute(
                "UPDATE agent_tasks SET strategy_id = NULL WHERE strategy_id = ?", (strategy_id,)
            )
            conn.execute("DELETE FROM strategies WHERE id = ?", (strategy_id,))
    if not withdraw:
        return reject_unfit_candidate(strategy_id, check, task_display_id)
    _remove_imported_module(row["runtime_type"])
    used = _record_no_signal_attempt(display_id) if display_id else 0
    left = max(0, MAX_NO_SIGNAL_ATTEMPTS - used)
    log.info("withdrew no-signal candidate %s (%d trades, needs %d)", strategy_id, check.trades, check.min_trades)
    next_step = (
        f"You have {left} more attempt{'s' if left != 1 else ''} in this task: loosen or "
        "redesign the entry (conditions that rarely fire together, thresholds too extreme, an "
        "input column with gaps), backtest until it reaches the minimum, then register it under "
        "a new type_name."
        if left
        else "That was the last attempt in this task: do not register more; finish by writing "
        "up what you tried and why it rarely fires."
    )
    return (
        f"Error: candidate {strategy_id} was NOT registered: it made {check.trades} trades on "
        f"{check.symbol} {check.timeframe} over the quick-screen window, and the quick screen "
        f"needs at least {check.min_trades} to judge it. {next_step}"
    )
