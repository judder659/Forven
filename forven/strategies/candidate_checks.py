"""Registration-time checks for agent-created strategy candidates."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from forven.agent_context import experiment_review_active
from forven.db import agent_task_is_mission, get_db, get_db_immediate

if TYPE_CHECKING:
    import pandas as pd

    from forven.creation_declaration import PairedDesign, RegistrationSample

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
        if agent_task_is_mission(conn, row["id"] if row else normalized_display_id):
            return {**(dict(row) if row else {}), "mission_comparison": True}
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
    if task.get("mission_comparison"):
        raise ValueError("Run the frozen comparison through Missions. Ad hoc previews are unavailable.")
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


def check_selection_cutoff(*, created: str, end_exclusive: object) -> None:
    """Apply both the original and current research boundary to queued and preloaded observations."""
    import pandas as pd

    from forven.research_contract import research_holdout_settings
    from forven.research_holdout import protected_cutoff

    settings = research_holdout_settings()
    pin = pd.to_datetime(created, utc=True)
    cutoffs = (pin, protected_cutoff(settings), protected_cutoff(settings, now=pin))
    latest = pd.to_datetime(end_exclusive, utc=True)
    if pd.isna(pin) or pd.isna(latest) or latest > min(stamp for stamp in cutoffs if stamp is not None):
        raise ValueError("The declared discovery dates exceed the permitted research period.")


@dataclass(frozen=True)
class FilterInputs:
    market: str
    peer: str
    timeframe: str
    created: str
    start: pd.Timestamp
    end: pd.Timestamp
    step: pd.Timedelta
    registration_window: dict
    rules: dict
    mode: str
    fee: float
    slippage: float
    leverage: float
    required: set[str]

    def manifest(self) -> dict:
        import pandas as pd

        from forven.strategies.builtin.rule_engine import RuleEngineStrategy
        from forven.strategies.identity import source_identity

        identity = source_identity("rule_engine", RuleEngineStrategy)
        if not identity.get("source_sha256") or identity.get("loaded_source_sha256") != identity["source_sha256"]:
            raise ValueError("Reload the built-in rule engine before planning a comparison.")

        def split(start: pd.Timestamp, end: pd.Timestamp) -> str:
            return (start + int(((end - start) // self.step + 1) * .70) * self.step).isoformat()

        return {
            "as_of": self.created, "start": self.start.isoformat(), "last_open": self.end.isoformat(),
            "later_start": split(self.start, self.end), "execution_identity": identity,
            "registration_later_start": split(pd.Timestamp(self.registration_window["start_date"]),
                                              pd.Timestamp(self.registration_window["end_date"])),
            "registration_window": self.registration_window, "params": self.rules["proposed"],
            "control_params": self.rules["control"], "fee_bps": self.fee, "slippage_bps": self.slippage,
        }

    def load(self, market: str, *, registration: bool = False) -> pd.DataFrame:
        from forven.strategies.backtest import load_backtest_candles

        return load_backtest_candles(
            market, timeframe=self.timeframe,
            start_date=self.registration_window["start_date"] if registration else self.start.isoformat(),
            end_date=self.registration_window["end_date"] if registration else self.end.isoformat(),
            as_of=self.created, warmup_bars=210, offline_example=True, enrich_market_data=True,
        )

    def preflight(self) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
        """A declared challenge needs complete data on *both* markets before either result."""
        import pandas as pd

        from forven.creation_declaration import scored_digest
        from forven.creation_experiment import validate_comparison_frame
        from forven.data import get_dataset_source
        from forven.discovery import BTC_REFERENCE, aligned_btc_close
        from forven.market_data import local_market_replay
        from forven.strategies.backtest import _normalize_backtest_frame
        from forven.strategies.experiment_evidence import frame_fingerprint

        registration_start = pd.Timestamp(self.registration_window["start_date"])
        registration_end = pd.Timestamp(self.registration_window["end_date"])
        check_selection_cutoff(created=self.created, end_exclusive=max(self.end, registration_end) + self.step)
        with local_market_replay():
            reference = self.load(BTC_REFERENCE) if "btc_close" in self.required else None
            frames = {}
            for label in (self.market, self.peer, "registration"):
                registration = label == "registration"
                if registration and reference is not None:
                    # The ordinary single-market pipeline has no BTC join. Keep
                    # this source in scope only for the two-market diagnostic.
                    frames[BTC_REFERENCE] = reference[["close"]]
                    continue
                if registration and (registration_start, registration_end) == (self.start, self.end):
                    frames[label] = frames[self.market]
                    continue
                market = self.market if registration else label
                candles = self.load(market, registration=registration)
                if reference is not None:
                    candles = candles.assign(btc_close=aligned_btc_close(reference, candles.index))
                validate_comparison_frame(
                    market, candles, self.required, start=registration_start if registration else self.start,
                    end=registration_end if registration else self.end, step=self.step,
                )
                # Match the kernel's column ordering before signing the evidence.
                frames[label] = _normalize_backtest_frame(candles, keep_extra_columns=True)
        digests = {}
        for label, frame in frames.items():
            symbol = frame.attrs["forven_candle_source"]["symbol"]
            digests[label] = scored_digest(frame_fingerprint(frame), symbol, get_dataset_source(symbol, self.timeframe))
        return frames, digests


def entry_filter_inputs(
    spec: dict | None, *, target: str, peer: str, timeframe: str, created: str, assigned: dict | None = None,
) -> FilterInputs:
    """Freeze both rules, both markets and one common calendar before any outcomes."""
    import pandas as pd

    from forven.api_core import get_settings
    from forven.creation_experiment import assigned_prototype, without_entry_filter
    from forven.discovery import BTC_REFERENCE, HORIZON, INTERVAL
    from forven.gauntlet.history import _bar
    from forven.strategies.backtest import resolve_leverage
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
    return FilterInputs(target, peer, timeframe, created, start, end, step, windows[0], rules, mode,
                        fee, slippage, resolve_leverage(params), required)


def registration_frames(experiment: PairedDesign, study: dict) -> dict[str, pd.DataFrame]:
    """Rebuild the calendar and every scored frame, outside the SQLite writer."""
    try:
        inputs = entry_filter_inputs(
            None, target=experiment.market, peer=experiment.peer, timeframe=experiment.timeframe,
            created=experiment.as_of, assigned=study,
        )
        experiment.check_inputs(inputs.manifest())
        frames, digests = inputs.preflight()
    except (OSError, RuntimeError, TypeError, KeyError, OverflowError, sqlite3.Error) as exc:
        raise ValueError("The declared selection inputs could not be verified.") from exc
    if experiment.data_digests != digests:
        raise ValueError("The selection data changed after the paired comparison. Use a new assignment.")
    return frames


def _hourly_series(
    conn: sqlite3.Connection, asset: str, start: str, end: str, timeframe: str,
) -> dict[str, list[tuple]]:
    """Mirror the two bounded local series in backtest._offline_example_series."""
    from datetime import datetime

    from forven.gauntlet.history import _bar
    from forven.market_data_collector import METRIC_FUNDING_RATE, METRIC_OPEN_INTEREST
    from forven.strategies.backtest import _DIRECT_OI_MAX_AGE_MS
    from forven.strategies.execution_contract import EXECUTION_WARMUP

    first = datetime.fromisoformat(start) - EXECUTION_WARMUP * _bar(timeframe)
    start_ms, end_ms = int(first.timestamp() * 1000), int(datetime.fromisoformat(end).timestamp() * 1000)
    return {
        metric: [tuple(row) for row in conn.execute(
            """SELECT timestamp_ms,value FROM market_data_history
               WHERE asset=? AND metric_type=? AND timestamp_ms BETWEEN ? AND ?
               ORDER BY timestamp_ms LIMIT 10000""", (asset, metric, max(0, start_ms - prefix), end_ms),
        )]
        for metric, prefix in ((METRIC_FUNDING_RATE, 3_600_000), (METRIC_OPEN_INTEREST, _DIRECT_OI_MAX_AGE_MS))
    }


def registration_stamp(conn: sqlite3.Connection, experiment: PairedDesign, symbols: dict[str, str]) -> str:
    """Detect changes across the slow read and both writer waits without opening Parquet."""
    from forven.api_core import stage_backtest_duration_days
    from forven.creation_declaration import fingerprint
    from forven.data import _data_engine_read_enabled, parquet_path, symbol_to_fs, tail_path
    from forven.data_manager import FUNDING_DIR
    from forven.dataeng.hub import _available_enrichment_specs
    from forven.dataeng.revisions import _file_version, revision_path
    from forven.gauntlet.settings import _as_string_list, build_settings_snapshot
    from forven.market_data import _binance_symbol
    from forven.research_contract import research_holdout_settings
    from forven.strategies.backtest import _dataset_symbol_candidates

    try:
        tf = experiment.timeframe
        snapshot = build_settings_snapshot()
        sweep = (snapshot.get("workflow") or {}).get("sweep_timeframes")
        intervals = {tf, *(v.lower() for v in _as_string_list(sweep or None, ["15m", "1h", "4h", "1d"]))}
        # The paired calendar uses the first bar across all eligible intervals.
        paths = {
            locate(market, interval) for market in (experiment.market, experiment.peer)
            for interval in intervals for locate in (parquet_path, tail_path)
        }
        hourly = {}
        for label, symbol in symbols.items():
            registration = label == "registration"
            market = experiment.market if registration else label
            for candidate in _dataset_symbol_candidates(market):
                paths.update((parquet_path(candidate, tf), tail_path(candidate, tf), revision_path(candidate, tf)))
                if candidate == symbol:
                    break
            excluded = {"funding"}
            asset = market.split("/")[0]
            if experiment.funding_source == "binance":
                paths.add(FUNDING_DIR / symbol_to_fs(_binance_symbol(asset)) / "history.parquet")
            else:
                start = experiment.registration_window["start_date"] if registration else experiment.start
                end = experiment.registration_window["end_date"] if registration else experiment.last_open
                key = (asset, start, end)
                if key not in hourly:
                    hourly[key] = _hourly_series(conn, asset, start, end, tf)
                if hourly[key]["open_interest"]:
                    excluded.add("oi")
            paths.update(spec.path for spec in _available_enrichment_specs(
                symbol, tf, exclude_streams=excluded, paths_only=True,
            ))
        return fingerprint({
            "plan": experiment.digest, "symbols": symbols, "hourly": sorted(hourly.items()),
            "data_engine": _data_engine_read_enabled(), "holdout": research_holdout_settings(),
            "durations": {key: stage_backtest_duration_days(key)
                          for key in ("quick_screen", "evolution", "optimization", "timeframe_sweep")},
            "calendar": {key: snapshot.get(key) for key in (
                "quick_screen", "gauntlet", "walk_forward", "robustness_thresholds",
            )},
            "files": [(str(path), _file_version(path)) for path in sorted(paths)],
        })
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error) as exc:
        raise ValueError("The local registration sources could not be verified.") from exc


def verify_registration_sources(conn: sqlite3.Connection, experiment: PairedDesign | None, receipt: dict) -> None:
    """Repeat the metadata and settlement check inside each registration writer."""
    if (not experiment or receipt.get("inputs_stamp") != registration_stamp(conn, experiment, receipt["symbols"])):
        raise ValueError("The declared selection inputs changed during registration. Report the result and stop.")


def compare_entry_filter(
    spec: dict | None, *, target: str, peer: str, timeframe: str, created: str, assigned: dict | None = None,
) -> dict[str, Any]:
    from uuid import uuid4

    from forven.agents.context import _current_task_display_id_var
    from forven.creation_experiment import market_test, verify_receipt
    from forven.discovery import BTC_REFERENCE, aligned_btc_close
    from forven.market_data import local_market_replay
    from forven.strategies.backtest import backtest_strategy
    from forven.strategy_creation import (
        begin_challenge, current_challenge, finish_challenge, interrupt_challenge, record_challenge_leg,
    )

    ref = _current_task_display_id_var.get()
    challenge = current_challenge(ref)
    if challenge:
        challenge.check_request(target, peer, timeframe, created, assigned)
    inputs = entry_filter_inputs(
        spec, target=target, peer=peer, timeframe=timeframe, created=created, assigned=assigned,
    )
    start, end, step = inputs.start, inputs.end, inputs.step
    rules, mode, required = inputs.rules, inputs.mode, inputs.required
    fee, slippage, leverage = inputs.fee, inputs.slippage, inputs.leverage
    markets = {}
    frames = {}
    if challenge:
        challenge.check_inputs(inputs.manifest())
        frames, digests = inputs.preflight()
        attempt = uuid4().hex
        cached = begin_challenge(ref, challenge, digests, attempt=attempt)
        if cached is not None:
            return cached

    index = 0

    def simulate(**kwargs: Any) -> dict:
        nonlocal index
        if challenge and (index >= 8 or current_challenge(ref) != challenge):
            raise ValueError("The original discovery comparison is no longer available.")
        result = backtest_strategy(**kwargs)
        if challenge:
            verify_receipt(challenge, result, index, frames[market])
            index += 1
        return result

    def record(scenario: str, variant: str, observation: dict) -> None:
        record_challenge_leg(ref, challenge, market, scenario, variant, observation, attempt=attempt)

    try:
        with local_market_replay():
            reference = inputs.load(BTC_REFERENCE) if not frames and "btc_close" in required else None
            for market in (target, peer):
                try:
                    candles = frames[market] if frames else inputs.load(market)
                    if reference is not None:
                        candles = candles.assign(btc_close=aligned_btc_close(reference, candles.index))
                    markets[market] = market_test(
                        market, timeframe, rules, mode, created, start=start, end=end, step=step,
                        fee=fee, slippage=slippage, leverage=leverage, candles=candles,
                        required=required, simulate=simulate,
                        **({"record_measurement": record, "separate_open": True} if challenge else {}),
                    )
                except ValueError as exc:
                    markets[market] = {"unavailable": str(exc)}
                    if challenge:
                        break
        report = {
            "scope": "selection_only", "start": start.isoformat(), "last_open": end.isoformat(),
            "timeframe": timeframe, "trade_mode": mode, "leverage": leverage, "fee_bps": fee,
            "slippage_bps": slippage, "markets": markets,
            **({"mechanism_id": assigned["mechanism_id"], "prototype_params": rules["proposed"]} if assigned else {}),
            "interpretation": (
                "Compare the proposed rule with the same rule minus the last entry filter. "
                "Both slices are research data. Net returns are percentages for each slice. "
                "Alpha is the annualized intercept after market and trend exposure. "
                "A positive difference alone can still lose money. No promotion evidence."
            ),
        }
        if challenge:
            finish_challenge(ref, challenge, report)
        return report
    except BaseException as exc:
        if challenge:
            interrupt_challenge(ref, challenge, attempt, exc)
        raise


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
    if experiment_review_active(normalized_agent_id):
        return "The Skeptic cannot register a strategy."
    task = get_agent_task(task_display_id)
    if task.get("mission_comparison"):
        return "A directed comparison cannot register a strategy. Review the evidence in Missions."
    if not normalized_agent_id or normalized_agent_id == "brain":
        return None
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


def _configured_min_trades(quick_screen: dict) -> int:
    return max(1, int(float(quick_screen.get("min_trades") or 0)))


def fair_test_min_trades() -> int:
    """Own-timeframe trades a candidate needs before the quick screen can judge it."""
    try:
        from forven.policy import load_pipeline_config

        quick_screen = load_pipeline_config().get("quick_screen") or {}
        return _configured_min_trades(quick_screen)
    except Exception:
        return _FALLBACK_MIN_TRADES


def _configured_window_days(quick_screen: dict) -> int | None:
    from forven.quick_screen_rule import window_ceiling_days

    if str(quick_screen.get("rule") or "strict").strip().lower() != "fair_sample":
        return None
    return window_ceiling_days(quick_screen)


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
        widest = _configured_window_days(quick_screen)
        return float(widest) if widest is not None else None
    except Exception:
        return None


def required_candidate_trades(min_trades: int, window_days: float | None) -> int:
    """Trades a candidate needs on a ``window_days`` check to reach the floor.

    The fair-sample rule judges the trade rate: a strategy that would reach
    ``min_trades`` over the quick screen's widest window passes, pro rata.
    """
    return _sample_floor(min_trades, window_days, fair_sample_window_days())


def _sample_floor(min_trades: int, window_days: float | None, widest: float | None) -> int:
    if widest is None or not window_days or window_days >= widest:
        return min_trades
    return max(1, math.ceil(min_trades * float(window_days) / widest))


def declared_trade_sample(window: dict) -> tuple[int, RegistrationSample]:
    """Read both thresholds from one configuration. Only the registration floor is prorated."""
    from forven.creation_declaration import RegistrationSample
    from forven.policy import load_pipeline_config

    try:
        cfg = load_pipeline_config()["quick_screen"]
        minimum = _configured_min_trades(cfg)
        widest = _configured_window_days(cfg)
        days = _window_days(window)
        if days is None:
            raise ValueError
        return minimum, RegistrationSample(
            rule="strict" if widest is None else "fair_sample", max_window_days=widest,
            required_trades=_sample_floor(minimum, days, widest),
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise ValueError("The registration sample policy could not be verified.") from exc


def min_feed_coverage_pct() -> float:
    """Percent of the quick-screen window every input feed must cover (0 = off)."""
    try:
        from forven.research_contract import get_effective_research_settings

        value = get_effective_research_settings().get("candidate_min_feed_coverage_pct")
        return max(0.0, min(100.0, float(_DEFAULT_MIN_FEED_COVERAGE_PCT if value is None else value)))
    except Exception:
        return _DEFAULT_MIN_FEED_COVERAGE_PCT


def _effective_trades(metrics: dict, sample: RegistrationSample | None = None) -> int | None:
    """Count trades as the quick screen does. A missing measurement cannot establish zero trades."""
    from forven import quick_screen_rule

    whole = sample.rule == "fair_sample" if sample else fair_sample_window_days() is not None
    count = (quick_screen_rule.whole_window_trades(metrics) if whole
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


def check_declared_trades(
    experiment: PairedDesign, frame: pd.DataFrame,
) -> tuple[dict, CandidateTradeCheck]:
    """Run the ordinary trade check before any scanner can discover the candidate."""
    from copy import deepcopy

    from forven.creation_experiment import verify_receipt
    from forven.market_data import local_market_replay
    from forven.strategies.backtest import backtest_strategy
    from forven.work_budget import work_budget

    with work_budget(time.monotonic() + CANDIDATE_TRADE_CHECK_MAX_SECONDS), local_market_replay():
        result = backtest_strategy(
            strategy_id="entry-filter-registration", asset=experiment.market, strategy_type="rule_engine",
            params=deepcopy(experiment.params), candles_df=frame.copy(), as_of=experiment.as_of,
            timeframe=experiment.timeframe, leverage=1., trade_mode="both", fee_bps=experiment.fee_bps,
            slippage_bps=experiment.slippage_bps, initial_capital=experiment.initial_capital, offline_example=True,
            persist_legacy_run=False, regime_gate=False, sync_strategy_state=False, **experiment.registration_window,
        )
        verify_receipt(experiment, result, 8, frame)
        # The certified built-in has no custom module or source_ref. All required
        # feeds were checked over the entire registration window during preflight.
        check = _assess_candidate(
            {"source_ref": None}, experiment.market, experiment.timeframe, experiment.minimum_trades, result,
            sample=experiment.registration_sample,
        )
        return result, check


def check_candidate_trades(strategy_id: str, *, budget_seconds: float = CANDIDATE_TRADE_CHECK_MAX_SECONDS) -> CandidateTradeCheck:
    """Backtest a just-registered candidate on its own market and timeframe.

    Use quick-screen execution settings and keep the entire preview before
    the earliest eligible confirmation period. The actual quick screen
    runs its own sweep and may use a later interval on the chosen market.
    """
    from forven.agents.context import _current_task_display_id_var
    from forven.evolution import _normalize_timeframe
    from forven.strategies.backtest import backtest_strategy, resolve_leverage
    from forven.strategies.registry import resolve_runtime_type
    from forven.strategy_creation import challenge_tool_scope
    from forven.work_budget import WorkDeadlineExceeded, work_budget

    with get_db() as conn:
        if (ref := _current_task_display_id_var.get()) and challenge_tool_scope(conn, ref):
            return CandidateTradeCheck("unavailable", detail="The predeclared trade check cannot be repeated.")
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
    return _assess_candidate(row, symbol, timeframe, min_trades, result)


def _assess_candidate(
    row: dict | sqlite3.Row, symbol: str, timeframe: str, min_trades: int, result: dict,
    *, sample: RegistrationSample | None = None,
) -> CandidateTradeCheck:
    if not isinstance(result, dict) or result.get("error"):
        detail = str(result.get("error") if isinstance(result, dict) else "no result")[:300]
        return CandidateTradeCheck("unavailable", min_trades=min_trades, symbol=symbol, timeframe=timeframe,
                                   detail=detail)
    metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
    if sample:
        from forven.creation_declaration import is_marked_open

        # Only the two verified ledgers supply this floor. The ordinary
        # strict/fair-sample aggregation still selects the largest slice or sum.
        counts = {
            name: {"total_trades": sum(not is_marked_open(t) for t in result[ledger])}
            for name, ledger in (("in_sample", "is_trades"), ("out_of_sample", "trades"))
        }
        trades = _effective_trades(counts, sample)
    else:
        trades = _effective_trades(metrics)
    if trades is None:
        return CandidateTradeCheck("unavailable", min_trades=min_trades, symbol=symbol, timeframe=timeframe,
                                   detail="registration preview did not measure a valid trade count")
    min_trades = sample.required_trades if sample else required_candidate_trades(min_trades, _window_days(result))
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


def _record_no_signal_attempt(conn: sqlite3.Connection, task_display_id: str) -> int:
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
    # Use the same writer reservation as claim_next_step. A queued check
    # cannot start between the busy check and the cascading delete.
    with get_db_immediate() as conn:
        busy = conn.execute(
            "SELECT 1 FROM gauntlet_steps st JOIN gauntlet_workflows w ON w.id = st.workflow_id "
            "WHERE w.strategy_id = ? AND (st.status = 'running' OR st.attempt_count > 0) LIMIT 1",
            (strategy_id,),
        ).fetchone()
        row = conn.execute(
            "SELECT runtime_type, stage FROM strategies WHERE id = ?", (strategy_id,)
        ).fetchone()
        if busy or not row or str(row["stage"] or "").strip().lower() != "quick_screen":
            withdraw = False
        else:
            withdraw = True
            used = _record_no_signal_attempt(conn, display_id) if display_id else 0
            if display_id:
                # The scheduler may have selected a pending workflow. Record
                # its exact ID in the same commit that removes the candidate.
                conn.execute(
                    """INSERT INTO task_audit_log(task_id,tool_name,input_json,output_summary)
                       SELECT ?, 'withdraw_no_signal_candidate',
                              json_object('workflow_id',id,'strategy_id',strategy_id,'trades',?,'minimum',?),
                              'Withdrew candidate before validation started'
                       FROM gauntlet_workflows WHERE strategy_id=?""",
                    (display_id, check.trades, check.min_trades, strategy_id),
                )
            conn.execute(
                "UPDATE agent_tasks SET strategy_id = NULL WHERE strategy_id = ?", (strategy_id,)
            )
            conn.execute("DELETE FROM strategies WHERE id = ?", (strategy_id,))
    if not withdraw:
        return reject_unfit_candidate(strategy_id, check, task_display_id)
    _remove_imported_module(row["runtime_type"])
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
