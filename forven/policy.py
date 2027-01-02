"""Single source of truth for all pipeline promotion, demotion, and gate policies."""

import copy
import hashlib
import importlib
import json
import logging
import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import mean, pstdev
from typing import Any

from forven import live_evidence, multi_coin, paper_door, paper_pool
from forven.baseline_hurdle import HURDLE_MODES, evaluate_baseline_hurdle, evaluated_hurdle_reason
from forven.db import create_approval, get_db, kv_get, kv_read_scope, kv_replace_if_unchanged, kv_set, log_activity, log_gate_rejection
from forven import pipeline_comparisons, probation_rules, quick_screen_rule
from forven.pipeline_comparisons import record as record_comparison
from forven.dethrone_cooldown import dethrone_cooldown_active_until

from forven.gauntlet import paper_evidence
from forven.gauntlet.engine import RETRYABLE_BLOCK_REASON_CODES
from forven.gauntlet.limits import positive_int
from forven.gauntlet.legitimacy import (
    PARAM_JITTER_MIN_RERUNS,
    jitter_retention_rate,
    measurement_count,
    monte_carlo_tail_drawdown,
    validate_robustness_payload,
    walk_forward_measurements,
    walk_forward_sample,
)
from forven.evidence_quality import PAPER_EXIT_OK_SQL
from forven.gauntlet.models import REPAIRABLE_VALIDATION_STEPS, ROBUSTNESS_STEP_KEYS, normalize_step_key
from forven.gauntlet.settings import (
    PARAM_JITTER_DEFAULT_ITERATIONS,
    PARAM_JITTER_MIN_BARS,
    jitter_max_iterations,
    minimum_fold_trades,
)
from forven.transition_evidence import (
    JOB_SUMMARY_SQL, PAPER_FORWARD_SQL, VALIDATION_PENDING_STATUSES, VISIBLE_BASELINE_SQL, VISIBLE_EVIDENCE_SQL,
    confirmation_metrics, workflow_confirmation,
    evidence_timestamp, is_nonresult_validation_row, result_object, validation_artifacts, validation_job_status, validation_placeholder_current,
)
from forven.transition_evidence import is_errored_validation_row as is_errored_validation_row
from forven.util import normalize_stage

log = logging.getLogger("forven.policy")


class QuickScreenDeferral(str):
    """Testing permits further computation without recording measured success."""

    __slots__ = ("reason_code",)
    reason_code: str

    def __new__(cls, mode: str) -> "QuickScreenDeferral":
        label = "Pipeline testing mode" if mode == "research_testing_mode" else "Paper test mode"
        value = super().__new__(
            cls, f"{label} is active. The Quick Screen score is deferred for research only. "
            "This bypass does not supply evidence for paper or live trading.",
        )
        value.reason_code = mode
        return value


class PaperGatePass(str):
    """Carry the exact read-only evaluation through approval and stage commit."""

    __slots__ = ("paper_evidence", "graded_metrics")
    paper_evidence: paper_evidence.PaperEvidence

    def __new__(cls, text: str, checks: paper_evidence.PaperEvidence) -> "PaperGatePass":
        obj = super().__new__(cls, text)
        obj.paper_evidence = checks
        obj.graded_metrics = None
        return obj

    def __getnewargs__(self) -> tuple[str, paper_evidence.PaperEvidence]:
        return (str(self), self.paper_evidence)


class GateRejection(str):
    """A gate-rejection reason string that carries its taxonomy code STRUCTURALLY.

    Rejection reasons flow from ~84 ``return False, "<reason>"`` sites through the
    gate-evaluation tuples into ``_log_gate_rejection_record``, which decides via
    ``_check_repeated_failure_auto_archive`` whether the rejection COUNTS toward the
    5-strike auto-archive or is EXEMPT (evidence-absence: tests not run, work in
    flight, stale/pending artifacts). That decision historically rode on SUBSTRING
    MATCHING of the human prose (``_extract_reason_code``) — so any reword of an
    exempt rejection silently reclassified it as a COUNTING merit failure and
    wrongly archived healthy strategies (S06127 fold-density 2026-07-06; the
    source-reconciliation-pending case 2026-07-10).

    This subclass is a drop-in ``str`` (wire-compatible with every f-string, DB
    binding, ``.lower()`` and comparison downstream), so existing tuple consumers
    are unaffected. Evidence-absence sites construct it with an explicit
    ``reason_code=`` so classification travels with the value and never depends on
    prose. Plain-string sites keep working through the text-matcher fallback in
    ``_resolve_reason_code``. The tripwire test in tests/test_reason_code_drift.py
    fails if an exempt rejection is reworded without carrying its code.
    """

    __slots__ = ("reason_code", "validation_steps", "evidence_id", "paper_evidence", "graded_metrics")
    reason_code: str | None
    validation_steps: tuple[str, ...]
    evidence_id: str | None

    def __new__(
        cls, text: str, reason_code: str | None = None, *, validation_steps: tuple[str, ...] = (),
    ) -> "GateRejection":
        obj = super().__new__(cls, text)
        obj.reason_code = reason_code
        obj.evidence_id = None
        obj.paper_evidence = None
        obj.graded_metrics = None
        # Only measurements may be repeated in response to a gate.
        # Never use an arbitrary identifier from the message to schedule work.
        obj.validation_steps = tuple(dict.fromkeys(
            key for key in map(normalize_step_key, validation_steps) if key in REPAIRABLE_VALIDATION_STEPS
        ))
        return obj


DEFAULT_PIPELINE_CONFIG = {
    # Active stance preset (relaxed | default | strict | custom). The Default preset
    # IS this DEFAULT_PIPELINE_CONFIG; relaxed/strict are deltas applied in
    # _apply_pipeline_preset. "custom" = per-knob KV overrides used as-is.
    "pipeline_preset": "default",
    "testing_mode": False,
    "quick_screen": {
        # NOTE: the quick-screen backtest WINDOW is not set here. Every automatic
        # backtest (quick-screen, gauntlet optimize/confirm, walk-forward, cost-stress,
        # evolution validation) shares ONE window: the app setting
        # `backtest_duration_days` (Settings > Lab > "Backtest window"). The old
        # quick_screen.lookback_days knob was read by nothing — removed so the config
        # stops implying a per-stage window that never existed.
        "min_total_return_pct": 0.0,
        "max_drawdown_pct": 0.30,
        "min_sharpe": 0.0,
        # P1-10: Overfitting guardrails (mandatory pre-checks before gauntlet)
        "min_is_sharpe": 0.0,         # Gate 1: IS Sharpe >= 0 (reject negative)
        "max_is_maxdd_pct": 0.30,    # Gate 2: IS MaxDD <= 30% (auto-reject exceeded)
        "max_is_oos_ratio": 3.0,      # Gate 3: IS/OOS ratio <= 3x (reject >3x inversion)
        # Gate 4 DISABLED (0.0): win-rate is not a quality signal — momentum/breakout
        # strategies win ~30-40% and profit on payoff ratio, so a 45% floor here
        # auto-rejected an entire legitimate family at the cheapest triage. PF (1.05),
        # IS Sharpe (>=0), drawdown and min-trades still screen. Tail-risk guard
        # (win>70% AND PF<1.5) in brain.py still catches martingale-style curves.
        "min_win_rate": 0.0,          # Gate 4: win-rate floor off (was 0.45)
        # S00552 PF floor enforced at BOTH IS and OOS in the quick-screen gate.
        # Default preset relaxes to 1.0 — keep only a "not a clear loser" screen at
        # the cheapest triage; the Strict preset restores 1.1. (M-15 2026-06-09.)
        "min_profit_factor": 1.0,
        # Guardrail floors that were previously HARDCODED fallbacks inside
        # brain._quick_screen_overfitting_guardrails (Gate5/Gate3). Now preset-driven.
        # Default preset relaxes the entry sample to 20 and DROPS the quick-screen
        # robustness floor to 0: the composite robustness score is EARNED inside the
        # gauntlet (MC/jitter/WFA), so a non-zero floor at quick-screen time is a
        # catch-22 that empties the funnel. Strict preset restores 30 / 40.
        "min_trades": 20,
        "min_robustness_score": 0,
        # Fitness-scorer scaling knobs (score_strategy). Previously hardcoded as
        # min_trades_limit=20 / min_pf_limit=1.3 — now wired so the fitness curve
        # is tunable. Defaults preserve the historical scaling exactly.
        "fitness_min_trades": 20,
        "fitness_min_profit_factor": 1.3,
        # IMPLAUSIBLE-METRICS REJECT (lookahead/data-leak guard). A real crypto
        # strategy on honest data does not reach Sharpe >= 5 or profit factor >= 8
        # — those are the signature of a future-bar leak (e.g. a `.shift(-1)`),
        # which makes BOTH the IS and OOS slices uniformly amazing and so slips
        # past the IS/OOS-gap overfit detector and the win-rate trap (PF too high).
        # A Sharpe pegged at the +/-10 backtest clamp (_MAX_ABS_RISK_RATIO) is
        # always rejected regardless of this ceiling.
        "max_plausible_sharpe": 5.0,
        "max_plausible_profit_factor": 8.0,
        # 2026-10 gate plan, phase 1 (forven/quick_screen_rule.py): the window widens
        # until it holds min_trades, the whole window is judged, and the IS/OOS gap and
        # ratio are recorded. rule="strict" restores the fixed window and split checks.
        **quick_screen_rule.DEFAULTS,
    },
    "gauntlet": {
        # NOTE: the optimize/confirm WINDOW = the global `backtest_duration_days`
        # setting (see quick_screen note above). The old gauntlet.optimization_years
        # knob was read by nothing — removed.
        # "strict live, achievable paper": the gauntlet->paper gate stays
        # reachable in adverse regimes (so the funnel is visibly active) while
        # still rejecting clear losers — min_total_return stays >= 0, PF >= 1.05,
        # and walk_forward is required. The paper->live gate (paper_trading.*)
        # carries the strict forward-edge floors.
        "min_robustness_score": 30,
        "min_total_return_pct": 0.0,
        "max_drawdown_pct": 0.30,
        "min_win_rate": 0.0,
        # Win-rate is OFF as a gauntlet hard gate by default (see quick_screen note);
        # flip on only if you specifically want a win-rate floor at this stage.
        "gauntlet_enforce_win_rate": False,
        "min_trades": 20,
        "min_sharpe": 0.1,
        # Hard IS-Sharpe sanity floor — was a hardcoded 0.3 auto-reject in
        # brain._gauntlet_entry_guardrails that no Settings knob could relax. Now
        # wired: Default 0.0 (reject only genuinely negative IS edge), Strict 0.3.
        "hard_min_is_sharpe": 0.0,
        # S00552 OOS profit-factor floor at the gauntlet->paper gate. 1.05 matches
        # the previously-hardcoded floor (M-15 2026-06-09 audit).
        "min_oos_profit_factor": 1.05,
        # Monte-Carlo 95th-percentile drawdown ceiling (S00552). Explicit default so
        # the ratio-normalizer (F3, now in _RATIO_THRESHOLD_PATHS) has a real fallback
        # instead of 0.0, and so it's a surfaced/wired Settings knob. The paper gate
        # additionally clamps it to <= 0.40 via _PAPER_GATE_FLOORS.
        "mc_max_dd_p95": 0.40,
        # Max minutes a gauntlet async result (optimization) may stay 'running'
        # before the step treats it as a zombie and re-submits — prevents a stuck
        # poll wedging the workflow forever (the step heartbeat hides it from
        # stale-step recovery).
        "async_result_max_age_minutes": 60,
        "required_tests": list(paper_door.DEFAULT_REQUIRED_TESTS),
        # P1-9: Walk-forward hard-pass thresholds
        "wfa_max_degradation": 0.35,
        "wfa_min_oos_trades": 20,
        # OOS folds need only be non-negative to reach paper (achievable paper);
        # demonstrated forward edge is enforced later at the strict paper->live gate.
        "wfa_min_oos_sharpe": 0.0,
        "wfa_min_folds": 2,
        # Baseline hurdle (forven.baseline_hurdle): walk-forward OOS alpha after
        # removing buy-and-hold of the same asset and a zero-search trend rule, same
        # days, same costs. Per-gate mode off|observe|enforce. Observe at ->paper:
        # a measured fail there would archive via the gauntlet sweep on a statistic
        # with a ~13%/yr standard error over two years. Enforce at ->live: a live
        # rejection holds the strategy in paper, it never archives.
        "wfa_baseline_hurdle_paper": "observe",
        "wfa_baseline_hurdle_live": "enforce",
        "wfa_baseline_min_alpha_pct": 0.0,  # annualised alpha must exceed this
        "wfa_baseline_min_alpha_t": 0.0,  # Newey-West t floor on current results
        "wfa_baseline_min_oos_days": 60,  # fewer OOS days = insufficient evidence, never a fail
        # IMPLAUSIBLE-METRICS REJECT (defense-in-depth at the gauntlet->paper gate;
        # the primary catch is in quick_screen). See the quick_screen note above.
        "max_plausible_sharpe": 5.0,
        "max_plausible_profit_factor": 8.0,
    },
    # P25-1: Walk-forward analysis configuration (versioned, explicit).
    "walk_forward": {
        "version": 1,
        "n_folds": 5,
        "in_sample_pct": 0.70,
        "max_bars": 50000,
        "min_oos_days_1h": 30,
        "fee_bps": 4.5,
        "slippage_bps": 2.0,
    },
    # P25-4: Robustness threshold calibration — stricter target bands.
    "robustness_thresholds": {
        "monte_carlo_percentile_min": 0.65,
        # Recalibrated 0.70 -> 0.60: at n~30 reruns a 70% pass-rate has ~8% standard
        # error, so 70% was statistically indistinguishable from 67% — not a
        # meaningful bar. 60% still requires majority stability.
        "param_jitter_pass_rate_min": 0.50,
        # Cost-stress max Sharpe degradation under 2x fees/slippage (live gate).
        # The edge must SURVIVE higher costs, not just clear an absolute floor.
        "cost_stress_max_degradation_pct": 60.0,
        # Minimum baseline trade count before a parameter-jitter sweep runs.
        # Below this, jittering can't measure sensitivity meaningfully and the
        # ~50 reruns just burn compute (degenerate 1-trade baselines hit the
        # 600s timeout). Plain integer (not a ratio/percent) — stored verbatim.
        "param_jitter_min_trades": 10,
        # Compute bounds for the parameter-jitter sweep — the heaviest robustness
        # step (N full-window backtests). Each rerun now spans the baseline's
        # ACTUAL window (capped) instead of a fixed 720-bar slice, so without
        # these the sweep can overrun the step timeout and wedge the gauntlet at
        # param_jitter. All three are wired (Settings > Lab).
        "param_jitter_max_iterations": PARAM_JITTER_DEFAULT_ITERATIONS,
        "param_jitter_max_bars": 4380,  # per-rerun window cap (~6mo @1h); < cost_stress's 8760
        "param_jitter_deadline_seconds": 240,  # minimum time budget; 0 uses the adaptive estimate
        "cost_stress_min_sharpe": 0.3,
        "regime_split_profitable_min": 0.50,
        # Minimum trades a regime must hold to COUNT toward the regime-split diversity
        # verdict. A 1-trade regime is statistically meaningless and must not satisfy the
        # ≥2-regime gate or dilute the profitable-share. Plain integer.
        "regime_split_min_trades_per_regime": 5,
        # DEPRECATED: the gauntlet gate now reads wfa_fold_pass_rate_min (below) as
        # the single fold-pass-rate floor. Retained only for back-compat with any
        # persisted KV payloads; no longer consulted by _evaluate_gauntlet_gate.
        "wfa_pass_rate_band": [0.30, 0.60],
        # Fraction of walk-forward OOS folds that must be positive for the WFA verdict to
        # count as passed at the capital gate. Wired so it can be loosened in adverse regimes.
        # 0.33 = 1 in 3 evaluated folds positive (2/5 on a full 5-fold run): achievable-paper
        # while still requiring multi-fold consistency (not a single lucky fold). The strict
        # paper->live gate enforces edge.
        "wfa_fold_pass_rate_min": 0.33,
        # Minimum OOS trades a walk-forward fold must have to count toward the
        # fold pass-rate. Near-empty folds (a trend system sitting out a flat
        # window) are excluded from BOTH numerator and denominator so they can't
        # drag the pass rate into a false reject. Plain integer.
        "wfa_min_fold_trades": 5,
        # Deflated Sharpe Ratio — computed and surfaced as a ranking signal;
        # hard gate is off by default (walk-forward + baseline hurdle, cost
        # stress, jitter, Monte Carlo, paper confirmation, and the quarterly
        # held-back test carry the merit gates). Operators can still turn it on.
        "deflated_sharpe_gate_enabled": False,
        "min_deflated_sharpe": 0.90,
        "deflated_sharpe_default_trials": 50,
        # Swarm-level selection bias (issue #17): the agents try many sibling
        # strategies per idea-cluster (family x asset) and only survivors reach
        # the gauntlet, so the per-strategy optimizer trial count understates the
        # true selection pressure. When enabled, DSR n_trials is multiplied by
        # (1 + same-cluster siblings that failed on merit within the lookback
        # window; 0 = unbounded). Safe to leave on: it only changes the computed
        # DSR; whether it rejects is the gate switch above.
        "dsr_swarm_trials_enabled": True,
        "dsr_swarm_lookback_days": 90,
        # What the DSR is computed over (2026-10-15; forven.readiness_checks
        # stores both on existing installs once, only where absent).
        # "confirmation_window" scores every trade of the confirmation backtest
        # (in-sample + OOS, both after the optimizer's selection window);
        # "oos" is the legacy ~45-55-trade recent OOS tail.
        "deflated_sharpe_trade_scope": "confirmation_window",
        # "same_origin" counts only failed siblings from the candidate's own
        # search origin (Drop Zone / in-app agents / other source); "all" is the
        # legacy every-origin count. Non-trials never count under either.
        "dsr_swarm_scope": "same_origin",
    },
    "paper_trading": {
        "min_paper_days": 14,
        "min_closed_trades": 10,
        "min_total_return_pct": 0.0,
        "max_drawdown_pct": 0.15,
        # "strict live": enforce the full robustness battery (WFA degradation /
        # absolute OOS Sharpe / OOS trades, MC percentile, cost-stress survival,
        # regime consistency) at the paper->live capital gate. These are demoted to
        # advisory at the gauntlet->paper gate ("achievable paper").
        "live_strict_robustness_enabled": True,
        # S00152 paper->live guardrails (M-15 2026-06-09 audit: previously
        # hardcoded in _evaluate_paper_gate; defaults preserve the enforced
        # values exactly — this is the live-money gate).
        # Hard PF floor for live deployment (evaluated on OOS PF when present).
        "min_profit_factor_live": 1.5,
        # Forward-paper edge floors — define "winning" at the live-money gate.
        # The PF floor above proves HISTORICAL edge; these require the FORWARD
        # paper trades themselves to show real edge (not merely a positive
        # return). Enforced in _evaluate_paper_gate against compute_live_metrics()
        # which derives them from the actual paper PnLs. Set to 0 to disable a
        # floor. min_paper_sharpe is the per-trade t-stat (mean/stdev*sqrt(n)):
        # 1.0 is a meaningful directional floor; raise toward ~1.6-2.0 (the
        # conventional significance band) BEFORE enabling real-money graduation.
        "min_paper_sharpe": 1.0,
        "min_profit_factor_paper": 1.2,
        # PF below this (but >= the floor) passes with a 50% position-size reduction.
        "pf_position_reduction_threshold": 2.0,
        # OOS Sharpe may not exceed IS Sharpe by more than this ratio (OOS>>IS
        # signals a lucky/overfit OOS window).
        "max_oos_is_ratio": 1.5,
        # 2026-10 gate plan: the paper->live forward test. "sequential" waits for
        # live_min_forward_trades closed forward trades over live_min_paper_days,
        # then runs forven.live_evidence's sequential evidence test (forward must
        # track backtest; combined evidence must clear a bar corrected for the
        # paper-pool size at live_sequential_alpha) in place of the fixed forward
        # Sharpe/PF floors above. "fixed" is the pre-plan rule (min_paper_days,
        # min_closed_trades, min_paper_sharpe, min_profit_factor_paper).
        **live_evidence.DEFAULTS,
        # 2026-10 gate plan, phase 5: a paper strategy whose breadth test reads
        # "general" paper-trades its home coin plus the coins where the rule made
        # money, up to multi_coin_max_coins, as one record (forven.multi_coin).
        # Paper only; the Strict paper preset switches it off.
        **multi_coin.DEFAULTS,
    },
    # 2026-10 gate plan: which gauntlet checks block entry to paper ("enforce")
    # and which are recorded there and enforced at paper->live ("observe").
    # mode "strict" is the Strict paper preset (the pre-plan door). See
    # forven.paper_door.
    "paper_door": dict(paper_door.DEFAULTS),
    # 2026-10 gate plan: paper is a managed pool (forven.paper_pool). Caps are
    # optional (0 = no limit) and all off by default: per coin since 2026-10-20,
    # total and per family since 2026-10-23, because each paper strategy is its
    # own simulated test (~85 ms of scan compute per strategy on 1,500 bars). If
    # an operator sets a cap, strategies that pass the door while it is full
    # wait in a queue ranked by trade pace and timeframe first, then their
    # recorded evidence. Paper strategies whose forward record shows them
    # losing are retired (archived as paper_retired:<why>).
    "paper_pool": {
        "max_strategies": 0,
        "max_per_market": 0,
        "max_per_family": 0,
        "retire_enabled": True,
        "retire_min_trades": 10,
        "retire_max_t_stat": -1.0,
        "retire_max_drawdown_pct": 0.15,
        "retire_idle_days": 60,
        # Retire when the sequential evidence test fails (forward significantly
        # worse than the backtest, or significantly losing).
        "retire_on_sequential_fail": True,
        # Retire when the one-shot held-back test failed: with these parameters
        # the strategy can never pass the live gate.
        "retire_on_holdout_fail": True,
        # Retire when a current live-required robustness test has a measured
        # failure: with these parameters the strategy can never pass the live gate.
        "retire_on_robustness_fail": True,
        # Retire when the edge is under the probation cost bar in the backtest
        # AND over this many matching home-coin paper trades (0 = never).
        "retire_edge_min_trades": 20,
        # Submit a paper strategy's frozen rule on up to this many coins its
        # breadth test rates as working, as single-coin siblings (0 = off).
        "auto_port_max": 2,
    },
    "dethrone": {
        # Paper soak protection (2026-07-06 operator request): a paper strategy
        # may not be RECOMMENDED for dethrone until it has had a chance to
        # prove itself. Hard floor of paper_min_soak_days; low-frequency
        # strategies (fewer than paper_min_closed_trades forward executions —
        # some trade once a week or less) stay protected up to
        # paper_max_soak_days. Operator force-demotions bypass this entirely.
        "paper_min_soak_days": 7,
        "paper_max_soak_days": 14,
        "paper_min_closed_trades": 5,
    },
    "live_graduated": {
        "allocation_schedule": [
            {"week_start": 1, "week_end": 2, "allocation_pct": 25},
            {"week_start": 3, "week_end": 4, "allocation_pct": 50},
            {"week_start": 5, "week_end": 999, "allocation_pct": 100},
        ],
        "decay_kill_switch_pct": 0.30,
    },
    # Live probation (2026-10 probation plan): a short paper confirmation, then
    # real money at a fraction of normal size that grows with the live record,
    # and automatic demotion when live results leave the backtest's range.
    # Thresholds only; what Forven does on its own is switched separately
    # (forven.probation automation, typed confirmation).
    "probation": dict(probation_rules.DEFAULTS),
    # Absolute anti-bypass floors clamped onto the promotion gates. FULLY EDITABLE —
    # these bound how far a relaxed preset / custom config / automated caller can
    # soften the path, but the operator can change them from Settings. Set a floor to
    # 0 (or a *_max_* ceiling to 1.0) to remove that rail entirely. paper_entry keys
    # clamp the gauntlet->paper gate (no real capital); live_* clamp the paper->live
    # (real money) gate — loosen those with care.
    "safety_floors": {
        "min_trades": 3,
        "min_robustness_score": 0.0,
        "mc_max_dd_p95": 0.50,
        "wfa_fold_pass_rate_min": 0.20,
        # Minimum judgeable WFA folds behind a ->paper promotion. Mirrors
        # _PAPER_GATE_FLOORS["wfa_min_folds"]; clamps gauntlet.wfa_min_folds from
        # below so relaxing that knob to 1 cannot promote off one lucky OOS window.
        "wfa_min_folds": 2,
        "param_jitter_pass_rate_min": 0.30,
        "live_min_closed_trades": 3,
        "live_max_drawdown_pct": 0.25,
    },
}

# --- Stance presets -------------------------------------------------------------
# "achievable paper, strict live": presets relax the path TO paper (no real capital
# at risk there) while the paper->live gate (paper_trading.*) stays the real filter.
# The Default preset == DEFAULT_PIPELINE_CONFIG, so it carries no deltas. Relaxed and
# Strict override specific knobs. Anything a preset (or custom config) sets is still
# clamped by the absolute anti-bypass floors (_PAPER_GATE_FLOORS for ->paper, and the
# inline live floors in _evaluate_paper_gate), so no preset can admit a 0-trade or
# 80%-drawdown strategy.
PIPELINE_PRESETS = {
    "default": {},
    "relaxed": {
        # min_is_sharpe MUST be listed even at 0.0: presets are re-applied as deltas over
        # a fully-materialized stored config, so omitting it would let a prior preset's
        # value (strict sets 0.2) survive a strict→relaxed switch, leaving "relaxed"
        # stricter than default on the IS-Sharpe axis.
        "quick_screen": {"min_trades": 5, "min_robustness_score": 0, "min_profit_factor": 1.0, "min_is_sharpe": 0.0},
        "gauntlet": {
            "min_trades": 5,
            "min_sharpe": 0.0,
            "hard_min_is_sharpe": 0.0,
            "min_robustness_score": 20,
            "required_tests": ["walk_forward"],
        },
        "robustness_thresholds": {"wfa_fold_pass_rate_min": 0.25, "param_jitter_pass_rate_min": 0.40},
        "paper_trading": {
            "min_closed_trades": 5,
            "min_paper_days": 7,
            "min_paper_sharpe": 0.0,
            "min_profit_factor_live": 1.2,
        },
    },
    "strict": {
        "quick_screen": {"min_trades": 30, "min_robustness_score": 40, "min_profit_factor": 1.1, "min_is_sharpe": 0.2},
        "gauntlet": {
            "min_trades": 30,
            "min_sharpe": 0.5,
            "hard_min_is_sharpe": 0.3,
            "min_robustness_score": 50,
            "required_tests": list(paper_door.DEFAULT_REQUIRED_TESTS),
        },
        "robustness_thresholds": {"wfa_fold_pass_rate_min": 0.50, "param_jitter_pass_rate_min": 0.60},
        "paper_trading": {
            "min_closed_trades": 50,
            "min_paper_days": 21,
            "min_paper_sharpe": 1.0,
            "min_profit_factor_live": 1.5,
        },
    },
}


def _apply_pipeline_preset(merged: dict, preset_name: object) -> None:
    """Deep-merge a stance preset's deltas into ``merged`` in place (one level deep,
    matching _normalize_pipeline_config's own section merge). Unknown names and
    "default"/"custom" leave the base untouched so per-knob KV overrides win as-is."""
    name = str(preset_name or "default").strip().lower()
    deltas = PIPELINE_PRESETS.get(name)
    if not deltas:
        return
    for section, knobs in deltas.items():
        if isinstance(knobs, dict) and isinstance(merged.get(section), dict):
            merged[section].update(copy.deepcopy(knobs))
        else:
            merged[section] = copy.deepcopy(knobs)


_GAUNTLET_VALIDATION_TYPES = ["walk_forward", "monte_carlo", "param_jitter", "cost_stress", "regime_split"]

_GAUNTLET_SUCCESS_STATUSES = {"succeeded", "success", "pass", "passed", "done", "completed", "complete", "ok"}
_GAUNTLET_FAILURE_STATUSES = {
    "fail",
    "failed",
    "failure",
    "error",
    "errored",
    "cancelled",
    "canceled",
    "blocked",
    "rejected",
}


_RATIO_THRESHOLD_PATHS = (
    ("quick_screen", "max_drawdown_pct"),
    ("gauntlet", "max_drawdown_pct"),
    ("paper_trading", "max_drawdown_pct"),
    ("live_graduated", "decay_kill_switch_pct"),
    # Fraction-of-folds floor: operators reasonably enter 60 (percent) where the
    # config canonically stores 0.60; without normalization a raw 60 makes the
    # WFA fold gate unsatisfiable (pass_rate <= 1.0 < 60).
    ("robustness_thresholds", "wfa_fold_pass_rate_min"),
    # F3 (2026-06-15): surfaced in Settings with %-based UX — normalize so operators
    # may enter 40 / 0.40 (or 60 / 0.60) interchangeably for the gauntlet->paper gate.
    ("gauntlet", "mc_max_dd_p95"),
    ("robustness_thresholds", "param_jitter_pass_rate_min"),
    # Same fraction-in-[0,1] shape and same %-habit risk as the rails above: a
    # percent-style entry (65 / 50) would otherwise be compared against a 0–1 measurement
    # and silently break the Monte-Carlo / regime-split gates.
    ("robustness_thresholds", "monte_carlo_percentile_min"),
    ("robustness_thresholds", "regime_split_profitable_min"),
    # safety_floors ratio rails — accept percent (40) or fraction (0.40) like the gate
    # twins above, so a percent-habit entry can't store a raw 40 and silently no-op a
    # rail (incl. the real-money live_max_drawdown_pct ceiling).
    ("safety_floors", "mc_max_dd_p95"),
    ("safety_floors", "wfa_fold_pass_rate_min"),
    ("safety_floors", "param_jitter_pass_rate_min"),
    ("safety_floors", "live_max_drawdown_pct"),
    ("paper_pool", "retire_max_drawdown_pct"),
    # Legacy keys preserved for backward compatibility.
    ("paper_gate", "max_drawdown_pct"),
    ("retirement", "max_drawdown_pct"),
    ("decay", "degradation_threshold"),
)


def _coerce_ratio_threshold(value: object, default: float) -> float:
    """Accept either fraction (0.40) or percent points (40) and return fraction."""
    try:
        parsed = float(value)
    except Exception:
        parsed = float(default)

    if not math.isfinite(parsed):
        return float(default)
    if parsed < 0:
        parsed = 0.0
    if parsed > 1.0:
        parsed = parsed / 100.0
    if parsed > 1.0:
        parsed = 1.0
    return float(parsed)


# Ratio thresholds that the settings UI presents with a "%" unit. The policy
# config canonically stores these as fractions (0.30); the UI contract is whole
# percent (30). Conversion happens exactly once, at the settings read boundary.
_UI_PERCENT_THRESHOLD_PATHS = (
    ("gauntlet", "mc_max_dd_p95"),
    ("robustness_thresholds", "wfa_fold_pass_rate_min"),
    ("robustness_thresholds", "param_jitter_pass_rate_min"),
    ("quick_screen", "max_drawdown_pct"),
    ("gauntlet", "max_drawdown_pct"),
    ("paper_trading", "max_drawdown_pct"),
    ("live_graduated", "decay_kill_switch_pct"),
    ("paper_pool", "retire_max_drawdown_pct"),
)


def pipeline_thresholds_for_display(config: dict) -> dict:
    """Deep-copy ``config`` with ratio thresholds expressed as whole percent.

    ``load_pipeline_config`` always returns these fields as normalized
    fractions in [0, 1], so the conversion here is exact (no heuristics):
    0.30 -> 30. The UI sends fractions on save to disambiguate 1% from
    a stored ratio of 1. Legacy whole-percent values above 1 remain supported.
    """
    out = copy.deepcopy(config) if isinstance(config, dict) else {}
    robustness = out.get("robustness_thresholds")
    if isinstance(robustness, dict):
        if "wfa_min_fold_trades" in robustness:
            robustness["wfa_min_fold_trades"] = minimum_fold_trades(robustness)
        if "param_jitter_max_iterations" in robustness:
            robustness["param_jitter_max_iterations"] = jitter_max_iterations(robustness)
    for section, field in _UI_PERCENT_THRESHOLD_PATHS:
        payload = out.get(section)
        if not isinstance(payload, dict) or field not in payload:
            continue
        try:
            value = float(payload[field])
        except (TypeError, ValueError):
            continue
        if 0.0 <= value <= 1.0:
            payload[field] = round(value * 100.0, 2)
    return out


def _normalize_pipeline_config(config: dict | None) -> dict:
    """Merge defaults and normalize ratio-based thresholds to fractions."""
    merged = copy.deepcopy(DEFAULT_PIPELINE_CONFIG)
    raw = config if isinstance(config, dict) else {}

    # Apply the stance preset over DEFAULT first (handles a sparse config that carries
    # only pipeline_preset, e.g. a fresh selection with no materialized knobs).
    _apply_pipeline_preset(merged, raw.get("pipeline_preset"))

    for key, val in raw.items():
        if isinstance(val, dict) and key in merged and isinstance(merged[key], dict):
            merged[key].update(val)
        else:
            # Legacy ratio aliases may be normalized in place below. Keep the
            # original KV snapshot intact for the conditional repair.
            merged[key] = val.copy() if isinstance(val, dict) else val

    # Ensure testing_mode is boolean
    if "testing_mode" in merged:
        val = merged["testing_mode"]
        if isinstance(val, str):
            merged["testing_mode"] = val.lower() in ("true", "1", "yes", "on")
        else:
            merged["testing_mode"] = bool(val)

    # Legacy compatibility: map old gate payloads into the new 4-step schema.
    legacy_paper_gate = raw.get("paper_gate") if isinstance(raw.get("paper_gate"), dict) else {}
    legacy_deploy_gate = raw.get("deploy_gate") if isinstance(raw.get("deploy_gate"), dict) else {}
    legacy_retirement = raw.get("retirement") if isinstance(raw.get("retirement"), dict) else {}
    legacy_decay = raw.get("decay") if isinstance(raw.get("decay"), dict) else {}

    quick_screen = merged.get("quick_screen", {})
    if not isinstance(quick_screen, dict):
        quick_screen = {}
        merged["quick_screen"] = quick_screen
    # An EXPLICIT quick_screen edit must win over the legacy paper_gate alias.
    # _normalize republishes paper_gate on every save (see below), and the Settings
    # save round-trips the whole config, so paper_gate is ALWAYS present in raw --
    # mapping it back unconditionally clobbered a user's freshly-saved quick_screen
    # value (e.g. max_drawdown_pct 0.50 reverting to the stale alias's 0.30). Only
    # apply the back-mapping for keys the user did NOT explicitly set this save.
    explicit_qs_cfg = raw.get("quick_screen") if isinstance(raw.get("quick_screen"), dict) else {}
    if legacy_paper_gate:
        if "min_sharpe" in legacy_paper_gate and "min_sharpe" not in explicit_qs_cfg:
            quick_screen["min_sharpe"] = legacy_paper_gate.get("min_sharpe")
        if "max_drawdown_pct" in legacy_paper_gate and "max_drawdown_pct" not in explicit_qs_cfg:
            quick_screen["max_drawdown_pct"] = legacy_paper_gate.get("max_drawdown_pct")

    paper_trading = merged.get("paper_trading", {})
    if not isinstance(paper_trading, dict):
        paper_trading = {}
        merged["paper_trading"] = paper_trading
    explicit_paper_cfg = raw.get("paper_trading") if isinstance(raw.get("paper_trading"), dict) else {}
    # ARCH-01 (2026-07-25): same explicit-wins rule as the paper_gate block above --
    # the deploy_gate back-map ran UNCONDITIONALLY, so the three paper->live knobs it
    # owns (min_paper_days / min_closed_trades / min_total_return_pct) were effectively
    # READ-ONLY from Settings: the save round-trips the republished (stale) alias,
    # _normalize overwrote the operator's new value from it, and load_pipeline_config
    # then SELF-HEALED KV with the reverted value as though the operator chose it.
    # These are real-capital thresholds; an operator raising min_paper_days must stick.
    if legacy_deploy_gate:
        if "min_paper_days" in legacy_deploy_gate and "min_paper_days" not in explicit_paper_cfg:
            paper_trading["min_paper_days"] = legacy_deploy_gate.get("min_paper_days")
        if "min_paper_trades" in legacy_deploy_gate and "min_closed_trades" not in explicit_paper_cfg:
            paper_trading["min_closed_trades"] = legacy_deploy_gate.get("min_paper_trades")
        if (
            "min_total_return_pct" in legacy_deploy_gate
            and "min_total_return_pct" not in explicit_paper_cfg
        ):
            paper_trading["min_total_return_pct"] = legacy_deploy_gate.get("min_total_return_pct")

    if (
        legacy_retirement
        and "max_drawdown_pct" in legacy_retirement
        and "max_drawdown_pct" not in explicit_paper_cfg
    ):
        # Legacy retirement drawdown maps to the modern paper_trading drawdown gate.
        paper_trading["max_drawdown_pct"] = legacy_retirement.get("max_drawdown_pct")

    live_graduated = merged.get("live_graduated", {})
    if not isinstance(live_graduated, dict):
        live_graduated = {}
        merged["live_graduated"] = live_graduated
    # ARCH-01: explicit-wins here too. decay.degradation_threshold is the republished
    # alias of live_graduated.decay_kill_switch_pct — the LIVE decay kill switch — so
    # the same unconditional back-map made that real-money knob unsettable from the UI.
    explicit_live_cfg = raw.get("live_graduated") if isinstance(raw.get("live_graduated"), dict) else {}
    if (
        legacy_decay
        and "degradation_threshold" in legacy_decay
        and "decay_kill_switch_pct" not in explicit_live_cfg
    ):
        live_graduated["decay_kill_switch_pct"] = legacy_decay.get("degradation_threshold")

    # Named-preset AUTHORITY: a deliberately-chosen stance (relaxed/strict) must win
    # over a fully-materialized stored knob snapshot. load_pipeline_config self-heals
    # the KV to a complete dict (incl. the legacy deploy_gate alias) and the Settings
    # save round-trips the whole config, so the raw overlay AND the legacy back-mapping
    # above otherwise clobber the preset deltas and make the selector INERT (picking
    # Strict would store the stance but keep running the looser values). Re-apply the
    # deltas HERE — after the legacy paper_gate/deploy_gate mapping — so the preset
    # takes effect end-to-end (incl. the deploy_gate alias republished below).
    # 'default'/'custom'/absent leave the raw per-knob values winning, so manual edits
    # stick (the UI flips the selector to "custom" the moment a knob is edited).
    _preset_name = str(raw.get("pipeline_preset") or "").strip().lower()
    if _preset_name in ("relaxed", "strict"):
        _apply_pipeline_preset(merged, _preset_name)

    for section, field in _RATIO_THRESHOLD_PATHS:
        section_payload = merged.get(section, {})
        if not isinstance(section_payload, dict):
            section_payload = {}
            merged[section] = section_payload
        default_value = float(DEFAULT_PIPELINE_CONFIG.get(section, {}).get(field, 0.0))
        section_payload[field] = _coerce_ratio_threshold(section_payload.get(field), default_value)

    # Publish backward-compatible aliases so existing callers keep working. These are
    # DERIVED VIEWS of the modern sections, never a source of truth — the back-mapping
    # above is now explicit-wins so a republished (stale) alias round-tripped by the
    # Settings save can no longer revert an operator edit (ARCH-01). Do NOT delete the
    # aliases: they still have live consumers outside this module —
    # strategies/fitness.py (paper_gate/deploy_gate.min_fitness, retirement.max_fitness),
    # evolution.py (retirement), and monitoring.py / bot.py / brain.py
    # (decay.degradation_threshold + decay.window_hours).
    merged["paper_gate"] = {
        "min_sharpe": float(merged["quick_screen"].get("min_sharpe", 1.0)),
        "max_drawdown_pct": float(merged["quick_screen"].get("max_drawdown_pct", 0.25)),
        "min_profit_factor": 1.0,
        "min_trades": 5,
    }
    merged["deploy_gate"] = {
        "min_paper_trades": int(merged["paper_trading"].get("min_closed_trades", 10)),
        "min_total_return_pct": float(merged["paper_trading"].get("min_total_return_pct", 0.0)),
        "min_paper_days": int(merged["paper_trading"].get("min_paper_days", 14)),
        "min_fitness": 0,
    }
    merged["retirement"] = {"max_fitness": 0, "max_drawdown_pct": float(merged["paper_trading"].get("max_drawdown_pct", 0.25))}
    merged["decay"] = {
        "window_hours": 72,
        "degradation_threshold": float(merged["live_graduated"].get("decay_kill_switch_pct", 0.30)),
        "min_trades": 5,
    }

    # The paper door block is enum-shaped: keep only recognised values so a typo
    # in a stored config can never silently open (or close) the door.
    merged["paper_door"] = paper_door.normalize(merged.get("paper_door"))

    # Older saves materialized require_walk_forward=False even on untouched
    # profiles. Apply the same rule to the API, presets and writer-side reads.
    # Preserve all independent operator choices, including stricter regime checks.
    if not isinstance(merged.get("probation"), dict):
        merged["probation"] = dict(probation_rules.DEFAULTS)
    merged["probation"]["require_walk_forward"] = True

    # Earlier reads and unrelated saves materialized a two-test Default.
    # A per-field edit selects Custom. An explicit list from before the
    # preset selector must also survive the next read as an operator choice.
    gauntlet = merged["gauntlet"]
    required = gauntlet.get("required_tests")
    steps = {normalize_step_key(name) for name in required} if isinstance(required, list) else set()
    if not isinstance(required, list) or steps.difference(ROBUSTNESS_STEP_KEYS):
        # A malformed saved list cannot authorize a smaller battery. In
        # particular, dropping blank entries can recreate the old two-test
        # Default after the upgrade. [] is the existing all-tests setting.
        log.warning("Invalid saved required_tests %s, requiring all grades", required)
        gauntlet["required_tests"] = []
    elif steps == {"walk_forward", "parameter_jitter"}:
        if _preset_name == "default":
            gauntlet["required_tests"] = list(paper_door.DEFAULT_REQUIRED_TESTS)
        elif not _preset_name:
            merged["pipeline_preset"] = "custom"
    # Empty means all. A nonempty list cannot drop the out-of-sample gate.
    elif required and "walk_forward" not in steps:
        log.warning("Invalid required_tests %s, restoring mandatory walk-forward and default grades", required)
        gauntlet["required_tests"] = [] if "regime_split" in steps else list(paper_door.DEFAULT_REQUIRED_TESTS)

    return merged


def pipeline_preset_bundle(name: str) -> dict[str, dict[str, Any]]:
    """Return only stance-controlled settings so applying one preserves independent safeguards."""
    if name not in PIPELINE_PRESETS:
        raise ValueError("pipeline_preset must be relaxed, default, strict or custom")
    bundle: dict[str, dict[str, Any]] = {}
    for deltas in PIPELINE_PRESETS.values():
        for section, fields in deltas.items():
            for key in fields:
                bundle.setdefault(section, {})[key] = copy.deepcopy(DEFAULT_PIPELINE_CONFIG[section][key])
    _apply_pipeline_preset(bundle, name)
    return bundle


def _validate_pipeline_patch(updates: dict) -> None:
    """Reject unsafe or unreadable values before applying a Settings edit."""
    if "pipeline_preset" in updates:
        name = updates["pipeline_preset"]
        if not isinstance(name, str) or name not in (*PIPELINE_PRESETS, "custom"):
            raise ValueError("pipeline_preset must be relaxed, default, strict or custom")
    if "testing_mode" in updates and not isinstance(updates["testing_mode"], bool):
        raise ValueError("testing_mode must be true or false")
    for section, fields in updates.items():
        defaults = DEFAULT_PIPELINE_CONFIG.get(section)
        if not isinstance(defaults, dict):
            continue
        if not isinstance(fields, dict):
            raise ValueError(f"{section} must be an object of settings")
        for key, value in fields.items():
            default = defaults.get(key)
            path = f"{section}.{key}"
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{path} must be true or false")
                if path == "probation.require_walk_forward" and not value:
                    raise ValueError("Walk-forward consistency is required before real-money probation.")
            elif isinstance(default, (float, int)):
                number = _coerce_optional_float(value)
                if isinstance(value, bool) or number is None:
                    raise ValueError(f"{path} must be a finite number")
                fractional = key == "min_robustness_score" or path in {
                    "paper_trading.min_paper_days", "dethrone.paper_min_soak_days", "dethrone.paper_max_soak_days",
                }
                if isinstance(default, int) and not number.is_integer() and not fractional:
                    raise ValueError(f"{path} must be a whole number")
                if (section, key) in _RATIO_THRESHOLD_PATHS and not 0 <= number <= 100:
                    raise ValueError(f"{path} must be a fraction or percentage between 0 and 100")
                if key in ("min_deflated_sharpe", "live_backtest_weight", "live_sequential_alpha") and not 0 <= number <= 1:
                    raise ValueError(f"{path} must be between 0 and 1")
                if key == "min_robustness_score" and not 0 <= number <= 100:
                    raise ValueError(f"{path} must be between 0 and 100")
                if key == "param_jitter_max_iterations" and number < PARAM_JITTER_MIN_RERUNS:
                    raise ValueError(f"{path} requires at least {PARAM_JITTER_MIN_RERUNS} reruns for a verdict")
                if key == "param_jitter_max_bars" and number < PARAM_JITTER_MIN_BARS:
                    raise ValueError(f"{path} requires at least {PARAM_JITTER_MIN_BARS} bars per rerun")
                if key == "param_jitter_deadline_seconds":
                    from forven.robustness.engine import _PARAM_JITTER_DEADLINE_CEILING

                    if not 0 <= number <= _PARAM_JITTER_DEADLINE_CEILING:
                        raise ValueError(f"{path} must be between 0 and {_PARAM_JITTER_DEADLINE_CEILING} seconds")
                if key == "wfa_min_fold_trades" and number < 1:
                    raise ValueError(f"{path} requires at least one out-of-sample trade per fold")
                if key.endswith(("_trades", "_days", "_minutes", "_strategies", "_folds")) and number < 0:
                    raise ValueError(f"{path} cannot be negative")
                fields[key] = int(number) if isinstance(default, int) and number.is_integer() else number
            elif key == "required_tests":
                if not isinstance(value, list) or any(normalize_step_key(item) not in ROBUSTNESS_STEP_KEYS for item in value):
                    raise ValueError(f"{path} must list known Gauntlet tests")
                if value and "walk_forward" not in {normalize_step_key(item) for item in value}:
                    raise ValueError(f"{path} must include walk_forward or be empty to require all tests")
            elif path in ("gauntlet.wfa_baseline_hurdle_paper", "gauntlet.wfa_baseline_hurdle_live"):
                if value not in HURDLE_MODES:
                    raise ValueError(f"{path} must be off, observe or enforce")
            elif path == "quick_screen.rule" and value not in quick_screen_rule.RULES:
                raise ValueError(f"{path} must be fair_sample or strict")
            if section == "paper_door" and paper_door.normalize(fields).get(key) != fields[key]:
                raise ValueError(f"{path} has an unsupported value")


def merge_pipeline_patch(current: dict, updates: dict) -> dict:
    """Resolve one sparse operator edit without resetting unrelated or legacy settings."""
    patch = copy.deepcopy(updates)
    _validate_pipeline_patch(patch)
    candidate = copy.deepcopy(current)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(candidate.get(key), dict):
            candidate[key].update(value)
        else:
            candidate[key] = value

    # Default has no deltas on a fresh install. Selecting it after Strict must
    # actually restore the Default values of all the keys a stance can change.
    requested = patch.get("pipeline_preset")
    if requested in PIPELINE_PRESETS:
        for section, values in pipeline_preset_bundle(requested).items():
            candidate[section].update(values)
    elif requested is None and candidate.get("pipeline_preset") in PIPELINE_PRESETS:
        # A direct per-field edit has the same effect as editing the form, even
        # when the stance picker isn't mounted (e.g. a settings search result).
        owned = pipeline_preset_bundle("default")
        if any(
            key in patch.get(section, {}) and candidate[section][key] != current[section].get(key)
            for section, fields in owned.items() for key in fields
        ):
            candidate["pipeline_preset"] = "custom"

    if "probation" in patch:
        effective = probation_rules.settings(candidate)
        checked = set(patch["probation"]) & probation_rules.DEFAULTS.keys()
        if "start_size_pct" in checked:
            checked.add("step_size_pct")
        if "step_trades" in checked:
            checked.add("graduate_trades")
        for key in checked:
            if effective[key] != candidate["probation"][key]:
                raise ValueError(f"probation.{key} is outside its valid range or conflicts with another size or trade step")
    return _normalize_pipeline_config(candidate)


_ASSESSMENT_CONFIG: ContextVar[dict | None] = ContextVar("assessment_config", default=None)


@contextmanager
def assessment_config(config: dict) -> Iterator[None]:
    """Pin one threshold snapshot across the nested readers of a status report."""
    token = _ASSESSMENT_CONFIG.set(config)
    try:
        yield
    finally:
        _ASSESSMENT_CONFIG.reset(token)


def pipeline_config_for_storage(normalized: dict, *sources: dict | None) -> dict:
    """Keep an inherited confidence default distinct from an explicit saved switch.

    The historical readiness migration enables a stored False exactly once.
    A diagnostic read or unrelated threshold edit must not create that input.
    """
    key = "deflated_sharpe_gate_enabled"
    for source in sources:
        limits = source.get("robustness_thresholds") if isinstance(source, dict) else None
        if isinstance(limits, dict) and key in limits:
            return normalized
    limits = dict(normalized["robustness_thresholds"])
    limits.pop(key, None)
    return {**normalized, "robustness_thresholds": limits}


def pipeline_storage_patch(updates: dict) -> dict:
    """Prepare a sparse settings edit inside the caller's KV write transaction."""
    raw = kv_get("forven:pipeline_thresholds")
    merged = merge_pipeline_patch(_normalize_pipeline_config(raw), updates)
    return pipeline_config_for_storage(merged, raw, updates)


def load_pipeline_config() -> dict:
    """Load pipeline thresholds from KV store, fallback to defaults."""
    snapshot = _ASSESSMENT_CONFIG.get()
    if snapshot is not None:
        return copy.deepcopy(snapshot)
    config = kv_get("forven:pipeline_thresholds")
    normalized = _normalize_pipeline_config(config if isinstance(config, dict) else None)

    # A diagnostic read or scheduler tick may race an operator save. Repair
    # only the version we read, and use the winning settings if it changed.
    if isinstance(config, dict) and config != normalized:
        repair = pipeline_config_for_storage(normalized, config)
        if repair != config and not kv_replace_if_unchanged("forven:pipeline_thresholds", config, repair):
            latest = kv_get("forven:pipeline_thresholds")
            return _normalize_pipeline_config(latest if isinstance(latest, dict) else None)
    return normalized

def save_pipeline_config(config: dict) -> None:
    """Save pipeline thresholds to KV store."""
    kv_set("forven:pipeline_thresholds", pipeline_config_for_storage(_normalize_pipeline_config(config), config))

def validate_backtest_metrics(metrics: dict) -> tuple[bool, float, str]:
    """
    Validate backtest metrics for overfitting guardrails.
    
    Checks:
    1. IS/OOS Sharpe gap - rejects strategies where in-sample Sharpe minus 
       out-of-sample Sharpe exceeds 0.5 points (prevents overfitted strategies)
    2. Robustness penalties for gauntlet gate:
       - IS/OOS gap > 0.20: penalize fitness by 20 points
       - MaxDD > 30%: penalize fitness by 15 points  
       - Trade count < 50: penalize fitness by 10 points
    
    Returns:
        tuple: (is_valid, fitness_score, rejection_reason)
        - is_valid: False if metrics fail validation
        - fitness_score: 0.0 if rejected, otherwise calculated fitness
        - rejection_reason: empty string if passed, otherwise describes the failure
    """
    rejection_reason = ""
    penalty = 0.0

    # MATH-02: reject statistically meaningless single-trade strategies.
    # Sharpe/Sortino with one trade have zero degrees of freedom and any
    # downstream comparison against a threshold is noise-driven.
    total_trades_for_check = int(metrics.get("total_trades", 0) or 0)
    if total_trades_for_check < 2:
        rejection_reason = f"Insufficient trade count: {total_trades_for_check} < 2 (Sharpe undefined)"
        log.warning(f"Strategy rejected: {rejection_reason}")
        return False, 0.0, rejection_reason

    # MATH-02: penalize <5 trades (statistically weak) before scoring.
    if total_trades_for_check < 5:
        penalty += 30.0
        rejection_reason = f"Trade count: {total_trades_for_check} < 5 (-30 pts, statistically weak)"

    # Check for IS/OOS Sharpe gap guardrail (hard reject at 0.5)
    is_sharpe = metrics.get("is_sharpe")
    oos_sharpe = metrics.get("oos_sharpe")
    
    if is_sharpe is not None and oos_sharpe is not None:
        # The IS/OOS Sharpe gap is a DIVERGENCE magnitude — instability is bad in BOTH
        # directions: classic overfit (IS >> OOS) AND lucky-OOS noise (OOS >> IS, e.g.
        # IS -1.58 / OOS +2.34 on a handful of trades). The old SIGNED `is - oos` only
        # caught IS >> OOS, so a lucky-OOS context (signed value negative) sailed under
        # the threshold, scored high on its OOS-weighted fitness, won the cross-asset
        # "best" selection, got the strategy re-homed onto the wrong asset, and was then
        # rejected by the promotion gate — archiving good strategies. abs() catches both.
        gap = abs(is_sharpe - oos_sharpe)
        if gap > 1.5:
            rejection_reason = f"IS/OOS Sharpe gap too large: {gap:.2f} > 1.5 (is_sharpe={is_sharpe:.2f}, oos_sharpe={oos_sharpe:.2f})"
            log.warning(f"Strategy rejected: {rejection_reason}")
            return False, 0.0, rejection_reason

        # Robustness penalty: IS/OOS gap > 0.50
        if gap > 0.50:
            penalty += 20.0
            rejection_reason = f"IS/OOS gap penalty: {gap:.2f} > 0.50 (-20 pts)"
    
    # Robustness penalty: MaxDD > 50%
    max_dd = abs(metrics.get("max_drawdown_pct", 0))
    if max_dd > 0.50:
        penalty += 15.0
        rejection_reason = f"MaxDD penalty: {max_dd*100:.1f}% > 50% (-15 pts)" + (f"; {rejection_reason}" if rejection_reason else "")
    
    # Robustness penalty: Trade count < 20
    total_trades = metrics.get("total_trades", 0)
    if total_trades < 20:
        penalty += 10.0
        rejection_reason = f"Trade count penalty: {total_trades} < 20 (-10 pts)" + (f"; {rejection_reason}" if rejection_reason else "")
    
    if penalty > 0:
        log.warning(f"Robustness penalties applied: -{penalty:.1f} points. {rejection_reason}")
    
    return True, penalty, rejection_reason


def is_degenerate_backtest_metrics(
    metrics: dict, *, min_total_trades: int = 10, min_is_trades: int = 1
) -> bool:
    """True for a statistically meaningless backtest slice: too few trades OR zero
    in-sample trades.

    Such a slice yields a lucky high Sharpe (few all-winning OOS trades, IS Sharpe
    0.00). In the Sharpe-dominated timeframe-sweep selector that lucky slice OUTSCORES
    an honest 100+-trade run, so its contaminated metrics get persisted to
    strategies.metrics — which the gate then reads as IS Sharpe 0.00 / <5 trades and
    rejects, re-archiving an otherwise-healthy strategy on every retry. Used both to
    keep a degenerate slice from winning the sweep AND from locking out an honest
    rerun via the best-of-Sharpe merge. Fail-safe (returns False on any error)."""
    try:
        if not isinstance(metrics, dict) or not metrics:
            return False
        total = float(metrics.get("total_trades") or metrics.get("num_trades") or 0)
        is_block = metrics.get("in_sample") if isinstance(metrics.get("in_sample"), dict) else {}
        is_trades = float(
            is_block.get("total_trades")
            or is_block.get("num_trades")
            or is_block.get("trades")
            or 0
        )
        return total < float(min_total_trades) or is_trades < float(min_is_trades)
    except Exception:
        return False


def metrics_trade_count(section: object) -> float | None:
    """The trade count one metrics slice records, or None when it records none."""
    if not isinstance(section, dict):
        return None
    for key in ("total_trades", "trades", "num_trades"):
        if section.get(key) not in (None, ""):
            return _coerce_optional_float(section.get(key))
    return None


def resolve_profit_factor(section: object) -> float | None:
    """The profit factor one metrics slice measured, or None when it measured none.

    Reading ``profit_factor`` with a 0.0 default turns three stored shapes into a
    PF-0 loser (2026-09-29: 138 quick-screen archivals in a week cited
    "profit_factor 0.00 < 1.05"):

    * no trades: the engine writes a 0.0 placeholder, so PF is undefined -> None;
    * no losing trades: PF is infinite, but gauntlet step payloads sanitize inf to
      null next to ``profit_factor_is_infinite: true`` -> ``inf``;
    * no PF recorded, or every trade broke even: derived from gross profit/loss
      when both are recorded, else None.

    None means "not measured": a gate must never fail a PF floor on it.
    """
    if not isinstance(section, dict):
        return None
    trades = metrics_trade_count(section)
    if trades is not None and trades <= 0:
        return None
    if section.get("profit_factor_is_infinite") is True:
        return math.inf
    raw = section.get("profit_factor", section.get("pf"))
    try:
        value = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        value = None
    if value is not None and math.isnan(value):
        value = None
    if value is not None and math.isinf(value):
        return math.inf if value > 0 else None
    gross_profit = _coerce_optional_float(section.get("gross_profit"))
    gross_loss = _coerce_optional_float(section.get("gross_loss"))
    gross_known = gross_profit is not None and gross_loss is not None
    if value is not None:
        if value == 0.0 and gross_known and gross_profit == 0.0 and gross_loss == 0.0:
            return None  # 0/0: every trade broke even
        return value
    if not gross_known:
        return None
    if abs(gross_loss) > 0:
        return gross_profit / abs(gross_loss)
    return math.inf if gross_profit > 0 else None


def score_strategy(metrics: dict, *, pipeline: dict | None = None) -> float:
    """
    Compute fitness score (0-100) from backtest metrics.
    Consolidated from fitness.py. Scales dynamically based on user limits.
    
    Includes IS/OOS Sharpe gap guardrail to reject overfitted strategies.
    """
    if not metrics or metrics.get("total_trades", 0) < 1:
        return 0.0

    # Run validation guardrails (IS/OOS Sharpe gap check)
    is_valid, validation_penalty, rejection_reason = validate_backtest_metrics(metrics)
    if not is_valid:
        return validation_penalty
    # MATH-05: apply robustness penalty after computing the base fitness.
    # validate_backtest_metrics returns a non-negative penalty value when
    # the strategy is valid but has weak shape (gap, dd, low trade count).
    # Previously the value was discarded, so demoted strategies received
    # the same fitness as clean ones.

    if pipeline is None:
        pipeline = load_pipeline_config()
    quick_screen = pipeline.get("quick_screen", {})
    max_dd_limit = quick_screen.get("max_drawdown_pct", 0.25)
    # Launch hardening: these two were hardcoded (dead knobs) while max_dd and
    # sharpe limits were read from config. Now wired via quick_screen.fitness_*;
    # defaults preserve the historical 20 / 1.3 scaling exactly.
    min_trades_limit = int(quick_screen.get("fitness_min_trades", 20) or 20)
    min_pf_limit = float(quick_screen.get("fitness_min_profit_factor", 1.3) or 1.3)
    min_sharpe_limit = quick_screen.get("min_sharpe", 1.0)

    # Sharpe (30%) — scale: 0=0, maxes out at 2.5x the user's minimum
    sharpe = max(0, metrics.get("sharpe", 0))
    sharpe_cap = max(3.0, min_sharpe_limit * 2.5)
    sharpe_score = min(100, (sharpe / sharpe_cap) * 100) if sharpe_cap > 0 else 100

    # Win rate (20%) — direct percentage
    win_rate = metrics.get("win_rate", 0)
    win_score = win_rate * 100

    # Profit factor (20%) — scale: 1=0, maxes out at min_pf + 2.0
    pf = max(0, metrics.get("profit_factor", 0))
    if pf <= 1:
        pf_score = 0
    else:
        pf_cap_range = max(1.0, min_pf_limit + 2.0 - 1.0)
        pf_score = min(100, ((pf - 1) / pf_cap_range) * 100)

    # Max drawdown penalty (15%) — 100=no DD, 0=user's max DD limit
    max_dd = abs(metrics.get("max_drawdown_pct", 0))
    if max_dd_limit > 0:
        dd_score = max(0, min(100, (1 - max_dd / max_dd_limit) * 100))
    else:
        dd_score = 0 if max_dd > 0 else 100

    # Trade count bonus (15%) — min 1 trade, full score at user's min_trades
    total_trades = metrics.get("total_trades", 0)
    if min_trades_limit > 0:
        trade_score = max(0, min(100, (total_trades / min_trades_limit) * 100))
    else:
        trade_score = 100

    fitness = (
        sharpe_score * 0.30
        + win_score * 0.20
        + pf_score * 0.20
        + dd_score * 0.15
        + trade_score * 0.15
    )

    # MATH-05: subtract validation penalties (was previously discarded).
    if validation_penalty > 0:
        fitness = max(0.0, fitness - float(validation_penalty))

    return round(fitness, 1)


# ---------------------------------------------------------------------------
# Best symbol/timeframe selection from stored backtest results
# ---------------------------------------------------------------------------
# Lifted out of forven.db (2026-07-25 layering pass). This is a SELECTION
# POLICY, not storage: it ranks a strategy's stored backtest contexts by
# ``score_strategy`` and breaks ties on sharpe, then total return. Living in
# db.py forced the storage layer to reach UP into this module for the scorer —
# the exact inversion the layering ratchet in tests/test_finish_db_layering.py
# now guards. The SQL is a plain read through ``get_db``; policy reading
# storage is the correct direction.
#
# ``forven.db.resolve_best_symbol_timeframe`` / ``resolve_best_symbol`` remain
# as deprecated shims that forward here, so existing importers keep working.

def _result_metric_float(metrics: dict, key: str, default: float = 0.0) -> float:
    try:
        return float(metrics.get(key, default))
    except Exception:
        return float(default)


def _is_better_context_candidate(
    candidate_fitness: float,
    candidate_metrics: dict,
    best_fitness: float,
    best_metrics: dict,
) -> bool:
    if candidate_fitness > best_fitness:
        return True
    if candidate_fitness < best_fitness:
        return False
    candidate_sharpe = _result_metric_float(candidate_metrics, "sharpe", 0.0)
    best_sharpe = _result_metric_float(best_metrics, "sharpe", 0.0)
    if candidate_sharpe > best_sharpe:
        return True
    if candidate_sharpe < best_sharpe:
        return False
    candidate_return = _result_metric_float(candidate_metrics, "total_return_pct", 0.0)
    best_return = _result_metric_float(best_metrics, "total_return_pct", 0.0)
    return candidate_return > best_return


def resolve_best_symbol_timeframe(strategy_id: str) -> tuple[str | None, str | None, float, dict]:
    """Pick the best (symbol, timeframe) context for *strategy_id* from backtest results.

    What-if results (another params set, execution profile, trade mode or
    leverage — see api_core._is_what_if_backtest_submit) describe a variant, not
    the stored strategy, so they never compete.
    """
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT br.symbol, br.timeframe, br.metrics_json, br.config_json, br.created_at
            FROM backtest_results br
            WHERE br.strategy_id = ? AND {VISIBLE_BASELINE_SQL}
              AND TRIM(UPPER(br.symbol)) NOT IN ('', 'GENERIC')
              AND TRIM(COALESCE(br.timeframe, '')) <> ''
            ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC
            """,
            (strategy_id,),
        ).fetchall()

    if not rows:
        return None, None, 0.0, {}

    # Keep the newest result for each symbol/timeframe context.
    latest_by_context: dict[str, tuple[str, str, dict]] = {}
    for r in rows:
        symbol = str(r["symbol"] or "").strip().upper()
        timeframe = str(r["timeframe"] or "").strip().lower()
        if not symbol or symbol == "GENERIC" or not timeframe:
            continue
        key = f"{symbol}:{timeframe}"
        if key in latest_by_context:
            continue
        metrics = result_object(r["metrics_json"])
        config = result_object(r["config_json"])
        if not metrics or config is None or is_nonresult_validation_row(metrics, config):
            continue
        latest_by_context[key] = (symbol, timeframe, metrics)

    best_symbol: str | None = None
    best_timeframe: str | None = None
    best_fitness = 0.0
    best_metrics: dict = {}
    for symbol, timeframe, metrics in latest_by_context.values():
        fitness = float(score_strategy(metrics))
        if best_symbol is None or _is_better_context_candidate(fitness, metrics, best_fitness, best_metrics):
            best_symbol = symbol
            best_timeframe = timeframe
            best_fitness = fitness
            best_metrics = metrics

    if best_symbol is None or best_timeframe is None:
        return None, None, 0.0, {}
    return best_symbol, best_timeframe, best_fitness, best_metrics


def resolve_best_symbol(strategy_id: str) -> tuple[str | None, float, dict]:
    """Compatibility wrapper returning only symbol selection information."""
    symbol, _timeframe, fitness, metrics = resolve_best_symbol_timeframe(strategy_id)
    return symbol, fitness, metrics


def _normalize_pipeline_stage(value: str | None) -> str:
    return normalize_stage(value)


def _to_percent_points(value: object, default: float = 0.0, *, always_scale: bool = False) -> float:
    try:
        parsed = float(value)
    except Exception:
        parsed = float(default)
    if always_scale:
        # The input is a known RATIO (e.g. total_return_pct = equity-1.0), which can
        # exceed 1.0 for a >100% return; the |x|<=1 heuristic would under-scale it
        # (a 1.5 ratio = +150% would be read as 1.5%). Scale unconditionally.
        return parsed * 100.0
    if abs(parsed) <= 1.0:
        return parsed * 100.0
    return parsed


def _to_ratio(value: object, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except Exception:
        parsed = float(default)
    if parsed > 1.0:
        return parsed / 100.0
    return parsed


def _coerce_optional_float(value: object) -> float | None:
    try:
        parsed = float(value)
    except Exception:
        return None
    if not math.isfinite(parsed):
        return None
    return float(parsed)


def _coerce_float(value: object, default: float = 0.0) -> float:
    parsed = _coerce_optional_float(value)
    if parsed is None:
        return float(default)
    return float(parsed)


def measured_robustness_points(metrics: dict) -> float | None:
    """Only the legacy ratio keys need scaling. Composite scores are points, even 0 or 1."""
    for key in ("composite_robustness_score", "robustness_score", "robustness", "gauntlet_score"):
        value = metrics.get(key)
        if value is None:
            continue
        points = _first_observation(value)
        if key == "robustness" and points is not None and points < 0:
            # A negative OOS Sharpe divided by a positive IS Sharpe is a
            # measured loss. It earns zero retention points on the 0-100 scale.
            return 0.0
        if points is None or not 0 <= points <= 100:
            return None
        return points * 100 if key in {"robustness", "gauntlet_score"} and points <= 1.0 else points
    return None


def _resolve_robustness_points(metrics: dict) -> float:
    return measured_robustness_points(metrics) or 0.0


def quick_screen_robustness(metrics: dict, gate: dict) -> tuple[GateRejection | None, str]:
    """Check known scores immediately. Require a new candidate's first score before paper."""
    floor = float(gate.get("min_robustness_score", 0) or 0)
    if floor <= 0:
        return None, ""
    observed = measured_robustness_points(metrics)
    if observed is None:
        if any(metrics.get(key) is not None for key in (
            "composite_robustness_score", "robustness_score", "robustness", "gauntlet_score",
        )):
            return GateRejection(
                "Invalid robustness score. Re-run validation before promotion.", reason_code="no_metrics_error",
            ), ""
        return None, f" — robustness ≥ {floor:g}/100 required before paper"
    record_comparison("robustness", "Robustness", observed, "gte", floor)
    if observed < floor:
        return GateRejection(
            f"Robustness {observed:g}/100 below {floor:g} minimum before Gauntlet",
            reason_code="robustness_reject",
        ), ""
    return None, ""


def _parse_json_blob(value: object, default: object):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return default
    text = value.strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _load_pipeline_settings() -> dict:
    """Load pipeline settings from KV store for readiness gate checks."""
    raw = kv_get("forven:pipeline:settings")
    if not isinstance(raw, dict):
        raw = {}
    # Merge with defaults so new keys are always present
    from forven.api_core import _DEFAULT_PIPELINE_SETTINGS
    merged = dict(_DEFAULT_PIPELINE_SETTINGS)
    merged.update(raw)
    return merged


# ---------------------------------------------------------------------------
# Promotion Readiness Gate Checks
# ---------------------------------------------------------------------------

def timeframe_evidence(
    strategy_id: str, *, include_pending: bool = False,
) -> tuple[dict, list[str], set[str]]:
    """Read measured and in-flight intervals separately for one strategy snapshot."""
    from forven.backtest_publication import strategy_snapshot
    from forven.data_provenance import is_stale_data_artifact
    from forven.engine_provenance import is_stale_engine_artifact
    from forven.market_data import INTERVAL_TO_MS
    from forven.strategies.execution_contract import _asset
    from forven.strategies.identity import stale_source_identity

    with kv_read_scope() as conn:
        strategy = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        rows = conn.execute(
            f"""SELECT br.symbol, br.timeframe, br.result_type, br.metrics_json, br.config_json, br.created_at
                FROM backtest_results br WHERE br.strategy_id=?
                  AND LOWER(TRIM(br.result_type)) IN ('backtest','timeframe_coverage')
                  AND {VISIBLE_EVIDENCE_SQL}
                ORDER BY br.created_at DESC, br.rowid DESC""",
            (strategy_id,),
        ).fetchall()
    current = dict(strategy) if strategy else {}
    snapshot = strategy_snapshot(current)
    params = _parse_json_blob(current.get("params"), {})
    verified: set[str] = set()
    pending: set[str] = set()
    pipeline = None
    for row in rows:
        tf = str(row["timeframe"] or "").strip().lower()
        if tf not in INTERVAL_TO_MS or tf in verified or _asset(row["symbol"]) != _asset(current.get("symbol")):
            continue
        config = _parse_json_blob(row["config_json"], None)
        metrics = _parse_json_blob(row["metrics_json"], None)
        if not isinstance(config, dict) or not isinstance(metrics, dict):
            continue
        stamp = config.get("coverage_snapshot") or config.get("strategy_snapshot")
        if stamp:
            if stamp != snapshot:
                continue
        elif row["result_type"] != "backtest" or config.get("params") != params:
            continue
        if is_nonresult_validation_row(metrics, config):
            if include_pending and validation_job_status(metrics, config) in VALIDATION_PENDING_STATUSES:
                if pipeline is None:
                    pipeline = load_pipeline_config()
                if validation_placeholder_current(row["created_at"], pipeline):
                    pending.add(tf)
            continue
        if not (_resolve_full_sample_trade_count(metrics) or 0) or _first_observation(
            metrics.get("total_return_pct"), metrics.get("total_return")
        ) is None:
            continue
        if (is_stale_engine_artifact(config) or stale_source_identity(config)
                or is_stale_data_artifact(config, row["symbol"], tf)):
            continue
        verified.add(tf)

    return current, sorted(verified, key=INTERVAL_TO_MS.__getitem__), pending.difference(verified)


def _check_multi_tf_backtests(strategy_id: str, min_tfs: int = 3) -> tuple[bool, str, list[str]]:
    """Count distinct measured intervals for this market and strategy, never placeholders."""
    _, timeframes, _ = timeframe_evidence(strategy_id)
    record_comparison("timeframe_count", "Measured timeframes", len(timeframes), "gte", min_tfs,
                      criterion="multi_tf_sweep")
    if len(timeframes) < min_tfs:
        return False, GateRejection(
            f"Multi-TF sweep incomplete: {len(timeframes)}/{min_tfs} timeframes tested "
            f"({', '.join(timeframes) or 'none'}). Check candle coverage and retry the timeframe sweep.",
            reason_code="missing_evidence", validation_steps=("timeframe_sweep",),
        ), timeframes
    return True, f"Multi-TF sweep passed: {len(timeframes)} timeframes tested", timeframes


def _latest_completed_run(
    conn: sqlite3.Connection, strategy_id: str, kind: str, *, after: str | None = None, summary_only: bool = False,
) -> sqlite3.Row | None:
    """Find a visible, completed optimization or confirmation, including legacy runs."""
    metrics_sql = JOB_SUMMARY_SQL if summary_only and kind == "optimization" else "br.metrics_json"
    since = evidence_timestamp(after) if after is not None else None
    if after is not None and since is None:
        return None
    rows = conn.execute(
        f"""SELECT result_id, {metrics_sql} AS metrics_json, config_json, created_at FROM backtest_results br
            WHERE br.strategy_id=? AND LOWER(TRIM(br.result_type))=? AND {VISIBLE_EVIDENCE_SQL}
              AND (? IS NULL OR julianday(br.created_at) >= julianday(?))
            ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC""",
        (strategy_id, kind, after, after),
    )
    for row in rows:
        if since is not None:
            created = evidence_timestamp(row["created_at"])
            if created is None or created <= since:
                continue
        metrics = result_object(row["metrics_json"])
        config = result_object(row["config_json"])
        if metrics is None or config is None or is_nonresult_validation_row(metrics, config):
            continue
        if kind == "backtest" and (_resolve_full_sample_trade_count(metrics) or 0) < 1:
            continue
        return row
    return None


def _check_optimization_exists(strategy_id: str) -> tuple[bool, str]:
    """Verify a completed optimization is available."""
    with get_db() as conn:
        row = _latest_completed_run(conn, strategy_id, "optimization")
    if row is None:
        return False, GateRejection(
            "No completed optimization found. Run parameter optimization first.", reason_code="missing_evidence",
        )
    return True, f"Optimization evidence found ({row['result_id']})"


def _check_params_applied(strategy_id: str) -> tuple[bool, str]:
    """Compare defaults to the latest completed optimization, never a pending retry."""
    with get_db() as conn:
        strat_row = conn.execute("SELECT params FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        opt_row = _latest_completed_run(conn, strategy_id, "optimization")

    if not opt_row:
        return False, GateRejection(
            "No optimization result to compare params against. Run parameter optimization first.",
            reason_code="missing_evidence",
        )

    # Parse strategy params
    raw_params = strat_row["params"] if strat_row else "{}"
    try:
        current_params = json.loads(raw_params) if isinstance(raw_params, str) else (raw_params or {})
    except Exception:
        current_params = {}

    # Parse optimization best_params — the optimized params can be stored as:
    #   config_json.best_params  (gauntlet pipeline path)
    #   config_json.params       (post_optimization_submit path)
    #   metrics_json.best_params (legacy)
    best_params = {}
    for col in ("config_json", "metrics_json"):
        raw_opt = opt_row[col] if opt_row else "{}"
        try:
            parsed = json.loads(raw_opt) if isinstance(raw_opt, str) else (raw_opt or {})
        except Exception:
            parsed = {}
        for key in ("best_params", "params"):
            candidate = parsed.get(key, {})
            if isinstance(candidate, dict) and candidate:
                best_params = candidate
                break
        if best_params:
            break
    if not best_params:
        return False, "Optimization result has no best_params — re-run optimization"

    if not isinstance(current_params, dict) or not isinstance(best_params, dict):
        return False, "Cannot compare params — unexpected format"

    # Check that all best_params keys are present and match in strategy params
    mismatched = []
    for key, expected_val in best_params.items():
        actual_val = current_params.get(key)
        if actual_val != expected_val:
            try:
                if abs(float(actual_val) - float(expected_val)) < 1e-9:
                    continue
            except (TypeError, ValueError):
                pass
            mismatched.append(key)

    if mismatched:
        return (
            False,
            f"Optimized params not applied — mismatched keys: {', '.join(mismatched[:5])}. "
            f"Apply best params from optimization before promotion.",
        )
    return True, "Strategy params match optimization best params"


def _latest_genuine_optimization_time(conn: sqlite3.Connection, strategy_id: str) -> str:
    """A failed or pending optimization cannot invalidate earlier measurements."""
    row = _latest_completed_run(conn, strategy_id, "optimization", summary_only=True)
    return str(row["created_at"] or "") if row else ""


def _current_params_hash_for_ordering(conn, strategy_id: str) -> str | None:
    """Fingerprint of the strategy's CURRENT params (None when unknown)."""
    try:
        from forven.util import params_fingerprint

        row = conn.execute("SELECT params FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        return params_fingerprint(row["params"] if row else None)
    except Exception:
        return None


def _check_confirmation_backtest(strategy_id: str) -> tuple[bool, str]:
    """Require a completed, visible baseline after the latest completed optimization."""
    with get_db() as conn:
        opt_time = _latest_genuine_optimization_time(conn, strategy_id)
        if not opt_time:
            return False, GateRejection(
                "No optimization found. Run optimization before verifying the confirmation backtest.",
                reason_code="missing_evidence",
            )
        bt_row = _latest_completed_run(conn, strategy_id, "backtest", after=opt_time)
    if not bt_row:
        return False, GateRejection(
            "No confirmation backtest after optimization. Run a full backtest with the optimized parameters.",
            reason_code="missing_evidence",
        )
    return True, f"Confirmation backtest found ({bt_row['result_id']})"


def _selected_validation_jobs(
    conn: sqlite3.Connection, strategy_id: str, required: set[str], *, show_stale: bool = False,
) -> tuple[str | None, dict[str, tuple[sqlite3.Row, dict]]]:
    """The same latest genuine result per test as the verdict reader."""
    current_hash = _current_params_hash_for_ordering(conn, strategy_id)
    selected: dict[str, tuple[sqlite3.Row, dict]] = {}
    for row, config in validation_artifacts(conn, strategy_id, current_hash, show_stale=show_stale, summary_only=True):
        kind = _canonicalize_gauntlet_verdict_test(row["result_type"])
        if kind in selected or (required and kind not in required):
            continue
        metrics = result_object(row["metrics_json"])
        if metrics is None or is_nonresult_validation_row(metrics, config):
            continue
        if kind == "walk_forward" and is_nonresult_wfa_row(metrics):
            continue
        selected[kind] = row, config
    return current_hash, selected


def _stale_validation_steps(strategy_id: str, required_types: list[str] | None) -> list[str]:
    """Check the selected evidence against the actual optimization, never updated_at."""
    required = {_canonicalize_gauntlet_verdict_test(rt) for rt in (required_types or []) if str(rt or "").strip()}
    with kv_read_scope() as conn:
        baseline = _latest_genuine_optimization_time(conn, strategy_id)
        if not baseline:
            return []
        optimized = evidence_timestamp(baseline)
        current_hash, jobs = _selected_validation_jobs(conn, strategy_id, required, show_stale=True)
        stale = []
        for kind, (row, config) in jobs.items():
            # A no-change re-optimization cannot invalidate a decision made on
            # exactly the current parameters. A different stamp cannot exempt it.
            stamp = str(config.get("params_hash") or "").strip()
            if current_hash and stamp == current_hash:
                continue
            measured = evidence_timestamp(row["created_at"])
            if optimized is None or measured is None or measured < optimized or (stamp and current_hash):
                stale.append(kind)
    return sorted(stale)


def _check_artifact_ordering(strategy_id: str, required_types: list[str] | None = None) -> tuple[bool, str]:
    """Validate all requested tests in one pass, reporting every stale step for repair."""
    stale = _stale_validation_steps(strategy_id, required_types)
    if stale:
        return False, GateRejection(
            f"Ordering violation: {', '.join(stale)} predate optimization or use different parameters. "
            "Re-run those validations after applying the current parameters.",
            reason_code="stale_validation", validation_steps=tuple(stale),
        )
    return True, "Artifact ordering is correct"


def _check_validation_freshness(strategy_id: str, required_types: list[str] | None = None) -> tuple[bool, str]:
    """Compatibility reader for callers asking only for freshness."""
    stale = _stale_validation_steps(strategy_id, required_types)
    if stale:
        return False, GateRejection(
            f"Stale validation tests for the current optimization: {', '.join(stale)}. Re-run those tests.",
            reason_code="stale_validation", validation_steps=tuple(stale),
        )
    return True, "All validation tests are fresh"


def _stale_validation_versions(
    conn: sqlite3.Connection, strategy_id: str, required: set[str] | None = None,
) -> dict[str, int]:
    """Share one evidence selection rule between the gate and engine upgrade sweep."""
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION, artifact_engine_version

    _, jobs = _selected_validation_jobs(conn, strategy_id, required or set(_GAUNTLET_VALIDATION_TYPES))
    versions = {kind: artifact_engine_version(config) for kind, (_, config) in jobs.items()}
    return {kind: version for kind, version in versions.items() if version is not None and version != BACKTEST_ENGINE_VERSION}


def _check_engine_artifact_freshness(strategy_id: str, required_types: list[str] | None = None) -> tuple[bool, str]:
    """Verify the latest validation artifacts were produced by the CURRENT engine.

    A stats-affecting engine change bumps BACKTEST_ENGINE_VERSION; artifacts
    stamped with an older version describe an engine that no longer exists and
    must never be compared against fresh numbers. The gauntlet sweep
    (engine.requeue_stale_engine_artifacts) re-queues the validation suite, so
    this check self-resolves — its reason code (stale_engine_artifacts) is
    counter-exempt and never drains to failed_gate. Unstamped (pre-provenance)
    artifacts are grandfathered as current (see forven/engine_provenance.py).
    """
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION

    required = {
        _canonicalize_gauntlet_verdict_test(rt) for rt in (required_types or []) if str(rt or "").strip()
    }
    with kv_read_scope() as conn:
        versions = _stale_validation_versions(conn, strategy_id, required)
    stale = [f"{kind} (engine v{version})" for kind, version in sorted(versions.items())]

    if stale:
        return (
            False,
            GateRejection(
                f"Validation artifacts predate the current engine version "
                f"(v{BACKTEST_ENGINE_VERSION}) and are queued for re-validation: {', '.join(stale)}",
                reason_code="stale_engine_artifacts", validation_steps=tuple(sorted(versions)),
            ),
        )
    return True, "All validation artifacts match the current engine version"


def _check_validation_in_flight(strategy_id: str, config: dict | None = None) -> tuple[bool, str]:
    """Block while a real validation remains active, even after a second submission.

    The verdict extractor rightly skips pending/running rows (they carry no
    verdict), but that made an in-flight test indistinguishable from a test
    that never ran — and absent tests are not enforced. S05427 passed the
    ->paper gate at 21:19:04 while its param_jitter was mid-run; the FAIL
    (pass_rate 0.0) landed at 21:19:24 and nothing re-checks after promotion.
    A verdict that is seconds away is pending evidence, not absence — wait
    for it. Checks ALL validation types (not just required_tests) because
    ran-but-failed safety checks fire regardless of required membership.

    Age-capped so an orphaned 'running' row (worker crash between the startup
    cleanups in routers.robustness) cannot deadlock the gate forever.
    """
    active: set[str] = set()
    now = datetime.now(timezone.utc)
    with kv_read_scope() as conn:
        rows = validation_artifacts(conn, strategy_id, None, summary_only=True)
    for row, job in rows:
        kind = _canonicalize_gauntlet_verdict_test(row["result_type"])
        if kind in active:
            continue
        metrics = result_object(row["metrics_json"])
        if validation_job_status(metrics, job) not in VALIDATION_PENDING_STATUSES:
            continue
        if validation_placeholder_current(row["created_at"], config, now=now):
            active.add(kind)
    in_flight = sorted(active)

    if in_flight:
        return (
            False,
            GateRejection(
                f"Validation in flight: {', '.join(in_flight)} still running — "
                f"promotion deferred until the verdict lands",
                reason_code="validation_in_flight", validation_steps=tuple(in_flight),
            ),
        )
    return True, "No validation tests in flight"


def _check_artifact_rows_exist(
    strategy_id: str, required_types: list[str], recorded: set[str] | frozenset[str] = frozenset(),
    payloads: dict[str, object] | None = None,
) -> tuple[bool, str]:
    """Verify each required validation has a persisted, passing verdict payload.

    ``recorded`` names tests the paper door records rather than enforces (2026-10
    gate plan): for those a persisted verdict of either kind is enough here, since
    the paper->live gate is where their FAIL counts.
    """
    required = {_canonicalize_gauntlet_verdict_test(rt) for rt in required_types if str(rt or "").strip()}
    recorded = {_canonicalize_gauntlet_verdict_test(rt) for rt in recorded}
    if payloads is None:
        payloads, _overall = _extract_gauntlet_verdict_payloads(strategy_id, None, {})
    if required and (missing := _battery_evidence_reason(payloads, required)):
        return False, missing
    passing = {name for name in required if not _verdict_payload_failed(payloads[name])}
    failures = required - passing
    if failures - recorded:
        return False, _failed_grades_reason(failures - recorded)
    recorded_failing = failures & recorded
    # Two-tier transparency: a walk_forward row can pass the PAPER tier (fold
    # pass-rate over judgeable folds) while its strict artifact verdict is FAIL
    # (avg IS/OOS Sharpe, degradation — the paper->live bar). Without saying so,
    # the report reads as a false green next to the artifact's FAIL verdict and
    # operators either mistrust the gate or promote past evidence they meant to
    # check (2026-07-06 session: an S06126 lean-pass was misread as the
    # 2026-07-03 false-green bug).
    notes: list[str] = []
    for test_name in sorted(passing):
        payload = payloads.get(test_name)
        raw = (
            str(payload.get("raw_verdict") or "").strip().upper()
            if isinstance(payload, dict)
            else ""
        )
        if raw == "FAIL":
            notes.append(
                f"{test_name} passed paper-tier criteria; its strict artifact verdict is "
                "FAIL (enforced at the paper->live gate)"
            )
    for test_name in sorted(recorded_failing):
        notes.append(f"{test_name} verdict FAIL recorded (enforced at the paper->live gate)")
    detail = f"All required artifact rows passed: {', '.join(sorted(passing))}"
    if recorded_failing:
        detail = f"All required artifact rows present: {', '.join(sorted(passing | recorded_failing))}"
    if notes:
        detail += ". " + "; ".join(notes)
    return True, detail


_OUT_OF_PIPELINE_STAGES = {"archived", "rejected", "backtest_failed"}


def check_promotion_readiness(strategy_id: str, *, include_gate: bool = True) -> dict:
    """Build a full readiness checklist for promoting a strategy to paper trading.

    Returns a dict with ``ready`` (bool) and ``steps`` (list of check results).
    Each step has: name, status ('passed'|'failed'|'skipped'|'warning'), detail, actionable.
    A failing ``stage`` or ``promotion_gate`` step also carries ``reason_code``.

    The multi-TF and artifact-row steps are only an evidence checklist. With
    ``include_gate`` (the default) the report also checks the lifecycle stage
    and runs the real gauntlet->paper gate as a dry run, so ``ready`` means a
    promotion would pass. Without them, S10860 (archived after its held-back
    test FAILED, 2026-09-27) read as ready with no failed step, and the MCP gate
    report told agents every gate was green. Read surfaces must keep the
    default. Only callers that run or already ran the real gate opt out.
    """
    ps = _load_pipeline_settings()
    steps: list[dict] = []

    stage: str | None = None
    if include_gate:
        with get_db() as conn:
            row = conn.execute(
                "SELECT stage, status, status_reason FROM strategies WHERE id = ?",
                (strategy_id,),
            ).fetchone()
        if row is None:
            steps.append({"name": "stage", "status": "failed", "detail": "Strategy not found",
                          "actionable": None, "reason_code": "not_found"})
        else:
            stage = normalize_stage(row["stage"] or row["status"])
            if stage in _OUT_OF_PIPELINE_STAGES:
                why = str(row["status_reason"] or "").strip()
                steps.append({
                    "name": "stage",
                    "status": "failed",
                    "detail": (
                        f"Strategy is {stage}{f' ({why})' if why else ''} — out of the "
                        "pipeline, so it is not a paper candidate; recover it to "
                        "quick_screen to re-enter"
                    ),
                    "actionable": None,
                    "reason_code": stage,
                })

    def _run_check(name: str, enabled_key: str, required_key: str, check_fn, *args):
        enabled = ps.get(enabled_key, True)
        required = ps.get(required_key, True)
        if not enabled:
            steps.append({"name": name, "status": "skipped", "detail": "Disabled in settings",
                          "actionable": None})
            return
        ok, detail, *extra = check_fn(*args)
        if ok:
            steps.append({"name": name, "status": "passed", "detail": detail,
                          "actionable": None, "extra": extra[0] if extra else None})
        elif required:
            steps.append({"name": name, "status": "failed", "detail": detail,
                          "actionable": (None if getattr(detail, "reason_code", None) == "robustness_reject"
                                         else _action_for_check(name)), "extra": extra[0] if extra else None,
                          **({"reason_code": detail.reason_code, "validation_steps": list(detail.validation_steps)}
                             if isinstance(detail, GateRejection) else {})})
        else:
            steps.append({"name": name, "status": "warning", "detail": detail,
                          "actionable": _action_for_check(name), "extra": extra[0] if extra else None})

    # 1. Multi-TF backtest sweep
    min_tfs = positive_int(ps.get("gate_multi_tf_min_timeframes"), 3)
    _run_check("multi_tf_sweep", "gate_multi_tf_sweep_enabled", "gate_multi_tf_sweep_required",
               _check_multi_tf_backtests, strategy_id, min_tfs)

    # 2. Validation tests (WFA, MC, jitter, cost, regime)
    config = load_pipeline_config()
    gauntlet_cfg = config.get("gauntlet", {})
    # The GATE treats an empty required_tests as "enforce ALL" (strictest);
    # the readiness report must mirror that, not skip validation entirely —
    # otherwise an explicit [] shows ready:true over a persisted WFA FAIL
    # (the 2026-07-03 false-green shape) while the real gate gets STRICTER.
    _run_check("validation_artifacts", "gate_require_artifact_rows_enabled",
               "gate_require_artifact_rows_required",
               _check_artifact_rows_exist, strategy_id,
               sorted(_required_battery(gauntlet_cfg)),
               paper_door.recorded_tests(config))

    # 3. The real gate as a dry run: every check a promotion runs, the held-back
    # test last. Unlike the two steps above, no settings toggle skips it.
    if stage is not None:
        steps.append(_promotion_gate_step(strategy_id, stage))

    ready = all(s["status"] in ("passed", "skipped", "warning") for s in steps)
    report = {"ready": ready, "steps": steps, "strategy_id": strategy_id}
    if include_gate:
        # 2026-10 gate plan: which door into paper is in force (research or
        # Strict paper), and the paper pool's occupancy and queue.
        config = load_pipeline_config()
        report["paper_door"] = paper_door.describe(config)
        try:
            report["paper_pool"] = paper_pool_status(config)
        except Exception as exc:  # noqa: BLE001 — a report, never a blocker
            report["paper_pool"] = {"error": str(exc)}
    return report


def _promotion_gate_step(strategy_id: str, stage: str) -> dict:
    """The gauntlet->paper gate as a readiness step (a dry run: no writes, no submits)."""
    try:
        passed, reason = evaluate_promotion(
            strategy_id, stage, "paper", record_rejection=False, dry_run=True
        )
        if passed and stage == "gauntlet":
            from forven.gauntlet.store import latest_workflow_status
            from forven.pipeline_activity import pending_strategy_approval

            with kv_read_scope() as conn:
                approval = pending_strategy_approval(conn, strategy_id)
                if approval:
                    passed, reason = False, GateRejection(
                        f"Review pending approval #{approval['id']}.", reason_code="operator_promotion_approval_required",
                    )
                elif latest_workflow_status(strategy_id, conn=conn) == "blocked_operator":
                    passed, reason = False, GateRejection(
                        "Review the operator hold on the current Gauntlet workflow.",
                        reason_code="workflow_owns_transition",
                    )
    except Exception as exc:
        passed, reason = False, f"Promotion gate unavailable: {exc}"
    step = {"name": "promotion_gate", "status": "passed" if passed else "failed",
            "detail": str(reason), "actionable": None}
    if not passed:
        step["reason_code"], step["kind"] = classify_rejection_reason(reason)
    return step


def _action_for_check(name: str) -> str | None:
    """Return an actionable hint for each check so the frontend can offer a button."""
    actions = {
        "multi_tf_sweep": "run_timeframe_sweep",
        "validation_artifacts": "run_validation_suite",
        # Paper-live optimization steps
        "optimization": "run_optimization",
        "params_applied": "apply_best_params",
        "confirmation_backtest": "run_confirmation_backtest",
    }
    return actions.get(name)


def check_paper_live_readiness(strategy_id: str, *, include_gate: bool = False) -> dict:
    """Preview reduced-size probation or return the optimizer's research checklist.

    Only the read surfaces request the gate. Keep the old ``live_gate`` key
    for existing clients. The sequential live statistics are diagnostic and
    do not decide whether a paper strategy can start probation.
    """
    if include_gate:
        step = _live_gate_step(strategy_id)
        config = load_pipeline_config()
        try:
            diagnostic = evaluate_live_evidence(strategy_id, config)
        except Exception as exc:  # noqa: BLE001 — the preview decision stands
            diagnostic = {"error": str(exc)}
        return {
            "strategy_id": strategy_id, "target_stage": "probation",
            "ready": step["status"] == "passed", "steps": [step],
            "live_gate": live_evidence.settings(config), "live_evidence": diagnostic,
            "live_evidence_role": "diagnostic",
        }

    ps = _load_pipeline_settings()
    steps: list[dict] = []

    def _run_check(name: str, enabled_key: str, required_key: str, check_fn, *args):
        enabled = ps.get(enabled_key, True)
        required = ps.get(required_key, True)
        if not enabled:
            steps.append({"name": name, "status": "skipped", "detail": "Disabled in settings",
                          "actionable": None})
            return
        ok, detail, *extra = check_fn(*args)
        if ok:
            steps.append({"name": name, "status": "passed", "detail": detail,
                          "actionable": None, "extra": extra[0] if extra else None})
        elif required:
            steps.append({"name": name, "status": "failed", "detail": detail,
                          "actionable": _action_for_check(name), "extra": extra[0] if extra else None,
                          **({"reason_code": detail.reason_code, "validation_steps": list(detail.validation_steps)}
                             if isinstance(detail, GateRejection) else {})})
        else:
            steps.append({"name": name, "status": "warning", "detail": detail,
                          "actionable": _action_for_check(name), "extra": extra[0] if extra else None})

    # --- Paper trading metric checks (informational, not actionable) ---
    _run_check("paper_duration", "paper_live_gate_paper_duration_enabled",
               "paper_live_gate_paper_duration_required",
               _check_paper_duration, strategy_id)
    _run_check("paper_trades", "paper_live_gate_paper_trades_enabled",
               "paper_live_gate_paper_trades_required",
               _check_paper_trades, strategy_id)
    _run_check("paper_return", "paper_live_gate_paper_return_enabled",
               "paper_live_gate_paper_return_required",
               _check_paper_return, strategy_id)
    _run_check("paper_drawdown", "paper_live_gate_paper_drawdown_enabled",
               "paper_live_gate_paper_drawdown_required",
               _check_paper_drawdown, strategy_id)

    # --- Optimization gates (actionable) ---
    _run_check("optimization", "paper_live_gate_optimization_enabled",
               "paper_live_gate_optimization_required",
               _check_optimization_exists, strategy_id)
    _run_check("params_applied", "paper_live_gate_params_applied_enabled",
               "paper_live_gate_params_applied_required",
               _check_params_applied, strategy_id)
    _run_check("confirmation_backtest", "paper_live_gate_confirmation_backtest_enabled",
               "paper_live_gate_confirmation_backtest_required",
               _check_confirmation_backtest, strategy_id)

    ready = all(s["status"] in ("passed", "skipped", "warning") for s in steps)
    return {"ready": ready, "steps": steps, "strategy_id": strategy_id}


def _live_gate_step(strategy_id: str) -> dict:
    """Read the same probation preflight as a start without requesting a held-back test."""
    from forven import probation
    from forven.probation_feedback import classify_probation_check

    with get_db() as conn:
        row = conn.execute(
            "SELECT stage, status FROM strategies WHERE id = ?", (strategy_id,)
        ).fetchone()
    if row is None:
        return {"name": "live_gate", "status": "failed", "detail": "Strategy not found",
                "actionable": None, "reason_code": "not_found"}
    stage = normalize_stage(row["stage"] or row["status"])
    if stage != "paper":
        return {"name": "live_gate", "status": "failed",
                "detail": f"Strategy is in {stage}. Probation starts from paper.",
                "actionable": None, "reason_code": "wrong_stage"}
    try:
        report = probation.entry_check(strategy_id, submit_holdout=False)
        checks = report["checks"]
        failing = [check for check in checks if check["ok"] is not True]
        verified = any(
            item.get("key") == "robustness" and "walk_forward" in (item.get("passed_tests") or [])
            for item in checks
        )
        if (failing and report.get("eligible") is not False) or (
            not failing and (report.get("eligible") is not True or not verified)
        ):
            raise ValueError("inconsistent probation checks")
        step = {"name": "live_gate", "actionable": None, "extra": {"checks": checks}}
        if failing:
            kind, code, _ = classify_probation_check(failing[0])
            return {
                **step, "status": "failed", "kind": kind, "reason_code": code,
                "detail": " · ".join(f"{c['label']} — {c['detail']}" for c in failing),
            }
        return {**step, "status": "passed", "detail": "All checks pass for reduced-size probation."}
    except Exception as exc:
        log.warning("Probation preview unavailable for %s: %s", strategy_id, exc)
        return {"name": "live_gate", "status": "failed", "actionable": None,
                "reason_code": "probation_unavailable", "kind": "evidence",
                "detail": "Refresh the probation checks before considering live trading."}


def _check_paper_duration(strategy_id: str) -> tuple:
    """Check if strategy has been in paper stage long enough."""
    config = load_pipeline_config()
    min_days, _ = _live_forward_minimums(config)
    row = _load_strategy_row_for_gate(strategy_id)
    if not row:
        return False, "Strategy not found"
    stage_since = str(row["stage_changed_at"] or "").strip()
    if not stage_since:
        return False, "No stage timestamp found"
    try:
        started = datetime.fromisoformat(stage_since)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - started).days
        # `extra` carries the raw numbers so the UI can render a progress bar
        # instead of re-parsing the detail string.
        extra = {"current": days, "threshold": min_days, "direction": "gte", "unit": "days"}
        if days >= min_days:
            return True, f"Paper duration: {days}/{min_days} days", extra
        return False, GateRejection(
            f"Insufficient paper duration: {days}/{min_days} days",
            reason_code="insufficient_paper_evidence",
        ), extra
    except Exception:
        return False, "Could not parse stage timestamp"


# PROMOTION-GATE-PARITY-2/3: the paper→live gate compounds per-trade pnl as an
# equity-fraction (compute_live_metrics: equity *= 1+pnl). Only KERNEL-managed
# faithful closes write pnl_pct as a net equity-fraction (flagged
# pnl_is_equity_fraction); legacy/manual/converge closes write a leverage-MARGIN
# return (~1/size_fraction larger) and are explicitly flagged non-parity ("must not
# be promoted on these numbers"). Counting ONLY equity-fraction parity rows stops the
# gate from compounding mixed units or promoting on non-parity legacy fills. Requires
# a paper re-baseline (reset + re-open) so books are kernel-managed; on a non-rebased
# book this fails CLOSED (too few parity rows -> no promotion), the safe direction.
_OBSERVED_PNL_FILTER = f"""
    AND {PAPER_FORWARD_SQL}
    AND CASE WHEN json_valid(signal_data) THEN json_extract(signal_data, '$.pnl_is_equity_fraction') = 1 ELSE 0 END
"""

# Recency and count projections should skip disputed prices. The risk reader
# needs to see them so it can distinguish an incomplete stay from a clean one.
_PARITY_PNL_FILTER = _OBSERVED_PNL_FILTER + f" AND ({PAPER_EXIT_OK_SQL})"


def _check_paper_trades(strategy_id: str) -> tuple:
    """Check if strategy has enough closed paper trades."""
    config = load_pipeline_config()
    _, min_trades = _live_forward_minimums(config)
    row = _load_strategy_row_for_gate(strategy_id)
    if not row:
        return False, "Strategy not found"
    stage_since = _paper_trade_window_since(row)
    total = len(live_forward_pnls(strategy_id, stage_since))
    extra = {"current": total, "threshold": min_trades, "direction": "gte", "unit": "trades"}
    if total >= min_trades:
        return True, f"Paper trades: {total}/{min_trades}", extra
    return False, GateRejection(
        f"Insufficient paper trades: {total}/{min_trades}",
        reason_code="insufficient_paper_evidence",
    ), extra


def _check_paper_return(strategy_id: str) -> tuple:
    """Check if strategy has positive paper return."""
    row = _load_strategy_row_for_gate(strategy_id)
    if not row:
        return False, "Strategy not found"
    stage_since = _paper_trade_window_since(row)
    live = paper_forward_record(strategy_id, stage_since).gate_metrics()
    total_return = float(live.get("total_return_pct", 0.0))
    extra = {"current": round(total_return, 4), "threshold": 0.0, "direction": "gt", "unit": "%"}
    if total_return > 0:
        return True, f"Paper return: {total_return:.2f}%", extra
    return False, f"Paper return not positive: {total_return:.2f}%", extra


def _check_paper_drawdown(strategy_id: str) -> tuple:
    """Check if strategy paper drawdown is within limits."""
    config = load_pipeline_config()
    gate = config.get("paper_trading", {})
    max_dd_limit = float(gate.get("max_drawdown_pct", 0.15))
    row = _load_strategy_row_for_gate(strategy_id)
    if not row:
        return False, "Strategy not found"
    stage_since = _paper_trade_window_since(row)
    live = paper_forward_record(strategy_id, stage_since).gate_metrics()
    max_dd = float(live.get("max_drawdown_pct", 0.0))
    extra = {
        "current": round(max_dd * 100, 4),
        "threshold": round(max_dd_limit * 100, 4),
        "direction": "lt",
        "unit": "%",
    }
    if max_dd < max_dd_limit:
        return True, f"Paper drawdown: {max_dd*100:.2f}% (limit {max_dd_limit*100:.2f}%)", extra
    return False, f"Paper drawdown too high: {max_dd*100:.2f}% (limit {max_dd_limit*100:.2f}%)", extra


def _load_strategy_row_for_gate(strategy_id: str):
    # A diagnostic batch can reuse its reader. Each statement still sees
    # committed changes, and writes use independent connections.
    with kv_read_scope() as conn:
        return conn.execute(
            "SELECT metrics, verdict, stage_changed_at, created_at FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()


def _paper_trade_window_since(row) -> str:
    """Lower bound for the paper trade-evidence window.

    L-19 (2026-06-09 audit): prefer ``stage_changed_at``; fall back to
    ``created_at`` when it is missing so an empty stage timestamp can never
    unbound the evidence window to all history. Returns '' only when both are
    missing.
    """
    if not row:
        return ""
    stage_since = str(row["stage_changed_at"] or "").strip()
    if stage_since:
        return stage_since
    return str(row["created_at"] or "").strip()


def _load_gauntlet_artifact_counts(strategy_id: str) -> dict[str, int]:
    """Count real work, including stale history, excluding failed and placeholder jobs."""
    counts = {"optimization": 0, "walk_forward": 0}
    with kv_read_scope() as conn:
        rows = conn.execute(
            f"""SELECT LOWER(TRIM(br.result_type)) AS result_type,
                       {JOB_SUMMARY_SQL} AS metrics_json, br.config_json
                FROM backtest_results br
                WHERE br.strategy_id=? AND {VISIBLE_EVIDENCE_SQL}
                  AND LOWER(TRIM(br.result_type)) IN ('optimization', 'walk_forward')""",
            (strategy_id,),
        )
        for row in rows:
            kind = row["result_type"]
            metrics = result_object(row["metrics_json"])
            config = result_object(row["config_json"])
            if metrics is None or config is None or is_nonresult_validation_row(metrics, config):
                continue
            if kind == "walk_forward" and is_nonresult_wfa_row(metrics):
                continue
            counts[kind] += 1
    return counts


def _resolve_live_allocation_pct(
    days_in_stage: int,
    config: dict,
    strategy_id: str | None = None,
) -> float:
    """Resolve allocation percentage with P4-7 performance gates.

    Time-based ramp schedule, but requires performance checks to advance tiers.
    Freezes on half-retirement-threshold drawdown.
    Force-retires on hard drawdown breach.
    """
    live_cfg = config.get("live_graduated", {})
    schedule = live_cfg.get("allocation_schedule", [])
    if not isinstance(schedule, list):
        schedule = []
    weeks = max(1, int(days_in_stage // 7) + 1)

    time_based_allocation = 100.0
    for row in schedule:
        if not isinstance(row, dict):
            continue
        try:
            start = int(row.get("week_start", 1))
            end = int(row.get("week_end", 999))
            allocation = float(row.get("allocation_pct", 100))
        except Exception:
            continue
        if start <= weeks <= end:
            time_based_allocation = max(0.0, min(100.0, allocation))
            break

    # P4-7: Performance-gated ramp — check live performance before allowing increase
    if strategy_id:
        try:
            drift_data = kv_get("paper_live_drift")
            if isinstance(drift_data, dict):
                for r in drift_data.get("results", []):
                    if r.get("strategy_id") != strategy_id:
                        continue
                    if r.get("flagged"):
                        # Freeze allocation — do not ramp up
                        log.info(
                            "P4-7: Allocation freeze for %s — drift flagged: %s",
                            strategy_id, r.get("flag_reasons"),
                        )
                        return min(time_based_allocation, 25.0)  # Cap at 25%

            # Check hard drawdown threshold
            kill_switch_pct = float(live_cfg.get("decay_kill_switch_pct", 0.30))
            half_threshold = kill_switch_pct / 2.0

            baseline = kv_get(f"graduation_baseline:{strategy_id}")
            if isinstance(baseline, dict):
                baseline_sharpe = float(baseline.get("backtest_sharpe", 0) or 0)
                if baseline_sharpe > 0:
                    with get_db() as conn:
                        recent = conn.execute(
                            """SELECT pnl_pct FROM trades
                               WHERE COALESCE(strategy_id, strategy) = ?
                                 AND status = 'CLOSED' AND pnl_pct IS NOT NULL
                                 AND LOWER(COALESCE(execution_type, '')) LIKE 'live%'
                               ORDER BY closed_at DESC LIMIT 20""",
                            (strategy_id,),
                        ).fetchall()
                    pnls = [float(r["pnl_pct"]) for r in recent if r["pnl_pct"] is not None]
                    if len(pnls) >= 3:
                        cumulative = sum(pnls)
                        if cumulative < -(half_threshold * 100):
                            return min(time_based_allocation, 25.0)
        except Exception:
            pass

    return time_based_allocation


def _load_metrics_blob(row) -> dict:
    if not row:
        return {}
    try:
        parsed = json.loads(row["metrics"]) if isinstance(row["metrics"], str) else (row["metrics"] or {})
    except Exception:
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def _unwrap_metrics_dict(section: object) -> dict:
    """Return the inner ``metrics`` dict when a section nests one, else the section.

    Backtest payloads store IS/OOS either flat (``{"sharpe": ...}``) or nested
    (``{"metrics": {"sharpe": ...}}``). Shared by the quick-screen, gauntlet and
    paper gates so all three read the same shape (M-14 2026-06-09 audit).
    """
    if not isinstance(section, dict):
        return {}
    nested = section.get("metrics")
    if isinstance(nested, dict):
        return nested
    return section


def _metrics_section(metrics: dict, *keys: str) -> dict:
    """Return the first present nested section (unwrapped) for any of ``keys``."""
    if not isinstance(metrics, dict):
        return {}
    for key in keys:
        section = metrics.get(key)
        if isinstance(section, dict) and section:
            return _unwrap_metrics_dict(section)
    return {}


def _resolve_full_sample_trade_count(metrics: dict) -> float | None:
    """Prefer both disjoint slices over the headline, which often repeats OOS."""
    in_sample, out_of_sample = quick_screen_rule.explicit_slices(metrics)

    def count(section: dict) -> float | None:
        for key in ("total_trades", "trade_count", "num_trades", "trades"):
            if section.get(key) is None:
                continue
            n = _first_observation(section[key])
            if n is None or n < 0 or not n.is_integer():
                raise ValueError("Invalid trade count")
            return n
        return None

    try:
        left, right = count(in_sample), count(out_of_sample)
        if left is not None and right is not None:
            total = left + right
            return total if math.isfinite(total) else None
        return max((n for n in (count(metrics), left, right) if n is not None), default=None)
    except ValueError:
        # Missing splits are legitimate for a legacy aggregate. A corrupt
        # split cannot be repaired by borrowing the headline or sibling.
        return None


def _extract_is_oos_sharpe(metrics: dict) -> tuple[float, float]:
    """Extract (IS Sharpe, OOS Sharpe) — nested ``in_sample``/``out_of_sample``
    sections first, flat ``is_sharpe``/``oos_sharpe`` keys as fallback.

    M-14 (2026-06-09 audit): the paper->live gate read only the flat keys, which
    real backtest metrics never carry (they nest under in_sample/out_of_sample),
    so the OOS>>IS overfitting check was dead code.
    """
    if not isinstance(metrics, dict):
        return 0.0, 0.0
    in_sample = _metrics_section(metrics, "in_sample", "is")
    out_of_sample = _metrics_section(metrics, "out_of_sample", "oos")

    def _sharpe_of(section: dict, flat_key: str) -> float:
        if section:
            return _coerce_float(section.get("sharpe", section.get("sharpe_ratio", 0.0)))
        return _coerce_float(metrics.get(flat_key, 0.0))

    return _sharpe_of(in_sample, "is_sharpe"), _sharpe_of(out_of_sample, "oos_sharpe")


def _canonicalize_gauntlet_verdict_test(name: object) -> str:
    from forven.gauntlet.models import normalize_step_key

    return paper_door.test_for_step(normalize_step_key(name))


def _wfa_fold_stats(splits: object, min_fold_trades: int) -> dict:
    """Fold-level OOS evidence for a walk-forward artifact.

    evaluated = folds with >= min_fold_trades OOS trades (judgeable);
    reporting = folds that carry an explicit OOS trade count at all (modern
    artifacts always do; legacy rows / test fixtures may not);
    insufficient = folds exist and report counts, but NONE is judgeable —
    the window was too short for the strategy's trade rate.
    """
    passed = 0
    evaluated = 0
    raw_passed = 0
    reporting = 0
    total = 0
    invalid = 0
    for split in splits if isinstance(splits, list) else []:
        total += 1
        if not isinstance(split, dict):
            invalid += 1
            continue
        oos = walk_forward_sample(split)
        if oos is None:
            invalid += 1
            continue
        reports_count = "total_trades" in oos or "trades" in oos
        if reports_count:
            reporting += 1
            trades = _first_observation(oos.get("total_trades"), oos.get("trades"))
            if trades is None or not trades.is_integer() or trades < 0:
                invalid += 1
                continue
            if trades < min_fold_trades:
                continue
        sharpe = _first_observation(oos.get("sharpe"), oos.get("sharpe_ratio"))
        if sharpe is None:
            invalid += 1
            continue
        raw_passed += int(sharpe > 0)
        if reports_count:
            evaluated += 1
            passed += int(sharpe > 0)
    return {
        "total": total,
        "invalid": invalid,
        "reporting": reporting,
        "evaluated": evaluated,
        "passed": passed,
        "raw_passed": raw_passed,
        "insufficient": total > 0 and reporting > 0 and evaluated == 0,
    }


def wfa_insufficient_fold_evidence(metrics: dict) -> bool:
    """True when a walk-forward artifact has NO judgeable fold: every fold
    reports an OOS trade count below robustness_thresholds.wfa_min_fold_trades.

    Such a run is ABSENCE of evidence (the window was too short for the
    strategy's trade rate), not a merit verdict in either direction. Grading
    those coin-flip folds anyway is how S05925 reached paper on 2/5 positive
    folds of 1-3 trades each. Shared with gauntlet.status so the workflow gate
    and the UI classify it as retryable absence rather than pass or merit fail.
    """
    if not isinstance(metrics, dict):
        return False
    splits = metrics.get("splits")
    if not isinstance(splits, list) or not splits:
        return False
    try:
        threshold = minimum_fold_trades(load_pipeline_config().get("robustness_thresholds"))
    except Exception:
        threshold = minimum_fold_trades(None)
    stats = _wfa_fold_stats(splits, threshold)
    return bool(stats["insufficient"] or stats["invalid"])


def _first_observation(*values: object) -> float | None:
    """Use aliases only when the primary field is absent, never in place of zero."""
    for value in values:
        if value is not None:
            return None if isinstance(value, bool) else _coerce_optional_float(value)
    return None


def _validation_row_to_verdict_payload(
    result_type: str, metrics: dict, config: dict, *, pipeline: dict | None = None,
) -> dict:
    verdict = str(metrics.get("verdict") or "").strip().upper()
    raw_status = str(metrics.get("status") or config.get("status") or "").strip().lower()
    if verdict == "PASS":
        status = "pass"
    elif verdict == "FAIL":
        status = "fail"
    elif raw_status in _GAUNTLET_SUCCESS_STATUSES:
        status = "pass"
    elif raw_status in _GAUNTLET_FAILURE_STATUSES:
        status = "fail"
    elif raw_status == "warn":
        status = "warn"
    else:
        status = "fail"

    if result_type == "walk_forward":
        if pipeline is None:
            pipeline = load_pipeline_config()
        splits = metrics.get("splits") if isinstance(metrics.get("splits"), list) else []
        # De-noise the fold pass rate: only judge folds that actually traded enough
        # to produce a meaningful OOS Sharpe. Counting near-empty folds in the
        # DENOMINATOR penalized a strategy for windows it legitimately didn't trade
        # (e.g. a trend system that sits out a flat fold), dragging pass_rate down
        # toward a false reject. wfa_min_fold_trades is wired (Settings > Lab).
        thresholds = pipeline.get("robustness_thresholds") or {}
        stats = _wfa_fold_stats(splits, minimum_fold_trades(thresholds))
        if stats["invalid"]:
            return {
                "status": "invalid", "passed": False, "verdict": "INVALID",
                "error": "Walk-forward fold measurements are invalid. Check trade counts and finite Sharpe values.",
            }
        insufficient = bool(stats["insufficient"])
        if stats["evaluated"] > 0:
            fold_count = int(stats["evaluated"])
            pass_rate = float(stats["passed"] / stats["evaluated"])
        elif insufficient:
            # Every fold REPORTED an OOS trade count and every one was below the
            # judgeable floor: there is nothing here to grade. The old fallback
            # graded these coin-flip folds by raw sharpe>0 anyway — S05925
            # reached paper on 2/5 positive folds of 1-3 trades each (one a
            # 2-trade fold at the +10 Sharpe clamp). Insufficient evidence is
            # ABSENCE, not a pass and not a merit fail; the gate blocks with an
            # actionable "window too short" reason below.
            fold_count = 0
            pass_rate = 0.0
        else:
            # No fold reported a per-fold trade count (legacy results / test
            # fixtures): fall back to the raw sharpe-based rate over all splits so
            # the de-noising never makes pass_rate worse than the old behavior.
            fold_count = len(splits)
            pass_rate = float(stats["raw_passed"] / fold_count) if fold_count > 0 else 0.0
        # Keep the original grade and the consistency vote separate. Research
        # paper can accept either one. Probation requires both.
        _fold_min = wfa_pass_rate_floor(thresholds, pipeline.get("safety_floors") or {})
        if insufficient:
            # Not graded at all: passed=False keeps scoring conservative, and the
            # explicit marker routes the gate to an actionable "window too short"
            # block instead of a merit verdict.
            wfa_passed = False
            wfa_status = "insufficient"
        else:
            wfa_passed = (pass_rate >= _fold_min if fold_count > 0 else status == "pass")
            wfa_status = "pass" if wfa_passed else "fail"
        aggregate_oos = metrics.get("aggregate_oos") if isinstance(metrics.get("aggregate_oos"), dict) else {}
        oos_trades = _first_observation(
            metrics.get("total_oos_trades"), metrics.get("oos_trades"), aggregate_oos.get("total_trades"),
        )
        payload = {
            "status": wfa_status,
            "passed": wfa_passed,
            "folds": fold_count,
            "pass_rate": pass_rate,
            "degradation": _first_observation(metrics.get("degradation"), metrics.get("sharpe_degradation")),
            "avg_oos_sharpe": _first_observation(
                metrics.get("avg_oos_sharpe"), aggregate_oos.get("sharpe"), aggregate_oos.get("sharpe_ratio"),
            ),
            # verdict is overridden by fold pass-rate decision — if the fold
            # consistency check passes, report PASS here so _verdict_payload_failed
            # does not re-reject on the raw stored verdict (which may be FAIL for
            # non-fold reasons like negative avg IS Sharpe).
            "verdict": "PASS" if wfa_passed else ("INSUFFICIENT" if insufficient else verdict),
            "raw_verdict": verdict,  # preserve for auditability
        }
        if insufficient:
            payload["insufficient_fold_evidence"] = True
        if oos_trades is not None:
            payload["total_oos_trades"] = int(oos_trades)
        if isinstance(metrics.get("baseline_hurdle"), dict):
            # The policy re-evaluates this measurement at today's threshold.
            # Never source alpha from an older cached strategy verdict.
            payload["baseline_hurdle"] = metrics["baseline_hurdle"]
        return payload

    if result_type == "monte_carlo":
        prob_profitable = _first_observation(metrics.get("prob_profitable"))
        percentile_score = _first_observation(metrics.get("percentile_score"), metrics.get("robustness_pct"))
        if percentile_score is None and prob_profitable is not None:
            percentile_score = prob_profitable / 100.0
        return {
            "status": status,
            "passed": status == "pass",
            "max_dd_p95": monte_carlo_tail_drawdown(metrics),
            "n_trades": measurement_count(metrics, "n_trades", "trade_count", "total_trades"),
            "n_simulations": measurement_count(metrics, "n_simulations", "simulations", "num_simulations"),
            "percentile_rank": _coerce_optional_float(metrics.get("percentile_rank")),
            "percentile_score": percentile_score,
            "prob_profitable": prob_profitable,
            "verdict": verdict,
        }

    if result_type == "param_jitter":
        if metrics.get("not_applicable") is True and validate_robustness_payload(result_type, metrics)["ok"]:
            return {"status": "pass", "passed": True, "not_applicable": True, "verdict": "NOT_APPLICABLE"}
        rate = jitter_retention_rate(metrics)
        if rate is None:
            # _battery_evidence_reason blocks this only when jitter is required.
            return {
                "status": "invalid", "passed": False, "verdict": "INVALID", "pass_rate": None,
                "error": "Parameter jitter needs a measured stability pass rate.",
            }
        return {
            "status": status,
            "passed": status == "pass",
            "pct_positive_sharpe": _first_observation(metrics.get("pct_positive_sharpe")),
            "pass_rate": rate,
            "verdict": verdict,
        }

    if result_type == "cost_stress":
        # Match the legitimacy check's precedence. A nested rerun is the
        # measurement, while a flattened field can be a stale summary.
        stressed = metrics.get("stressed")
        if isinstance(stressed, dict):
            observed = _first_observation(stressed.get("sharpe_ratio", stressed.get("sharpe")))
            if "total_trades" in stressed or "original" in metrics:
                trades = _first_observation(stressed.get("total_trades"))
                if trades is None or trades < 1 or not trades.is_integer():
                    observed = None
        else:
            observed = _first_observation(metrics.get("stressed_sharpe")) if "stressed" not in metrics else None
        return {
            "status": status,
            "passed": status == "pass",
            "degradation_pct": _first_observation(metrics.get("degradation_pct")),
            "stressed_sharpe": observed,
            "verdict": verdict,
        }

    if result_type == "regime_split":
        return {
            "status": status,
            "passed": status == "pass",
            "n_regimes": int(_coerce_float(metrics.get("n_regimes"), 0.0) or 0),
            "n_trades": int(_first_observation(metrics.get("n_trades"), metrics.get("trade_count")) or 0),
            # Project profitable-regime share (0-1) so the regime profitability floor
            # gate can read it; without this the calibration gate was dead.
            "profitable_regime_pct": _coerce_optional_float(metrics.get("profitable_regime_share")),
            "verdict": verdict,
        }

    return {"status": status, "passed": status == "pass", "verdict": verdict}


def measured_validation_payload(
    result_type: str, metrics: dict, config: dict, *, pipeline: dict | None = None,
) -> dict:
    """One measurement check for the gate, the workflow and the status card.

    A submitted plan can specify a floor but cannot supply observations.
    Keep a malformed latest result visible so an earlier pass cannot replace it.
    """
    key = _canonicalize_gauntlet_verdict_test(result_type)
    payload = _validation_row_to_verdict_payload(key, metrics, config, pipeline=pipeline)
    if metrics.get("non_required_failure") or config.get("non_required_failure"):
        payload["non_required_failure"] = True
    evidence = {**metrics, **payload}
    if key == "monte_carlo":
        evidence.setdefault("min_trades", config.get("min_trades", 10))
    validity = validate_robustness_payload(key, evidence)
    if not validity["ok"]:
        payload.update(status="invalid", passed=False, error=validity["reason"])
    elif key == "walk_forward" and payload.get("raw_verdict") not in ("PASS", "FAIL") and not payload.get("error"):
        payload.update(status="invalid", passed=False, error="The original walk-forward grade is missing. Re-run validation.")
    elif key != "walk_forward" and not payload.get("not_applicable") and payload.get("verdict") not in ("PASS", "FAIL"):
        # A successful job only tells us that it ran. The workflow and the
        # approval reader both need the resulting grade, even in observe mode.
        payload.update(status="invalid", passed=False, error=f"Missing {key} grade. Re-run validation.")
    return payload


def is_nonresult_wfa_row(metrics_blob: object) -> bool:
    """True when a COMPLETED walk_forward row EXPLICITLY measured nothing: an
    empty splits list and zero OOS trades. Such a run carries no evidence in
    either direction.

    Distinct from is_nonresult_validation_row (errored/pending rows): this row
    completes with status='succeeded' and no error — e.g. a run against an
    orphaned runtime class emits zero signals and persists a 0-fold FAIL /
    INSUFFICIENT verdict, which then displaces a genuine earlier pass as the
    "latest" row (the S06885 case, 2026-07-11). Deliberately narrow:
    - a re-run with REAL folds that genuinely fails must still displace an
      older pass (degraded re-runs are never masked);
    - a legacy verdict-only row (no `splits` key at all) is shape-unknown, not
      measured-zero. It owns the latest slot but still needs measurements;
    - real-but-tiny folds keep the designed "insufficient evidence" handling."""
    metrics = metrics_blob if isinstance(metrics_blob, dict) else {}
    splits = metrics.get("splits")
    if not isinstance(splits, list) or len(splits) > 0:
        return False
    aggregate_oos = metrics.get("aggregate_oos") if isinstance(metrics.get("aggregate_oos"), dict) else {}
    oos_trades = (
        metrics.get("total_oos_trades")
        or metrics.get("oos_trades")
        or aggregate_oos.get("total_trades")
    )
    try:
        return float(oos_trades or 0.0) <= 0.0
    except (TypeError, ValueError):
        return True


def validation_staleness(row: sqlite3.Row, config: dict) -> dict[str, bool | None]:
    """One provenance check for the gate, its status and the score used to rank candidates."""
    from forven.data_provenance import is_stale_data_artifact
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION, artifact_engine_version
    from forven.strategies.identity import stale_source_identity

    version = artifact_engine_version(config)
    try:
        stale_data = is_stale_data_artifact(config, str(row["symbol"] or ""), str(row["timeframe"] or "1h"))
    except Exception:
        # A check that cannot run cannot clear a result for use, including
        # when the reported verdict is a failure.
        log.warning("Cannot verify data for result %s", row["result_id"], exc_info=True)
        stale_data = True
    return {
        "stale_engine": None if version is None else version != BACKTEST_ENGINE_VERSION,
        "stale_source": stale_source_identity(config),
        "stale_data": stale_data,
    }


def _extract_gauntlet_verdict_payloads(strategy_id: str, row, metrics: dict) -> tuple[dict[str, object], str | None]:
    from forven.engine_provenance import is_stale_engine_artifact

    payloads: dict[str, object] = {}
    fallback_payloads: dict[str, object] = {}

    metrics_blob = metrics if isinstance(metrics, dict) else {}
    verdict_tests = metrics_blob.get("verdict_tests")
    if isinstance(verdict_tests, dict):
        for test_name, payload in verdict_tests.items():
            normalized_name = _canonicalize_gauntlet_verdict_test(test_name)
            if normalized_name and isinstance(payload, dict):
                fallback_payloads.setdefault(normalized_name, payload)

    verdict_blob = _parse_json_blob(row["verdict"], {}) if row and row["verdict"] else {}
    # A cached strategy verdict blob stamped by a DIFFERENT engine version is
    # stale evidence in its entirety — never let it backfill test payloads.
    if is_stale_engine_artifact(verdict_blob):
        verdict_blob = {}
    stored_tests = verdict_blob.get("tests") if isinstance(verdict_blob, dict) else {}
    if isinstance(stored_tests, dict):
        for test_name, payload in stored_tests.items():
            normalized_name = _canonicalize_gauntlet_verdict_test(test_name)
            if normalized_name and isinstance(payload, dict):
                fallback_payloads.setdefault(normalized_name, payload)

    with get_db() as conn:
        parsed_rows = validation_artifacts(conn, strategy_id, _current_params_hash_for_ordering(conn, strategy_id))

    stale_types: set[str] = set()
    for result_row, config_blob in parsed_rows:
        normalized_type = _canonicalize_gauntlet_verdict_test(result_row["result_type"])
        if normalized_type in payloads or normalized_type in stale_types:
            continue
        metrics_blob = result_object(result_row["metrics_json"])
        if metrics_blob is None or is_nonresult_validation_row(metrics_blob, config_blob):
            continue
        if normalized_type == "walk_forward" and is_nonresult_wfa_row(metrics_blob):
            continue
        # Claim the type so neither a cached label nor an older measurement
        # can supply a verdict after a change in engine, source or data.
        if any(validation_staleness(result_row, config_blob).values()):
            stale_types.add(normalized_type)
            continue
        payloads[normalized_type] = measured_validation_payload(normalized_type, metrics_blob, config_blob)

    # A cached verdict may describe an existing artifact, but never supply
    # measurements, eligibility, or status. An allowlist also keeps arbitrary
    # nested cache objects out of comparisons and gate reports.
    for name, cached in fallback_payloads.items():
        current = payloads.get(name)
        if not isinstance(current, dict):
            continue
        for field in ("label", "description", "notes"):
            value = cached.get(field)
            if isinstance(value, str) and value and field not in current:
                current[field] = value

    overall_status: str | None = None
    if payloads:
        overall_status = "pass"
        for value in payloads.values():
            if isinstance(value, dict) and _verdict_payload_failed(value):
                overall_status = "fail"
                break
    return payloads, overall_status


def _verdict_payload_failed(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False

    if payload.get("error"):
        return True

    status = str(payload.get("status") or "").strip().lower()
    if status in _GAUNTLET_FAILURE_STATUSES:
        return True

    verdict = str(payload.get("verdict") or "").strip().lower()
    if verdict in _GAUNTLET_FAILURE_STATUSES:
        return True

    ok = payload.get("ok")
    if isinstance(ok, bool):
        return not ok

    passed = payload.get("passed")
    if isinstance(passed, bool):
        return not passed

    return False


def verify_backtest_persisted(strategy_id: str) -> tuple[bool, str, dict]:
    """Verify that backtest results exist in SQLite before allowing lifecycle transitions."""
    from forven.db import get_db

    with get_db() as conn:
        sqla_result = conn.execute(
            "SELECT result_id, created_at, metrics_json FROM backtest_results WHERE strategy_id = ? ORDER BY created_at DESC LIMIT 1",
            (strategy_id,),
        ).fetchone()

    if sqla_result and sqla_result["metrics_json"]:
        return True, "Found SQLite backtest results", {"source": "sqlite", "result_id": sqla_result["result_id"]}

    return False, "No backtest results found in SQLite", {}


def verify_backtest_exists_for_stage_transition(strategy_id: str, target_stage: str) -> tuple[bool, str]:
    """Verify backtest data exists before allowing stage transitions. Prevents phantom container failures.

    Only enforced for paper and live_graduated stages — earlier stages (quick_screen, gauntlet)
    don't require backtest results because strategies are still being evaluated.
    Accepts strategy-level metrics as valid evidence of backtesting (set by
    _sync_strategy_metrics_and_promote_if_eligible), not just the backtest_results table.
    """
    stages_requiring_backtest = {"paper", "live_graduated"}

    if target_stage.lower() not in stages_requiring_backtest:
        return True, "Stage transition allowed without backtest verification"

    # Check if the strategy already has backtest metrics stored on the record itself
    # (set by _sync_strategy_metrics_and_promote_if_eligible or run_testing_step)
    import json as _json
    from forven.db import get_db as _get_db
    with _get_db() as conn:
        strat_row = conn.execute(
            "SELECT metrics FROM strategies WHERE id = ?", (strategy_id,),
        ).fetchone()
    if strat_row:
        try:
            metrics = _json.loads(strat_row["metrics"] or "{}")
            if metrics.get("sharpe") is not None or metrics.get("total_trades") is not None:
                return True, "Verified: strategy has backtest metrics"
        except (_json.JSONDecodeError, KeyError):
            pass

    # Fall back to checking the backtest_results table
    has_data, message, _ = verify_backtest_persisted(strategy_id)

    if not has_data:
        return False, f"BLOCKED: Cannot transition to {target_stage} - no backtest results persisted. {message}"

    return True, f"Verified: {message}"

def _evaluate_source_divergence_gate(
    strategy_id: str, general_settings: Any, *, block_when_missing: bool | None = None
) -> tuple[bool, str]:
    """Cache-only source-divergence promotion gate.

    Refuses to admit a strategy into a capital-bearing stage when the price series
    it was VALIDATED on (e.g. Binance parquet) diverges materially from the venue it
    will TRADE on (HyperLiquid). The divergence is PRE-COMPUTED out of band by the
    ``forven-source-reconciliation`` job and read here cache-only via ``kv_get``
    (SELECT-only). This gate MUST NOT fetch or write: ``transition_stage`` runs
    ``evaluate_promotion`` while deliberately holding its connection READ-ONLY (the
    first write is deferred until every gate passes — see ``brain.py:1181-1188``), so
    a blocking write reachable from here would self-deadlock against that deferred
    writer for the full busy-timeout. Cache-only reads preserve that invariant.

    Missing / stale / insufficient-overlap readings block by default. Operators can
    explicitly set ``block_when_missing=false`` to accept unknown source divergence,
    but the capital path never opts into that risk implicitly.

    ``block_when_missing=False`` from the caller narrows that further for one hop:
    the research paper door (forven.paper_door) blocks paper only on a MEASURED
    divergence — paper risks no capital and a reading arrives within hours — while
    the live hop keeps the configured behaviour.
    """
    cfg: dict[str, Any] = {}
    if isinstance(general_settings, dict):
        engine = general_settings.get("data_engine_settings")
        if isinstance(engine, dict):
            candidate = engine.get("source_reconciliation")
            if isinstance(candidate, dict):
                cfg = candidate
    if cfg.get("enabled", False) is False:
        return True, "source reconciliation disabled"

    configured_block = cfg.get("block_when_missing", True)
    minimum = measurement_count(cfg, "min_overlap_bars") if "min_overlap_bars" in cfg else 1
    if cfg["enabled"] is not True or not isinstance(configured_block, bool) or not minimum:
        return False, GateRejection(
            "Verify the source reconciliation configuration.", reason_code="source_reconciliation_pending",
        )
    block_when_missing = configured_block if block_when_missing is None else (configured_block and block_when_missing)

    max_threshold = _first_observation(cfg.get("max_divergence_pct", 2.0))
    staleness_hours = _first_observation(cfg.get("staleness_hours", 24.0))
    if max_threshold is None or max_threshold < 0 or staleness_hours is None or staleness_hours <= 0:
        return False, GateRejection(
            "Verify the source reconciliation limits before promotion.", reason_code="source_reconciliation_pending",
        )

    # Current symbol/timeframe (SELECT-only; safe inside the outer write txn).
    with kv_read_scope() as conn:
        row = conn.execute(
            "SELECT symbol, timeframe FROM strategies WHERE id = ?", (strategy_id,)
        ).fetchone()
    symbol = str((row["symbol"] if row else "") or "").strip().upper()
    timeframe = str((row["timeframe"] if row else "") or "").strip().lower() or "1h"
    if not symbol or symbol == "GENERIC":
        return False, GateRejection(
            "Verify the market for the venue price comparison.", reason_code="source_reconciliation_pending",
        )

    from forven.source_reconciliation import comparison_gap, divergence_key

    payload = kv_get(divergence_key(symbol, timeframe))

    def _missing(reason: str) -> tuple[bool, str]:
        if block_when_missing:
            return False, GateRejection(
                f"Source reconciliation pending ({reason}) — divergence not yet "
                f"computed for {symbol} {timeframe}",
                reason_code="source_reconciliation_pending",
            )
        return True, f"source reconciliation unavailable ({reason}) — allowing"

    if not isinstance(payload, dict):
        return _missing("no data")
    gap = comparison_gap(
        payload, symbol, timeframe, now=datetime.now(timezone.utc), staleness_hours=staleness_hours,
        min_overlap_bars=minimum, require_close=block_when_missing,
    )
    if gap:
        return _missing(gap)
    if payload.get("status") == "same_venue":
        return True, "Research and live prices use the same venue."
    max_div = payload["max_divergence_pct"]
    if max_div > max_threshold:
        backtest_source = payload.get("backtest_source", "backtest")
        live_venue = payload.get("live_venue", "live")
        overlap = payload.get("overlap_bars", 0)
        mean_div = _first_observation(payload.get("mean_divergence_pct")) or 0.0
        log.info(
            "source-divergence gate BLOCK %s: max %.2f%% (mean %.2f%%) > %.2f%% (%s vs %s)",
            strategy_id, max_div, mean_div, max_threshold, backtest_source, live_venue,
        )
        return False, GateRejection(
            f"Source price divergence max {max_div:.2f}% (mean {mean_div:.2f}%) exceeds "
            f"{max_threshold:.2f}% ({backtest_source} vs {live_venue}, {overlap} bars) — "
            f"re-validate on the trade venue's data before promotion",
            reason_code="source_divergence_reject",
        )
    return True, f"source divergence {max_div:.2f}% within {max_threshold:.2f}%"


def evaluate_promotion(
    strategy_id: str,
    from_stage: str,
    to_stage: str,
    *,
    record_rejection: bool = True,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Single source of truth for all promotion decisions in the 4-step gauntlet.

    ``dry_run=True`` evaluates the exact same gates but guarantees NO writes:
    no rejection records, no dethrone approvals, no symbol auto-assignment, no
    graduation-baseline snapshot. Read-only status/explain surfaces that may be
    polled fleet-wide must use it — a poll must never mutate pipeline state.
    """
    if dry_run:
        record_rejection = False
    config = load_pipeline_config()
    normalized_from = _normalize_pipeline_stage(from_stage)
    normalized_to = _normalize_pipeline_stage(to_stage)

    # A broken research boundary invalidates the approval even when the actual
    # one-shot verdict is due at a later hop. Never request a draw here.
    if normalized_to in {"gauntlet", "paper", "live_graduated"}:
        from forven.research_contract import research_holdout_settings
        from forven.research_holdout import HoldoutConfigurationError, UNREADABLE_POLICY, protected_cutoff

        try:
            general_settings = kv_get("forven:settings", {})
            if not isinstance(general_settings, dict):
                raise HoldoutConfigurationError(UNREADABLE_POLICY)
            protected_cutoff(research_holdout_settings(general_settings))
        except HoldoutConfigurationError as exc:
            return False, GateRejection(str(exc), reason_code="holdout_configuration")
        except Exception:
            log.warning("Cannot verify the research holdout policy", exc_info=True)
            return False, GateRejection(UNREADABLE_POLICY, reason_code="holdout_configuration")
    else:
        general_settings = kv_get("forven:settings")

    # --- Funding-data completeness gate (stage-aware) ---
    # A backtest that couldn't fully account for perp funding (missing funding
    # history) has slightly distorted PnL. That matters for LIVE capital, so we
    # BLOCK ->live_graduated until the data is backfilled and the strategy
    # re-tests. For PAPER we ALLOW it through: paper runs on testnet and measures
    # real funding directly, and "achievable paper / strict live" is the chosen
    # posture — holding a strategy that passed every robustness test out of paper
    # over a data-collection gap silently deletes winners. The scheduled funding
    # reconcile (now covering every asset strategies trade) backfills the asset so
    # a later ->live re-test has complete data. funding_applied is only set by
    # post-change backtests, so older strategies (no key) are unaffected.
    # NB: this runs inside the gate's open write txn — no network backfill here.
    if normalized_to == "live_graduated" and (
        not isinstance(general_settings, dict)
        or general_settings.get("backtest_include_funding", True)
    ):
        funding_metrics = _load_metrics_blob(_load_strategy_row_for_gate(strategy_id))
        if funding_metrics.get("funding_applied") and not funding_metrics.get("funding_complete", True):
            return False, GateRejection(
                "Funding data incomplete — backfill funding history and re-run "
                "the backtest before live promotion", reason_code="funding_incomplete",
            )

    # --- Symbol gate: require a valid trading symbol for forward stages ---
    if normalized_to not in {"archived", "rejected"}:
        with kv_read_scope() as conn:
            sym_row = conn.execute(
                "SELECT * FROM strategies WHERE id = ?", (strategy_id,)
            ).fetchone()
        if sym_row and normalized_to in {"paper", "live_graduated"}:
            from forven.strategies.identity import execution_identity_error

            identity_row = dict(sym_row)
            identity_error = execution_identity_error(
                identity_row, str(identity_row.get("runtime_type") or identity_row.get("type") or ""),
            )
            if identity_error:
                return False, GateRejection(identity_error, reason_code="execution_market_conflict")
            from forven.strategies.source_lookahead import imported_runtime_negative_shift_reason

            lookahead_error = imported_runtime_negative_shift_reason(identity_row.get("runtime_type"))
            if lookahead_error:
                return False, GateRejection(f"Strategy code {lookahead_error}", reason_code="invalid_strategy_code")
        current_sym = str((sym_row["symbol"] if sym_row else "") or "").strip().upper()
        if not current_sym or current_sym == "GENERIC":
            if dry_run:
                return False, GateRejection(
                    "No valid symbol — run backtests on at least one trading pair", reason_code="no_symbol_evidence",
                )
            # Attempt auto-resolution from backtest results
            from forven.db import auto_assign_best_symbol
            assigned = auto_assign_best_symbol(strategy_id)
            if not assigned:
                return False, GateRejection(
                    "No valid symbol — run backtests on at least one trading pair", reason_code="no_symbol_evidence",
                )

    # --- Source-reconciliation gate (cache-only) ---
    # Before a strategy bears capital, ensure the price series it was validated on
    # has not diverged from the venue it will trade on. The metric is pre-computed
    # out of band; this read is SELECT-only (kv_get) so it is safe inside the open
    # write txn. Logged under the gate of the FROM stage (gauntlet for ->paper,
    # paper for ->live_graduated) to match the other gates' rejection records.
    if normalized_to in {"paper", "live_graduated"}:
        div_ok, div_reason = _evaluate_source_divergence_gate(
            strategy_id,
            general_settings,
            block_when_missing=(
                paper_door.block_missing_reconciliation(config) if normalized_to == "paper" else None
            ),
        )
        if not div_ok:
            stage_label = "gauntlet" if normalized_to == "paper" else "paper"
            # Honor record_rejection like every other gate site: read-only
            # evaluations (the Forge status endpoint polls this every 10s per
            # open detail page) must never feed the gate_rejections log — an
            # unconditional write here let 5 page VIEWS of a pending-
            # reconciliation strategy trip the repeated-failure auto-archive.
            if record_rejection:
                _log_gate_rejection_record(strategy_id, stage_label, div_reason, config)
            return False, div_reason

    # Several strategies may trade the same market: the old one-per-slot
    # tournament (paper_slot_competition_enabled) was removed 2026-10.
    if normalized_to == "gauntlet":
        result = _evaluate_quick_screen_gate(strategy_id, config)
        # A test mode can spend more computation on raw parameters. It can
        # never turn missing/corrupt measurements into admissible evidence.
        # Keep the same canonical backtest requirement in the stage writer.
        if (normalized_from == "quick_screen"
                and getattr(result[1], "reason_code", None) not in {"data_quality_hold", "no_metrics_error"}):
            if config.get("testing_mode") is True:
                return True, QuickScreenDeferral("research_testing_mode")
            if (isinstance(general_settings, dict) and general_settings.get("paper_test_mode_enabled") is True
                    and general_settings.get("paper_test_bypass_gates_enabled") is True):
                return True, QuickScreenDeferral("paper_test_mode")
        if record_rejection and not result[0]:
            _log_gate_rejection_record(strategy_id, "quick_screen", result[1], config)
        return result
    if normalized_to == "paper":
        result = _evaluate_gauntlet_gate(strategy_id, config, dry_run=dry_run)
        if result[0]:
            # Capacity, not merit: the door passed, so the strategy either takes a
            # free paper slot or waits in the evidence-ranked queue (paper_pool).
            queued = paper_admission_reason(strategy_id, config, record=not dry_run, keep_place=True)
            if queued:
                wait = GateRejection(queued, reason_code="paper_queue_full")
                wait.paper_evidence = getattr(result[1], "paper_evidence", None)
                wait.graded_metrics = getattr(result[1], "graded_metrics", None)
                result = (False, wait)
        if record_rejection and not result[0]:
            _log_gate_rejection_record(strategy_id, "gauntlet", result[1], config)
        return result
    if normalized_to == "live_graduated":
        result = _evaluate_paper_gate(strategy_id, config, dry_run=dry_run)
        if record_rejection and not result[0]:
            _log_gate_rejection_record(strategy_id, "paper", result[1], config)
        return result
    if normalized_to in {"archived", "rejected"}:
        return True, "Manual or policy-driven archival"
    return True, f"Transition from {normalized_from or from_stage} to {normalized_to or to_stage} allowed"


def _extract_reason_code(reason_text: str) -> str:
    """Extract a machine-readable reason code from gate rejection text."""
    text = reason_text.lower()
    if text.removeprefix("gate failure: ").startswith("the original walk-forward test failed and "):
        return "wfa_both_reject"
    if text.removeprefix("gate failure: ").startswith("thin edge:"):
        return "thin_edge_reject"
    if text.removeprefix("gate failure: ").startswith("redundant correlated twin:"):
        return "redundant_correlated_twin"
    if text.removeprefix("gate failure: ").startswith("losing side leg"):
        return "losing_side_leg"
    if text.removeprefix("gate failure: ").startswith("multi-tf sweep incomplete:"):
        return "missing_evidence"
    # Research holdout (research_holdout.gate_message). Matched first because its
    # messages embed free text (family name, verdict and hurdle reasons) that the
    # broad rules below could misread. A test that is running, errored or out of
    # budget has no verdict yet. Read as gate_reject, it failed the gauntlet
    # workflow step, and a failed step gets the strategy archived (S10869 and
    # S11388 reached paper only because their tests finished first). Only a
    # completed FAIL is merit.
    if "research holdout requires" in text or "research holdout settings are unreadable" in text:
        return "holdout_configuration"
    if "held-back test needs operator review" in text:
        return "holdout_review"
    if "held-back test pending" in text:
        return "holdout_pending"
    if "held-back test budget" in text:
        return "holdout_budget_exhausted"
    if "held-back test failed" in text:
        return "holdout_reject"
    # Paper pool capacity (forven.paper_pool): the door passed, a slot is not free.
    if text.startswith("paper pool full") or "waiting for a paper slot" in text:
        return "paper_queue_full"
    if text.startswith("live evidence pending"):
        return "live_evidence_pending"
    if text.startswith("breadth test pending"):
        return "breadth_pending"
    if text.startswith("breadth test home_only"):
        return "breadth_home_only"
    if text.startswith("multi-coin live review pending"):
        return "multi_coin_live_review"
    if text.removeprefix("gate failure: ").startswith("the validated settings provide no protective stop price"):
        return "protective_stop_missing"
    # Error / no-evidence outcomes must NOT share the generic ``gate_reject``
    # bucket with genuine performance rejections. "No metrics available" means
    # the backtest never ran (db-lock / timeout / process-restart / blocked
    # import / codegen crash) — not evidence of a bad edge — and "zero trades"
    # is a config/no-signal outcome. Keeping them in their own buckets stops
    # them from feeding the repeated-failure counter that auto-archives losers.
    if "metrics available" in text:
        return "no_metrics_error"
    # Evidence-ABSENCE outcomes one stage later than no_metrics_error: the gauntlet
    # artifacts/tests have not been run or persisted YET (work queued, optimization in
    # flight, validation awaiting a re-run). These previously fell into wfa_reject via
    # the "walk"+"forward" match below and accumulated toward the repeated-failure
    # auto-archive even though they say nothing about edge quality. Classify them
    # before the quality-failure matches so they get their own (counter-exempt) codes.
    if "persisted optimization or walk-forward run" in text:
        return "artifacts_pending"
    # A validation test is mid-run: its verdict is pending, not absent. Blocks
    # the gate until the result lands (self-resolving within minutes) — never a
    # merit failure, never feeds the repeated-failure archive counter.
    if "validation in flight" in text:
        return "validation_in_flight"
    # Engine-version staleness: the artifacts were produced by a DIFFERENT
    # backtest engine (stats-affecting change bumped BACKTEST_ENGINE_VERSION).
    # They are awaiting automatic re-validation — absence of current evidence,
    # not evidence of a bad edge. Matched before stale_validation so the more
    # specific code wins.
    if "engine version" in text or "stale-engine" in text:
        return "stale_engine_artifacts"
    # Data-semantics staleness (data_provenance): the stream cadence/scale a
    # verdict was scored on has changed — awaiting re-validation, not merit.
    if "data fingerprint" in text or "stale-data" in text or "data semantics" in text:
        return "stale_data_artifacts"
    if "stale validation tests" in text or "ordering violation" in text:
        return "stale_validation"
    if "zero trades" in text or "produces no signals" in text:
        return "zero_trade"
    # The quick screen's sub-floor window ("N trades ... (minimum M): too few to judge").
    if "too few to judge" in text or ("insufficient trade count" in text and "sharpe undefined" in text):
        return "insufficient_trades"
    # L-21 (2026-06-09 audit): paper warm-up rejections ("Insufficient paper
    # duration/sample/trades") are absence of forward evidence, not evidence of
    # a bad edge. A dedicated code replaces the brittle startswith/SQL-NOT-LIKE
    # text matching that previously carved these out of the dethrone counter.
    if text.startswith("insufficient paper"):
        return "insufficient_paper_evidence"
    # Source-reconciliation evidence-ABSENCE: the out-of-band job has not computed
    # (or has let go stale) a divergence reading for this symbol/timeframe. That
    # says nothing about edge quality or actual venue divergence, so it must not
    # share the counting source_divergence_reject bucket — with block_when_missing
    # defaulting on, a never-reconciled pair would otherwise mass-archive its
    # whole gauntlet cohort in 5 routine evaluations. A MEASURED divergence above
    # threshold still counts below.
    if "source reconciliation pending" in text or "source reconciliation unavailable" in text:
        return "source_reconciliation_pending"
    # "Gauntlet missing (verdict evidence|required verdict tests)": absence of a
    # persisted verdict, not a walk-forward MERIT reject. Matched before the "walk"
    # +"forward" branch below, which would otherwise text-match the test-name list
    # (e.g. "...: walk_forward") to the COUNTING wfa_reject code. Live sites carry
    # missing_evidence structurally; this protects historical prose-only DB rows.
    if "missing" in text and "verdict" in text:
        return "missing_evidence"
    # No symbol assigned yet: the strategy is blank/GENERIC and has no backtest
    # on a real pair to auto-resolve one from. Evidence-ABSENCE, not merit — the
    # gate never judged an edge, it could not find a market to judge it on. This
    # is the single most common state for a freshly authored strategy, so
    # bucketing it as gate_reject told the operator to "revise or archive" a
    # strategy whose only problem is that nobody has backtested it yet, AND fed
    # the repeated-failure archive counter on a dry-run status poll.
    if "no valid symbol" in text:
        return "no_symbol_evidence"
    if "divergence" in text:
        return "source_divergence_reject"
    if "overfit" in text:
        return "overfit_reject"
    if "cost stress reject" in text or "p25-4 reject" in text or "gauntlet required verdict tests failed" in text:
        return "robustness_reject"
    # WFA fold-DENSITY shortfalls are evidence-insufficiency, not merit: the
    # window was too small for the strategy's trade cadence to produce >=2
    # judgeable folds (S06127 2026-07-06: auto-archived on 5 background polls of
    # one unchanged sparse-fold artifact, then PASSED 0.67 fold-pass-rate once
    # the window was sized to its cadence). Matched before the generic "s00552"
    # bucket so these never feed the repeated-failure archive counter. The fold
    # PASS-RATE reject stays a genuine (counting) s00552_reject.
    if "walk-forward window insufficient" in text or (
        "walk-forward has" in text and "requires minimum" in text
    ):
        return "wfa_window_insufficient"
    if "s00552" in text:
        return "s00552_reject"
    if "s00152" in text:
        return "s00152_reject"
    if "sharpe" in text and ("low" in text or "gap" in text):
        return "sharpe_reject"
    if "drawdown" in text:
        return "drawdown_reject"
    if "return" in text and "low" in text:
        return "return_reject"
    if "win rate" in text:
        return "win_rate_reject"
    if "profit factor" in text or "pf" in text:
        return "profit_factor_reject"
    if "robustness" in text:
        return "robustness_reject"
    if "walk" in text and "forward" in text:
        return "wfa_reject"
    if "monte carlo" in text:
        return "monte_carlo_reject"
    if "missing" in text:
        return "missing_evidence"
    if "duplicate" in text:
        return "duplicate_reject"
    if "timeout" in text:
        return "timeout_reject"
    if "not found" in text:
        return "not_found"
    return "gate_reject"


def _resolve_reason_code(reason: str) -> str:
    """Resolve a rejection's taxonomy code, preferring a STRUCTURAL code.

    A :class:`GateRejection` carries its code from the rejection site, so an
    evidence-absence classification never depends on prose matching (goal 1/2).
    Plain strings — including historical ``gate_rejections`` DB rows, which store
    prose only — fall back to the ``_extract_reason_code`` text matcher (goal 4).
    """
    code = getattr(reason, "reason_code", None)
    if code:
        return code
    return _extract_reason_code(str(reason))


def classify_rejection_reason(reason: str) -> tuple[str, str]:
    """Public taxonomy view for read-only explain surfaces.

    Returns ``(reason_code, kind)`` where kind is ``"evidence"`` — the rejection
    is absence/staleness of evidence (tests not run yet, work in flight, stale
    artifacts, paper warm-up) and resolves by producing evidence — or
    ``"merit"`` — the strategy was measured and failed a quality bar. Same
    classification the 5-strike auto-archive uses, so an explain surface never
    tells the operator a warm-up wait is a quality failure (or vice versa).
    """
    code = _resolve_reason_code(reason)
    kind = "evidence" if code in _EVIDENCE_ABSENCE_REASON_CODES else "merit"
    return code, kind


def _paper_confirmation_metrics(strategy_id: str, row: sqlite3.Row) -> dict | None:
    with kv_read_scope() as conn:
        result = workflow_confirmation(conn, strategy_id)
    # Keep legacy, workflow-less diagnostics readable. Actual admission also
    # requires capture_confirmation to verify the execution contract.
    return _load_metrics_blob(row) if result is None else confirmation_metrics(result)


def confirmation_summary(metrics: dict) -> dict:
    """Use the same performance slice and sample size as the paper gate."""
    _, oos = quick_screen_rule.explicit_slices(metrics)
    return {**(oos or _unwrap_metrics_dict(metrics)), "total_trades": _resolve_full_sample_trade_count(metrics)}


def _compact_metrics(metrics: dict) -> dict:
    fields = (
        "sharpe", "total_return_pct", "max_drawdown_pct", "win_rate",
        "profit_factor", "total_trades", "robustness_score", "composite_robustness_score",
    )
    return {key: metrics[key] for key in fields if metrics.get(key) is not None}


def _load_metrics_snapshot_for_rejection(strategy_id: str, gate: str) -> dict | None:
    """Early failures have no graded paper confirmation. Never use the headline in its place."""
    try:
        if gate == "gauntlet":
            _, metrics, _ = _read_paper_confirmation(strategy_id)
            return _compact_metrics(confirmation_summary(metrics)) if metrics else None
        row = _load_strategy_row_for_gate(strategy_id)
        return _compact_metrics(_load_metrics_blob(row)) if row else None
    except Exception:
        return None


def _log_gate_rejection_record(strategy_id: str, gate: str, reason_text: str, config: dict) -> None:
    """P0-2/P3-1: Log structured gate rejection with failure taxonomy fields."""
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION

    # Prefer the structural code carried by a GateRejection (exempt-class rejections
    # never re-parse prose); fall back to text matching for plain strings.
    reason_code = _resolve_reason_code(reason_text)
    metrics_snapshot = getattr(reason_text, "graded_metrics", None)
    if metrics_snapshot is None:
        metrics_snapshot = _load_metrics_snapshot_for_rejection(strategy_id, gate)
    # Provenance: which engine produced the numbers this rejection judged. Lets
    # triage distinguish "rejected by the current engine" from "rejected on
    # since-fixed math" without archaeology.
    metrics_snapshot = dict(metrics_snapshot or {})
    metrics_snapshot["engine_version"] = BACKTEST_ENGINE_VERSION
    if checks := getattr(reason_text, "paper_evidence", None):
        metrics_snapshot["paper_evidence"] = checks.receipt
    gate_config = config.get(gate, {})
    resolved_thresholds = {k: v for k, v in gate_config.items() if isinstance(v, (int, float, str, bool))}

    # P3-1: Enrich with strategy_type and regime_context for taxonomy
    strategy_type = None
    regime_context = None
    cleanup_review = None
    try:
        with get_db() as conn:
            from forven.candidate_review import REVIEW_COLUMNS, review

            row = conn.execute(
                f"SELECT s.name, {REVIEW_COLUMNS} FROM strategies s WHERE s.id = ?", (strategy_id,)
            ).fetchone()
            if row:
                if (gate in {"quick_screen", "gauntlet"} and row["stage"] == gate
                        and any(key in metrics_snapshot for key in (
                            "sharpe", "profit_factor", "total_return_pct", "win_rate", "max_drawdown_pct",
                        ))):
                    # Polling a gate does not generate another observation.
                    # Keep the audit rows, counting only distinct measured
                    # snapshots for this candidate in its current stage.
                    cleanup_review = review(row)
                    observation = [row[key] for key in (
                        "stage_changed_at", "type", "runtime_type", "symbol", "timeframe", "params",
                    )]
                    metrics_snapshot["stage_since"] = row["stage_changed_at"]
                    metrics_snapshot["evidence_id"] = hashlib.sha256(
                        json.dumps([observation, metrics_snapshot], sort_keys=True, default=str).encode()
                    ).hexdigest()
                name = str(row["name"] or "").strip().lower()
                # Infer strategy type from name
                for st in ("rsi_momentum", "ema_cross", "keltner", "bollinger", "macd",
                           "funding", "williams_r", "stochastic", "supertrend", "vwap",
                           "ichimoku", "adx_trend", "aroon", "hma_cross", "parabolic_sar"):
                    if st in name.replace("-", "_"):
                        strategy_type = st
                        break

                # Get current regime for the asset
                symbol = str(row["symbol"] or "").strip().upper()
                if symbol:
                    try:
                        # Cache-only: gate rejection is a hot path and runs inside
                        # transition_stage's open write transaction. A live fetch or
                        # cache-write here would stall on SQLite write contention.
                        from forven.regime import peek_cached_regime
                        state = peek_cached_regime(symbol)
                        regime_context = state.regime if state else None
                    except Exception:
                        pass
    except Exception:
        pass

    # The fallback tester writes a lifecycle event as well. Keep the two
    # counters on the same measured observation even if the prose changes.
    if isinstance(reason_text, GateRejection):
        reason_text.evidence_id = metrics_snapshot.get("evidence_id")
    log_gate_rejection(
        strategy_id=strategy_id,
        gate=gate,
        reason_code=reason_code,
        reason_text=reason_text,
        metrics_snapshot=metrics_snapshot,
        resolved_thresholds=resolved_thresholds,
        strategy_type=strategy_type,
        regime_context=regime_context,
    )
    log.info("Gate rejection [%s/%s]: %s — %s", gate, reason_code, strategy_id, reason_text)

    # Auto-archive/recommend strategies that fail the same gate repeatedly
    if cleanup_review or gate == "paper":
        _check_repeated_failure_auto_archive(
            strategy_id, gate, reason_code, reason_text, cleanup_review=cleanup_review,
        )


_REPEATED_FAILURE_THRESHOLD = 5
# Reason codes that signal ABSENCE of evidence (tests not yet run/persisted, work in
# flight) rather than evidence of a bad edge. Exempt from the repeated-failure
# auto-archive counter — see _check_repeated_failure_auto_archive.
# The workflow drain and strike counter share the same classification. Some
# conditions (e.g. no signals on a complete data set) end the workflow as
# untestable, without becoming merit failures or being retried indefinitely.
_EVIDENCE_ABSENCE_REASON_CODES = RETRYABLE_BLOCK_REASON_CODES | {
    "insufficient_paper_evidence", "live_evidence_pending", "breadth_pending",
    "breadth_home_only", "multi_coin_live_review", "zero_trade", "insufficient_trades",
    "insufficient_evidence", "invalid_evidence", "invalid_strategy_code", "data_quality_hold",
    "dead_market", "execution_market_conflict", "no_signal", "not_found", "funding_incomplete",
    "protective_stop_missing",
    "operator_approval_required", "operator_promotion_approval_required", "holdout_review", "holdout_configuration",
    "prior_research_overlap", "prior_research_unverified", "unsupported_market",
    "workflow_owns_transition", "approval_required", "duplicate_trading_strategy", "timeout_reject",
}
_DETHRONE_APPROVAL_TYPE = "strategy_dethrone_recommendation"
_DETHRONE_MANUAL_STAGES = {"paper", "paper_trading", "live_graduated", "deployed"}


def _resolve_dethrone_target_stage(current_stage: str) -> str:
    normalized = normalize_stage(current_stage)
    if normalized in {"paper", "paper_trading"}:
        return "gauntlet"
    if normalized in {"live_graduated", "deployed"}:
        return "paper"
    return "archived"


def _queue_dethrone_recommendation(
    *,
    conn,
    strategy_id: str,
    current_stage: str,
    gate: str,
    reason_code: str,
    reason_text: str,
    failure_count: int,
) -> int | None:
    pending = conn.execute(
        """
        SELECT id FROM approvals
        WHERE approval_type = ?
          AND target_type = 'strategy'
          AND target_id = ?
          AND status = 'pending_approval'
        ORDER BY id DESC
        LIMIT 1
        """,
        (_DETHRONE_APPROVAL_TYPE, strategy_id),
    ).fetchone()
    if pending:
        return int(pending["id"])

    recommended_target_stage = _resolve_dethrone_target_stage(current_stage)
    approval_id = create_approval(
        approval_type=_DETHRONE_APPROVAL_TYPE,
        target_type="strategy",
        target_id=strategy_id,
        requested_status=recommended_target_stage,
        status="pending_approval",
        actor="policy",
        reason=(
            f"Dethrone recommendation: strategy hit repeated failures at {gate}/{reason_code} "
            f"({failure_count}x)"
        ),
        payload={
            "strategy_id": strategy_id,
            "current_stage": current_stage,
            "gate": gate,
            "reason_code": reason_code,
            "reason_text": reason_text,
            "failure_count": failure_count,
            "threshold": _REPEATED_FAILURE_THRESHOLD,
            "recommended_action": "dethrone",
            "recommended_target_stage": recommended_target_stage,
            "operator_required": True,
        },
        owner="ceo",
        conn=conn,
    )
    conn.execute(
        """
        INSERT INTO strategy_events
            (strategy_id, from_state, to_state, actor, reason, created_at)
        VALUES
            (?, ?, ?, 'policy', ?, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        """,
        (
            strategy_id,
            current_stage,
            current_stage,
            f"Dethrone recommendation queued in approvals (approval #{approval_id}) after repeated {gate}/{reason_code} failures",
        ),
    )
    return approval_id


def _clear_pending_dethrone_recommendations_for_strategy(conn, strategy_id: str, *, reason: str) -> int:
    rows = conn.execute(
        """
        SELECT id, payload FROM approvals
        WHERE approval_type = ?
          AND target_type = 'strategy'
          AND target_id = ?
          AND status = 'pending_approval'
        ORDER BY id DESC
        """,
        (_DETHRONE_APPROVAL_TYPE, strategy_id),
    ).fetchall()
    if not rows:
        return 0

    approval_ids: list[int] = []
    for row in rows:
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except Exception:
            payload = {}
        # Challenger-driven dethrones mark a superior strategy waiting for the slot;
        # the incumbent's own insufficient-evidence clear must NOT wipe them.
        if isinstance(payload, dict) and payload.get("trigger") == "superior_challenger":
            continue
        approval_ids.append(int(row["id"]))

    if not approval_ids:
        return 0

    now = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        """
        UPDATE approvals
        SET status = 'denied',
            actor = 'policy',
            decision = 'auto_cleared',
            reason = ?,
            updated_at = ?,
            decided_at = ?
        WHERE id = ?
        """,
        [(reason, now, now, approval_id) for approval_id in approval_ids],
    )
    return len(approval_ids)


def _check_repeated_failure_auto_archive(
    strategy_id: str,
    gate: str,
    reason_code: str,
    reason_text: str,
    *,
    cleanup_review: dict | None = None,
) -> None:
    """Auto-archive non-paper stages; queue dethrone recommendations for paper/live stages."""
    try:
        # Evidence-ABSENCE rejections must never accumulate toward auto-archive:
        #   * no_metrics_error — the backtest never produced metrics (db-lock, timeout,
        #     process-restart, blocked import, codegen crash); phantom recovery and the
        #     transient-retry paths own this case.
        #   * artifacts_pending / stale_validation / missing_evidence — the gauntlet
        #     tests have not been run or persisted (or need a post-optimization re-run)
        #     YET. Evolution polls the gate up to 3x per cycle, so counting these would
        #     terminally archive in-flight strategies in ~2-5 cycles before their edge
        #     was ever measured. Genuine ran-and-failed outcomes keep their quality
        #     reason codes (wfa_reject, robustness_reject, ...) and still count.
        if reason_code in _EVIDENCE_ABSENCE_REASON_CODES:
            if gate == "paper" and reason_code == "insufficient_paper_evidence":
                # Low-frequency warm-up evidence should never create archive pressure,
                # and any stale paper dethrone recommendation should be retired.
                # (L-21: keyed on the dedicated reason code, not text prefixes.)
                with get_db() as conn:
                    cleared = _clear_pending_dethrone_recommendations_for_strategy(
                        conn,
                        strategy_id,
                        reason=(
                            "Auto-cleared stale dethrone recommendation: current paper failure "
                            "is insufficient evidence"
                        ),
                    )
                    if cleared:
                        conn.execute(
                            """
                            INSERT INTO strategy_events
                                (strategy_id, from_state, to_state, actor, reason, created_at)
                            VALUES
                                (?, 'paper', 'paper', 'policy', ?, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
                            """,
                            (
                                strategy_id,
                                f"Auto-cleared {cleared} stale dethrone approval(s) while paper evidence is still insufficient",
                            ),
                        )
            return

        with get_db() as conn:
            strat_row = conn.execute(
                "SELECT stage, stage_changed_at FROM strategies WHERE id = ?", (strategy_id,)
            ).fetchone()
            if not strat_row:
                return
            current_stage = str(strat_row["stage"] or "").strip().lower()
            if current_stage in ("archived", "rejected"):
                return
            stage_changed_at = str(strat_row["stage_changed_at"] or "").strip()

            # Count how many times this strategy has failed this specific gate
            # in its current lifecycle stay. Historical failures from a prior
            # archived/recovered cycle should not instantly bury a strategy that
            # an operator intentionally sent back for reevaluation.
            # Legacy ledgers have no evidence key. Keep them readable but
            # never mix their unverified polling counts into a new decision.
            count_expr = "COUNT(*)"
            if cleanup_review is not None:
                if current_stage != gate or current_stage not in {"quick_screen", "gauntlet"}:
                    return
                count_expr = (
                    "COUNT(DISTINCT CASE WHEN json_valid(metrics_snapshot) "
                    "THEN json_extract(metrics_snapshot, '$.evidence_id') END)"
                )
            count_sql = (
                f"SELECT {count_expr} AS c FROM gate_rejections "
                "WHERE strategy_id = ? AND gate = ? AND reason_code = ?"
            )
            count_params: list[object] = [strategy_id, gate, reason_code]
            if cleanup_review is not None:
                count_sql += (
                    " AND CASE WHEN json_valid(metrics_snapshot) "
                    "THEN COALESCE(json_extract(metrics_snapshot, '$.stage_since'),'') = ? END"
                )
                count_params.append(stage_changed_at)
            if reason_code == "gate_reject":
                # Pre-1.0 rows used this catch-all for missing intervals.
                # Preserve their original audit records without charging a strike.
                count_sql += (
                    " AND COALESCE(reason_text, '') NOT LIKE 'Multi-TF sweep incomplete:%'"
                    " AND COALESCE(reason_text, '') NOT LIKE 'Gate failure: Multi-TF sweep incomplete:%'"
                )
            if stage_changed_at:
                count_sql += " AND datetime(created_at) >= datetime(?)"
                count_params.append(stage_changed_at)
            # L-21: warm-up "Insufficient paper ..." rejections are now classified
            # as reason_code='insufficient_paper_evidence' (an evidence-absence
            # code that early-returns above), so no reason_text NOT LIKE filtering
            # is needed here — the count is keyed on the genuine quality code.
            count_row = conn.execute(count_sql, tuple(count_params)).fetchone()
            failure_count = int(count_row["c"]) if count_row else 0

            if failure_count < _REPEATED_FAILURE_THRESHOLD:
                return

            if current_stage in _DETHRONE_MANUAL_STAGES:
                # Operator-owned (paper/live) strategies are frozen: do NOT auto-queue
                # a paper->gauntlet dethrone recommendation from background gate
                # re-evaluations. Legitimate demotion signals are operator action and
                # the decay_tracker paper_live_drift path (both untouched). Without
                # this, the repeated metric degradation that the param/metric lock now
                # prevents would otherwise have already filed spurious recs; this is
                # the belt-and-braces suppression at the rec source.
                from forven.brain import stage_is_param_locked

                if stage_is_param_locked(current_stage):
                    log.info(
                        "dethrone suppressed: %s at %s is operator-owned; "
                        "not auto-queuing dethrone rec after %d failures at %s/%s",
                        strategy_id, current_stage, failure_count, gate, reason_code,
                    )
                    return
                if dethrone_cooldown_active_until(strategy_id, conn=conn):
                    return
                if current_stage in {"paper", "paper_trading"}:
                    # Paper retirement belongs to the paper pool's rules
                    # (forven.paper_pool), not to an approval queue.
                    return
                approval_id = _queue_dethrone_recommendation(
                    conn=conn,
                    strategy_id=strategy_id,
                    current_stage=current_stage,
                    gate=gate,
                    reason_code=reason_code,
                    reason_text=reason_text,
                    failure_count=failure_count,
                )
                if approval_id:
                    log.warning(
                        "DETHRONE RECOMMENDATION: %s queued approval #%s after %d failures at %s/%s",
                        strategy_id,
                        approval_id,
                        failure_count,
                        gate,
                        reason_code,
                    )
                    try:
                        log_activity(
                            "warning",
                            "policy",
                            f"Dethrone recommendation queued for {strategy_id}",
                            {
                                "approval_id": approval_id,
                                "strategy_id": strategy_id,
                                "current_stage": current_stage,
                                "gate": gate,
                                "reason_code": reason_code,
                                "failure_count": failure_count,
                                "threshold": _REPEATED_FAILURE_THRESHOLD,
                            },
                        )
                    except Exception:
                        pass
                return

        # Auto-archive — through the canonical lifecycle path (M-12 2026-06-09 audit).
        # The previous raw `UPDATE strategies SET stage='archived'` bypassed every
        # transition_stage protection: the canonical guard, pending agent_task +
        # active gauntlet workflow cancellation, stage_changed_at/updated_at, the
        # post-mortem narrative, brain_decisions outcome backfill and skill-outcome
        # closure — meaning the single most common automated death path was invisible
        # to the self-improvement loop and left zombie workflows behind.
        #
        # Deliberately OUTSIDE the counting connection above: transition_stage opens
        # its own get_db() writes. (The call is reachable from inside an outer
        # transition_stage via evaluate_promotion, but that outer conn is still
        # read-only/autocommit at gate-evaluation time — see the "Keep `conn`
        # read-only" comments in brain.transition_stage — so the nested write conn
        # cannot self-deadlock.)
        #
        # New gate decisions require both the reviewed snapshot and actual
        # performance evidence. The explicit legacy ledger reconciliation
        # path retains its existing terminal cleanup behavior.
        from forven.brain import transition_stage

        transition = transition_stage(
            strategy_id,
            "archived",
            reason=(
                f"Repeated failure: {gate}/{reason_code} failed {failure_count}x "
                f"(threshold: {_REPEATED_FAILURE_THRESHOLD})"
            ),
            actor="auto_archive",
            force=cleanup_review is None,
            evidence={"cleanup_review": cleanup_review} if cleanup_review else None,
        )
        if str(transition.get("to") or "").strip().lower() == "archived":
            log.warning(
                "AUTO-ARCHIVE: %s archived after %d failures at %s/%s",
                strategy_id, failure_count, gate, reason_code,
            )
        else:
            log.warning(
                "AUTO-ARCHIVE BLOCKED: %s kept in %s after %d failures at %s/%s — %s",
                strategy_id,
                transition.get("to"),
                failure_count,
                gate,
                reason_code,
                transition.get("blocked_reason") or "transition did not reach archived",
            )
    except Exception as exc:
        log.warning("Auto-archive check failed for %s: %s", strategy_id, exc)


def _implausible_metrics_reason(metrics: dict, config: dict) -> str | None:
    """Detect impossibly-good metrics (the signature of a lookahead/data leak):
    a Sharpe at/above the plausibility ceiling (or pegged at the +/-10 backtest
    clamp) or an absurd profit factor. Checks BOTH in-sample and out-of-sample,
    because a leak makes both slices uniformly amazing (which is exactly what the
    IS/OOS-gap overfit detector cannot catch).

    Robust to missing/None metrics: a strategy with no metrics returns None and
    is handled by the surrounding "no metrics" checks. Reads the ceilings from
    the quick_screen / gauntlet sub-configs (whichever is passed via ``config``)
    falling back to the wired DEFAULT_PIPELINE_CONFIG defaults.
    """
    if not isinstance(metrics, dict) or not metrics:
        return None

    # Resolve ceilings from whichever sub-config is in play (quick_screen at the
    # quick-screen gate, gauntlet at the gauntlet gate). Default to the larger
    # gauntlet/quick_screen wired defaults if absent.
    qs_defaults = DEFAULT_PIPELINE_CONFIG["quick_screen"]
    gate_qs = config.get("quick_screen", {}) if isinstance(config, dict) else {}
    gate_g = config.get("gauntlet", {}) if isinstance(config, dict) else {}

    def _ceiling(field: str, default: float) -> float:
        # Prefer an explicit value on either sub-config; fall back to the default.
        for src in (gate_qs, gate_g):
            if isinstance(src, dict) and src.get(field) is not None:
                return _coerce_float(src.get(field), default)
        return default

    max_sharpe = _ceiling("max_plausible_sharpe", float(qs_defaults["max_plausible_sharpe"]))
    max_pf = _ceiling("max_plausible_profit_factor", float(qs_defaults["max_plausible_profit_factor"]))

    # Reuse the same IS/OOS extraction the surrounding gate code uses.
    in_sample = _unwrap_metrics_dict(metrics.get("in_sample") or metrics.get("is") or {})
    out_of_sample = _unwrap_metrics_dict(metrics.get("out_of_sample") or metrics.get("oos") or {})
    # If neither distinct slice exists, treat the top-level blob as the sole slice
    # (this is the raw single-run backtest) so a leak that only writes top-level
    # metrics is still caught.
    if not in_sample and not out_of_sample:
        in_sample = metrics

    def _sharpe(section: dict) -> float | None:
        if not isinstance(section, dict):
            return None
        return _coerce_optional_float(section.get("sharpe", section.get("sharpe_ratio")))

    def _pf(section: dict) -> float | None:
        if not isinstance(section, dict):
            return None
        return _coerce_optional_float(section.get("profit_factor", section.get("pf")))

    # +/-10 is the backtest clamp (forven.strategies.backtest._MAX_ABS_RISK_RATIO):
    # a Sharpe within 0.01 of it was silently capped, not earned -- definitely a
    # leak/bug, rejected regardless of the configurable ceiling.
    clamp = 10.0

    for label, section in (("IS", in_sample), ("OOS", out_of_sample)):
        s = _sharpe(section)
        if s is not None:
            if abs(s) >= clamp - 0.01:
                pf = _pf(section)
                pf_disp = pf if pf is not None else float("nan")
                return (
                    f"Implausible metrics ({label} Sharpe {s:.1f} pegged at the "
                    f"+/-{clamp:.0f} backtest clamp / PF {pf_disp:.1f}) -- silently "
                    f"clamped, not earned; likely lookahead/data leak; rejected"
                )
            if abs(s) >= max_sharpe:
                pf = _pf(section)
                pf_disp = pf if pf is not None else float("nan")
                return (
                    f"Implausible metrics ({label} Sharpe {s:.1f} / PF {pf_disp:.1f}) "
                    f">= plausibility ceiling (Sharpe {max_sharpe:.1f}) -- "
                    f"likely lookahead/data leak; rejected"
                )
        pf = _pf(section)
        if pf is not None and pf >= max_pf:
            s_disp = s if s is not None else float("nan")
            return (
                f"Implausible metrics ({label} Sharpe {s_disp:.1f} / PF {pf:.1f}) "
                f">= plausibility ceiling (PF {max_pf:.1f}) -- "
                f"likely lookahead/data leak; rejected"
            )

    return None


def _evaluate_quick_screen_gate(strategy_id: str, config: dict) -> tuple[bool, str]:
    """Step 1 -> Step 2 gate: cheap triage on return/dd/sharpe with S00552 guardrails.

    S00552 GUARDRAILS (Hard Gates at Gauntlet Entry):
    1. IS/OOS Sharpe Gap Limit: Reject if gap > 1.5 points
    2. Apply the configured robustness floor once a score is measured, before paper
    3. Profit Factor Floor: Require PF >= quick_screen.min_profit_factor (default 1.0)
       at BOTH IS and OOS stages
    4. Win Rate Trap Detection: Reject if WR > 60% but PF < 1.0
    """
    gate = config.get("quick_screen", {})
    _qs_defaults = DEFAULT_PIPELINE_CONFIG["quick_screen"]
    row = _load_strategy_row_for_gate(strategy_id)
    if not row:
        return False, GateRejection("Strategy not found", reason_code="no_metrics_error")

    metrics = _load_metrics_blob(row)
    if not metrics:
        return False, GateRejection(
            "No quick-screen metrics available", reason_code="no_metrics_error"
        )

    from forven.metrics_integrity import check_metrics_integrity, data_quality_hold_reason

    anomalies = check_metrics_integrity(metrics)
    if anomalies:
        return False, GateRejection(
            _implausible_metrics_reason(metrics, config) or data_quality_hold_reason(anomalies),
            reason_code="data_quality_hold",
        )

    strict = quick_screen_rule.is_strict(gate)
    count = (quick_screen_rule.largest_sample_trades(metrics) if strict
             else quick_screen_rule.whole_window_trades(metrics))
    if count is None:
        return False, GateRejection(
            "No usable quick-screen trade count. Run the screen backtest again.",
            reason_code="no_metrics_error",
        )
    if count == 0:
        return False, GateRejection(
            "Quick screen recorded zero trades. Check the strategy signals and market window.",
            reason_code="zero_trade",
        )
    if not strict:
        return _evaluate_fair_sample_quick_screen(strategy_id, metrics, gate, config)

    min_trades_floor = int(
        _coerce_float(gate.get("min_trades", _qs_defaults["min_trades"]), _qs_defaults["min_trades"])
    )
    effective_trades = int(count)
    if min_trades_floor > 0:
        record_comparison("trades", "Largest sample", effective_trades, "gte", min_trades_floor, "trades")
    if effective_trades < min_trades_floor:
        return False, GateRejection(
            f"Strict screen measured {effective_trades} trades < {min_trades_floor} minimum. "
            "A pass would be statistically meaningless at this sample size. Use a longer backtest window.",
            reason_code="insufficient_trades",
        )

    # Never infer that the flattened headline is a second independent sample.
    in_sample, out_of_sample = quick_screen_rule.explicit_slices(metrics)
    in_sample = in_sample or metrics
    has_distinct_oos = bool(out_of_sample)
    for label, section in (("in-sample", in_sample), ("out-of-sample", out_of_sample)):
        if section and metrics_trade_count(section) == 0:
            return False, GateRejection(
                f"Strict screen has no {label} trades. Use a longer backtest window.",
                reason_code="insufficient_trades",
            )

    # Strict retains its split-sample safety bar. An operator can additionally
    # require a higher inclusive in-sample floor, as in the strict preset.
    is_sharpe = quick_screen_rule.measured_number(in_sample, "sharpe", "sharpe_ratio")
    configured_min = _coerce_float(gate.get("min_is_sharpe"), _qs_defaults["min_is_sharpe"])
    hard_floor = 0.1
    higher_floor = configured_min > hard_floor
    record_comparison("is_sharpe", "In-sample Sharpe", is_sharpe, "gte" if higher_floor else "gt",
                      max(hard_floor, configured_min))
    if is_sharpe is None:
        return False, GateRejection(
            "In-sample Sharpe is unavailable. Rerun the screen backtest.", reason_code="no_metrics_error",
        )
    if is_sharpe <= hard_floor or is_sharpe < configured_min:
        rule = f"< {configured_min:g}" if higher_floor else f"<= {hard_floor:g}"
        return False, GateRejection(
            f"OVERFIT REJECT: IS Sharpe {is_sharpe:.2f} {rule} (hard gate failed)", reason_code="overfit_reject",
        )

    oos_sharpe = quick_screen_rule.measured_number(out_of_sample, "sharpe", "sharpe_ratio") if has_distinct_oos else 0.0
    if has_distinct_oos:
        record_comparison("oos_sharpe", "Out-of-sample Sharpe", oos_sharpe, "gt", -0.1)
    if oos_sharpe is None:
        return False, GateRejection(
            "Out-of-sample Sharpe is unavailable. Rerun the screen backtest.", reason_code="no_metrics_error",
        )
    if has_distinct_oos and oos_sharpe <= -0.1:
        return False, GateRejection(
            f"OVERFIT REJECT: OOS Sharpe {oos_sharpe:.2f} <= -0.1 (no OOS performance)", reason_code="overfit_reject",
        )

    # === S00552 GUARDRAIL 1: IS/OOS Sharpe Gap Limit (absolute points, not ratio) ===
    sharpe_gap = is_sharpe - oos_sharpe
    if has_distinct_oos:
        record_comparison("sharpe_gap", "Sharpe gap", sharpe_gap, "lte", 1.5)
    if has_distinct_oos and sharpe_gap > 1.5:
        return False, f"S00552 REJECT: IS/OOS Sharpe gap {sharpe_gap:.2f} exceeds 1.5 limit (gauntlet entry blocked)"
    
    robustness_reason, robustness_note = quick_screen_robustness(metrics, gate)
    if robustness_reason:
        return False, robustness_reason

    # === S00552 GUARDRAIL 3: Profit Factor Floor at BOTH IS and OOS ===
    # M-15 (2026-06-09 audit): honor the wired quick_screen.min_profit_factor
    # knob instead of a hardcoded 1.05 (the default preserves the old floor).
    min_pf_floor = _coerce_float(
        gate.get("min_profit_factor", _qs_defaults["min_profit_factor"]),
        _qs_defaults["min_profit_factor"],
    )
    is_pf = resolve_profit_factor(in_sample)
    oos_pf = resolve_profit_factor(out_of_sample) if has_distinct_oos else 0.0
    record_comparison("is_profit_factor", "In-sample profit factor", is_pf, "gte", min_pf_floor)
    if is_pf is None or oos_pf is None:
        return False, GateRejection(
            "A split profit factor is unavailable. Rerun the screen backtest.", reason_code="no_metrics_error",
        )
    if is_pf < min_pf_floor:
        return False, f"S00552 REJECT: IS Profit Factor {is_pf:.2f} below {min_pf_floor:.2f} minimum"
    if has_distinct_oos:
        record_comparison("oos_profit_factor", "Out-of-sample profit factor", oos_pf, "gte", min_pf_floor)
    if has_distinct_oos and oos_pf < min_pf_floor:
        return False, f"S00552 REJECT: OOS Profit Factor {oos_pf:.2f} below {min_pf_floor:.2f} minimum"

    # === IMPLAUSIBLE-METRICS REJECT (lookahead/data-leak guard) ===
    # quick_screen is the universal entry every strategy passes, so this is the
    # primary catch for a future-bar leak: too-good Sharpe/PF on EITHER slice.
    reason = _implausible_metrics_reason(metrics, config)
    if reason:
        return False, reason

    # === S00552 GUARDRAIL 4: Win Rate Trap Detection (WR > 60% but PF < 1.0) ===
    # WIN-RATE-UNIT-1: compute_metrics emits win_rate as a 0-1 RATIO, but legacy
    # blobs may carry it as percent points (57.0). Normalize to percent points so
    # the > 60% comparisons below fire for EITHER stored unit (values <= 1.0 are
    # scaled x100 as ratios; > 1.0 are already percent). Without this the ratio
    # form (0.79) never trips the > 60.0 guards — a silent lookahead escape hatch.
    win_rate = _to_percent_points(out_of_sample.get("win_rate", out_of_sample.get("winRate", 0.0)))
    min_pf = min(is_pf, oos_pf) if has_distinct_oos else is_pf
    if has_distinct_oos and win_rate > 60.0 and min_pf < 1.0:
        return False, f"S00552 REJECT: Win rate trap detected - WR {win_rate:.1f}% but PF {min_pf:.2f} < 1.0 (likely curve-fitted)"
    
    # Legacy: High win rate (>60%) strategies require higher standards
    if has_distinct_oos and win_rate > 60.0:
        if oos_pf <= 1.2:
            return False, f"OVERFIT REJECT: High win rate {win_rate:.1f}% requires OOS PF > 1.2, got {oos_pf:.2f}"
        if oos_sharpe <= 0:
            return False, f"OVERFIT REJECT: High win rate {win_rate:.1f}% requires positive OOS Sharpe, got {oos_sharpe:.2f}"
    
    # === ORIGINAL TRIAGE CHECKS (for backward compatibility) ===
    observed = quick_screen_rule.screen_measurements(quick_screen_rule.strict_target(metrics))
    total_return_pct = _to_percent_points(observed.total_return, always_scale=True) if observed.total_return is not None else None
    max_dd = _to_ratio(observed.drawdown) if observed.drawdown is not None else None
    sharpe = observed.sharpe

    # P1-6: Single-source defaults from DEFAULT_PIPELINE_CONFIG — no contradictory fallbacks.
    min_return = float(gate.get("min_total_return_pct", _qs_defaults["min_total_return_pct"]))
    max_dd_limit = float(gate.get("max_drawdown_pct", _qs_defaults["max_drawdown_pct"]))
    min_sharpe = float(gate.get("min_sharpe", _qs_defaults["min_sharpe"]))

    # P1-6: Log resolved thresholds in gate decisions
    log.debug(
        "Quick-screen resolved thresholds for %s: min_return=%.2f%%, max_dd=%.2f, min_sharpe=%.2f",
        strategy_id, min_return, max_dd_limit, min_sharpe,
    )

    if total_return_pct is None or max_dd is None or sharpe is None:
        record_comparison("return_pct", "Return", total_return_pct, "gte", min_return, "%")
        record_comparison("drawdown_pct", "Maximum drawdown", max_dd, "lte", max_dd_limit, "ratio")
        record_comparison("sharpe", "Sharpe", sharpe, "gte", min_sharpe)
        return False, GateRejection(observed.missing_reason() or "Rerun the screen backtest.", reason_code="no_metrics_error")

    record_comparison("return_pct", "Return", total_return_pct, "gte", min_return, "%")
    if total_return_pct < min_return:
        return False, f"Quick screen return too low: {total_return_pct:.2f}% (minimum {min_return:.2f}%)"
    record_comparison("drawdown_pct", "Maximum drawdown", max_dd, "lte", max_dd_limit, "ratio")
    if max_dd > max_dd_limit:
        return False, f"Quick screen drawdown too high: {max_dd*100:.2f}% (maximum {max_dd_limit*100:.2f}%)"
    record_comparison("sharpe", "Sharpe", sharpe, "gte", min_sharpe)
    if sharpe < min_sharpe:
        return False, f"Quick screen Sharpe too low: {sharpe:.2f} (minimum {min_sharpe:.2f})"
    
    return True, "Passed quick screen triage with S00552 guardrails" + robustness_note

def _evaluate_fair_sample_quick_screen(
    strategy_id: str, metrics: dict, gate: dict, config: dict
) -> tuple[bool, str]:
    """The quick screen under the fair-sample rule (2026-10 gate plan, phase 1).

    Judges the whole screen window (the gauntlet's quick_screen step widens it
    until it holds the trade floor): the trade floor counts both slices, return,
    Sharpe, profit factor and drawdown are read from the whole window, and the
    out-of-sample slice only has to avoid losing badly. The IS/OOS gap and ratio
    are recorded in the pass message instead of rejecting. The robustness floor,
    the implausible-metrics guard and the high-win-rate trap stay.
    """
    _qs_defaults = DEFAULT_PIPELINE_CONFIG["quick_screen"]
    trades = quick_screen_rule.whole_window_trades(metrics) or 0.0
    min_trades_floor = int(
        _coerce_float(gate.get("min_trades", _qs_defaults["min_trades"]), _qs_defaults["min_trades"])
    )
    if min_trades_floor > 0:
        record_comparison("trades", "Whole-window sample", trades, "gte", min_trades_floor, "trades")
    if min_trades_floor > 0 and trades < min_trades_floor:
        return False, GateRejection(
            f"Quick screen measured {trades:.0f} trades over the whole screen window < "
            f"{min_trades_floor} minimum. A pass would be statistically meaningless at this sample size. "
            "Check data coverage and the widest window.",
            reason_code="insufficient_trades",
        )

    robustness_reason, robustness_note = quick_screen_robustness(metrics, gate)
    if robustness_reason:
        return False, robustness_reason

    failures, missing = quick_screen_rule.fair_sample_assessment(
        metrics, gate, observe=record_comparison if pipeline_comparisons.is_capturing() else None,
    )
    if missing:
        return False, GateRejection(missing, reason_code="no_metrics_error")
    if failures:
        return False, "Quick screen reject: " + "; ".join(failures)

    reason = _implausible_metrics_reason(metrics, config)
    if reason:
        return False, reason

    whole = quick_screen_rule.whole_window(metrics)
    win_rate = _to_percent_points(whole.get("win_rate", 0.0))
    whole_pf = quick_screen_rule.profit_factor_of(whole)
    if whole_pf is not None and win_rate > 60.0 and whole_pf <= 1.2:
        return False, (
            f"OVERFIT REJECT: High win rate {win_rate:.1f}% requires whole-window PF > 1.2, "
            f"got {whole_pf:.2f}"
        )

    divergence = quick_screen_rule.recorded_divergence(metrics)
    log.debug("Quick screen (fair sample) passed for %s: %s", strategy_id, divergence)
    return True, "Passed quick screen on the whole window" + (f"; {divergence}" if divergence else "") + robustness_note


def _mc_dd_floor_reject(mc_payload: dict, mc_dd_limit: float) -> str | None:
    """Monte-Carlo 95th-percentile drawdown SAFETY FLOOR (S00552).

    Returns a reject message if the *measured* tail drawdown exceeds the limit,
    else None.

    H-2: when no dd key is present in the payload (e.g. a display-proxy
    monte_carlo blob — verdict_engine relabels a max-drawdown check as
    "monte_carlo" and carries no dd field — which is exactly what the live paper
    roster including S08808 has), this returns None rather than defaulting to a
    999 sentinel and rejecting on garbage ("DD 99900.0% exceeds 50% limit"). A
    genuine 0.0 is a real measurement and IS enforced; only true absence skips.
    """
    if not isinstance(mc_payload, dict):
        return None
    mc_max_dd = monte_carlo_tail_drawdown(mc_payload)
    if mc_max_dd is not None:
        record_comparison("mc_dd_p95", "Monte Carlo drawdown (95th percentile)", mc_max_dd, "lte", mc_dd_limit, "ratio")
    if mc_max_dd is not None and mc_max_dd > mc_dd_limit:
        return (
            f"S00552 REJECT: Monte Carlo 95th percentile DD {mc_max_dd * 100:.1f}% "
            f"exceeds {mc_dd_limit * 100:.0f}% limit"
        )
    return None


def _log_advisory_robustness_paper(strategy_id: str, verdict_payloads: dict, rob_thresholds: dict) -> None:
    """Log (don't block) the strict-live robustness checks that the lean paper gate
    no longer enforces, so the demotions stay observable."""
    try:
        notes: list[str] = []
        mc = verdict_payloads.get("monte_carlo") or verdict_payloads.get("mc")
        if isinstance(mc, dict):
            pct = mc.get("percentile_score", mc.get("robustness_pct"))
            mc_min = float(rob_thresholds.get("monte_carlo_percentile_min", 0.65))
            if pct is not None and float(pct) < mc_min:
                notes.append(f"MC percentile {float(pct):.0%}<{mc_min:.0%}")
        cost = verdict_payloads.get("cost_stress")
        if isinstance(cost, dict):
            ss = cost.get("stressed_sharpe")
            cmin = float(rob_thresholds.get("cost_stress_min_sharpe", 0.3))
            if ss is not None and float(ss) < cmin:
                notes.append(f"cost-stressed Sharpe {float(ss):.2f}<{cmin:.2f}")
        regime = verdict_payloads.get("regime_split")
        if isinstance(regime, dict):
            prof = regime.get("profitable_regime_pct", regime.get("profitable_pct"))
            rmin = float(rob_thresholds.get("regime_split_profitable_min", 0.50))
            if prof is not None and float(prof) < rmin:
                notes.append(f"regimes profitable {float(prof):.0%}<{rmin:.0%}")
        if notes:
            log.info(
                "paper gate (lean): %s would fail strict-live robustness [%s] — advisory only, "
                "enforced at paper->live",
                strategy_id, "; ".join(notes),
            )
    except Exception:
        pass


# Robustness types the paper->LIVE battery below actually JUDGES. param_jitter is
# absent on purpose: the battery has no jitter criterion, so demanding its payload
# would block on evidence nothing reads.
_LIVE_STRICT_EVIDENCE_TYPES = ("walk_forward", "monte_carlo", "cost_stress", "regime_split")


def _live_evidence_unusable(payload: object) -> bool:
    """True when a robustness payload is ABSENT for the live battery.

    Absence (missing / deleted / compacted / stale-engine-claimed artifact) or a
    non-required skip both mean "nothing was measured" — never "it passed".

    Deliberately NOT a quality judgement: a payload that exists but carries an
    ``error`` from the legitimacy validator still flows into the numeric checks
    below exactly as before. Widening this to errors would change the meaning of
    every already-persisted borderline artifact in one step; the regression being
    closed here is absence, and absence alone.
    """
    if not isinstance(payload, dict):
        return True
    if payload.get("non_required_failure"):
        return True
    return False


def _gauntlet_participation_known(strategy_id: str, row, metrics: dict) -> bool:
    """True when this strategy DEMONSTRABLY went through the robustness gauntlet.

    Deliberately independent of the verdict PAYLOADS: the whole point is to
    survive payload loss. ``_extract_gauntlet_verdict_payloads`` drops a type when
    its artifact is deleted/compacted, stamped by a stale engine, or claimed by a
    non-result row — and since the cached-stub CREATE branch was removed
    (verdict-stub-backfills-robustness-artifacts) nothing backfills it. If the
    live battery inferred participation from those same payloads, losing the
    walk_forward row would silence BOTH the WFA checks and the cost-stress
    fail-closed backstop and the strategy would graduate to REAL CAPITAL on an
    empty battery. So participation is read from evidence that outlives the
    payload: any robustness artifact row (INCLUDING soft-deleted ones), a gauntlet
    workflow, or a cached verdict blob naming a gauntlet test.

    Fails CLOSED (returns True) when the lookup itself errors: "we cannot tell"
    must demand evidence, not waive it. False is reserved for strategies with no
    trace of the gauntlet anywhere — direct/test promotions, which the empty-
    payloads reject above already handles.
    """
    try:
        with get_db() as conn:
            # NOTE: no deleted_at filter — a soft-deleted/compacted artifact still
            # proves the test RAN, which is exactly the case that must fail closed.
            artifact = conn.execute(
                """
                SELECT 1 FROM backtest_results
                WHERE strategy_id = ?
                  AND LOWER(TRIM(COALESCE(result_type, ''))) IN (
                      'walk_forward', 'monte_carlo', 'param_jitter', 'cost_stress', 'regime_split'
                  )
                LIMIT 1
                """,
                (strategy_id,),
            ).fetchone()
            if artifact:
                return True
            try:
                workflow = conn.execute(
                    "SELECT 1 FROM gauntlet_workflows WHERE strategy_id = ? LIMIT 1",
                    (strategy_id,),
                ).fetchone()
            except Exception:
                workflow = None  # gauntlet schema not initialised in this DB
            if workflow:
                return True
    except Exception as exc:
        log.warning(
            "Gauntlet-participation lookup failed for %s — demanding evidence (fail closed): %s",
            strategy_id, exc,
        )
        return True

    # A cached verdict blob naming a gauntlet test proves the suite RAN even after
    # every artifact row is gone — the canonical "artifacts vanished" case.
    blobs: list[object] = []
    if isinstance(metrics, dict):
        blobs.append(metrics.get("verdict_tests"))
    try:
        if row is not None and row["verdict"]:
            blobs.append((_parse_json_blob(row["verdict"], {}) or {}).get("tests"))
    except Exception:  # noqa: BLE001 — a row without the column is simply no evidence
        pass
    for blob in blobs:
        if not isinstance(blob, dict):
            continue
        for test_name in blob:
            if _canonicalize_gauntlet_verdict_test(test_name) in _GAUNTLET_VALIDATION_TYPES:
                return True
    return False


def _baseline_hurdle_rejection(payload: dict, gate: dict, *, stage: str) -> GateRejection | None:
    """Compare a stored walk-forward baseline with the operator's current requirements."""
    block = payload.get("baseline_hurdle")
    if not isinstance(block, dict):
        return None
    result = evaluate_baseline_hurdle(block, gate)
    if result[f"{stage}_mode"] != "enforce":
        return None
    thresholds = result["thresholds"]
    graded = result["status"] in {"pass", "fail"}
    invalid = result.get("invalid_fields") or ()
    if graded or "n_days" in invalid:
        record_comparison("oos_alpha_days", "Walk-forward days", result["n_days"] if graded else None,
                          "gte", thresholds["min_oos_days"], "days")
    if graded or "alpha_pct" in invalid:
        record_comparison("oos_alpha_pct", "Annualized excess return", result["alpha_pct"],
                          "gt", thresholds["min_alpha_pct"], "%/yr")
    if thresholds["min_alpha_t"] > 0 and (graded or "alpha_t" in invalid):
        record_comparison("oos_alpha_t", "Alpha t-statistic", result.get("alpha_t"),
                          "gte", thresholds["min_alpha_t"])
    detail = evaluated_hurdle_reason(result, stage=stage)
    if not detail:
        return None
    if result["status"] == "invalid_evidence":
        return GateRejection(detail, reason_code="missing_evidence", validation_steps=("walk_forward",))
    return GateRejection(detail, reason_code="baseline_hurdle_reject")


def measured_live_robustness_rejection(verdict_payloads: dict, config: dict) -> str | None:
    """Apply current live thresholds to observed results. Each caller checks its required evidence."""
    gate = config.get("gauntlet", {})
    rob = config.get("robustness_thresholds", {})
    wfa = verdict_payloads.get("walk_forward")
    if isinstance(wfa, dict):
        deg = wfa.get("degradation", wfa.get("sharpe_degradation"))
        if deg is not None and float(deg) > float(gate.get("wfa_max_degradation", 0.35)):
            return (
                f"Live gate: walk-forward IS->OOS degradation {float(deg):.0%} exceeds "
                f"{float(gate.get('wfa_max_degradation', 0.35)):.0%} limit"
            )
        oos_tr = wfa.get("total_oos_trades", wfa.get("oos_trades"))
        if oos_tr is not None and int(float(oos_tr)) < int(gate.get("wfa_min_oos_trades", 20)):
            return (
                f"Live gate: walk-forward OOS trades {int(float(oos_tr))} below "
                f"{int(gate.get('wfa_min_oos_trades', 20))} minimum"
            )
        oos_sh = wfa.get("avg_oos_sharpe", wfa.get("oos_sharpe"))
        if oos_sh is not None and float(oos_sh) < float(gate.get("wfa_min_oos_sharpe", 0.3)):
            return (
                f"Live gate: walk-forward OOS Sharpe {float(oos_sh):.2f} below "
                f"{float(gate.get('wfa_min_oos_sharpe', 0.3)):.2f} floor"
            )
        # Baseline hurdle (enforced at ->live by default): OOS returns must beat what
        # buy-and-hold and a zero-search trend rule made over the same days. A walk-
        # forward that predates the hurdle carries no block and is not judged here.
        hurdle_reason = _baseline_hurdle_rejection(wfa, gate, stage="live")
        if hurdle_reason:
            return hurdle_reason

    mc = verdict_payloads.get("monte_carlo") or verdict_payloads.get("mc")
    if isinstance(mc, dict):
        limit = min(float(gate.get("mc_max_dd_p95", 0.40)),
                    float((config.get("safety_floors") or {}).get("mc_max_dd_p95", 0.50)))
        tail_reason = _mc_dd_floor_reject(mc, limit)
        if tail_reason:
            return GateRejection(tail_reason, reason_code="monte_carlo_reject")
        pct = mc.get("percentile_score", mc.get("robustness_pct"))
        mc_min = float(rob.get("monte_carlo_percentile_min", 0.65))
        if pct is not None and float(pct) < mc_min:
            return f"Live gate: Monte-Carlo percentile {float(pct):.0%} below {mc_min:.0%} target"

    cost = verdict_payloads.get("cost_stress")
    # A measured failure takes precedence over a missing sibling. Passing
    # requires both survival and a real degradation measurement.
    if isinstance(cost, dict) and not _live_evidence_unusable(cost):
        ss = _first_observation(cost.get("stressed_sharpe"))
        deg_pct = _first_observation(cost.get("degradation_pct"))
        cmin = float(rob.get("cost_stress_min_sharpe", 0.3))
        max_cost_deg = float(rob.get("cost_stress_max_degradation_pct", 60.0))
        record_comparison("stressed_sharpe", "Cost-stressed Sharpe", ss,
                          "gte" if cmin > 0 else "gt", max(0.0, cmin))
        record_comparison("cost_degradation_pct", "Cost-stress degradation", deg_pct, "lte", max_cost_deg, "%")
        if ss is not None and (ss < cmin or ss <= 0.0):
            return GateRejection(
                f"Live gate: cost-stressed Sharpe {ss:.2f} must be positive and at least {cmin:.2f}",
                reason_code="sharpe_reject",
            )
        if deg_pct is not None and deg_pct > max_cost_deg:
            return GateRejection(
                f"Live gate: cost-stress degradation {deg_pct:.0f}% exceeds {max_cost_deg:.0f}%",
                reason_code="robustness_reject",
            )

    regime = verdict_payloads.get("regime_split")
    if isinstance(regime, dict):
        prof = regime.get("profitable_regime_pct", regime.get("profitable_pct"))
        rmin = float(rob.get("regime_split_profitable_min", 0.50))
        if prof is not None and float(prof) < rmin:
            return f"Live gate: only {float(prof):.0%} of regimes profitable (minimum {rmin:.0%})"

    return None


def _strict_robustness_reject(strategy_id: str, row, metrics: dict, config: dict) -> str | None:
    """Strict robustness battery for the LIVE (capital) gate.

    Re-checks the stored gauntlet payloads at full strictness — the criteria the
    lean paper gate demoted to advisory: WFA IS->OOS degradation, absolute OOS
    Sharpe, OOS trade count, Monte-Carlo percentile, cost-stress survival, and
    regime consistency. Returns a rejection reason, or None if all clear.
    Read-only and fail-closed (may run inside the gate's write txn).

    FAIL-CLOSED CONTRACT (2026-07-25): every numeric check below is presence-
    conditional (``if isinstance(<payload>, dict)``), so a MISSING payload used to
    silently skip its criterion — absence read as a pass on the one gate that starts
    real spending. The EVIDENCE-COMPLETENESS block at the end closes that: a strategy
    that demonstrably ran the gauntlet must still HAVE the payloads this battery
    judges. It runs last on purpose, so a measured failure always reports its own
    criterion and "evidence missing" is only ever the residue. Only a strategy with
    no trace of the gauntlet at all (a direct/test promotion) keeps the carve-out,
    and that case is already rejected by the empty-payloads guard above.
    """
    gate = config.get("gauntlet", {})
    try:
        verdict_payloads, _ = _extract_gauntlet_verdict_payloads(strategy_id, row, metrics)
    except Exception as exc:
        return GateRejection(f"Live gate: robustness evidence unavailable: {exc}", reason_code="missing_evidence")
    if not isinstance(verdict_payloads, dict) or not verdict_payloads:
        # Distinguish "never ran the gauntlet" from "ran it under a previous engine".
        # Both fail closed — the decision is identical — but the operator's next
        # action is not, and a strategy holding 33 artifacts told "no usable
        # gauntlet artifacts" sends them hunting for missing data that is right
        # there. The engine bump to 6 (per-print funding intervals changed cost
        # magnitudes for every non-8h perp) invalidated every pre-bump verdict at
        # once, so this is the COMMON case immediately after a re-baseline, not
        # the rare one.
        counts = {}
        engine_version = "?"
        try:
            counts = _load_gauntlet_artifact_counts(strategy_id) or {}
            # Local import: policy.py deliberately does not bind this at module
            # level (see the other call sites) — it is part of the import cycle
            # this codebase keeps at function scope.
            from forven.engine_provenance import BACKTEST_ENGINE_VERSION

            engine_version = str(BACKTEST_ENGINE_VERSION)
        except Exception:  # noqa: BLE001 — diagnostics only; the rejection stands either way
            pass
        # Positive counts only: _load_gauntlet_artifact_counts returns the full
        # key set with zeros for absent types, so a bare truthiness check on the
        # dict reports "stale evidence" for a strategy that has none at all.
        present = {k: v for k, v in counts.items() if isinstance(v, int) and v > 0}
        if present:
            summary = ", ".join(f"{k}x{v}" for k, v in sorted(present.items()))
            return GateRejection(
                f"Live gate: robustness evidence is STALE, not missing ({summary}) — the "
                f"artifacts predate backtest engine v{engine_version} and were scored "
                "under a different cost model. Re-run the gauntlet; failing closed before "
                "real capital until then.",
                # stale_engine_artifacts, NOT a new code. It is the existing taxonomy
                # entry for exactly this condition and it is already in
                # engine.RETRYABLE_BLOCK_REASON_CODES. Minting a fresh code here would
                # have drained every affected strategy to failed_gate — which
                # AUTO-ARCHIVES — so a clearer log message would have destroyed the
                # paper cohort the message was written to explain.
                reason_code="stale_engine_artifacts",
            )
        return GateRejection(
            "Live gate: robustness evidence unavailable (no gauntlet artifacts at all) — "
            "failing closed before real capital",
            reason_code="missing_evidence",
        )

    measured = measured_live_robustness_rejection(verdict_payloads, config)
    if measured:
        return measured
    cost = verdict_payloads.get("cost_stress")
    cost_unusable = (
        _live_evidence_unusable(cost)
        or _first_observation(cost.get("stressed_sharpe")) is None
        or _first_observation(cost.get("degradation_pct")) is None
    )

    # --- EVIDENCE COMPLETENESS (fail closed) ----------------------------------------
    # Nothing above rejected. That is only meaningful if the evidence was actually
    # THERE: every check above is `if isinstance(<payload>, dict)`, so a strategy whose
    # walk_forward / cost_stress artifact was deleted, compacted or claimed by a
    # stale-engine row passes this battery vacuously — and _evaluate_paper_gate is the
    # ONLY gate on paper->live_graduated, so nothing downstream re-checks it.
    #
    # walk_forward is demanded unconditionally (it is THE OOS gate; policy even
    # force-restores it into required_tests when a config drops it) and so is
    # cost_stress, including for explicit paper policies with a narrower list.
    # The live gate also requires every other configured live evidence type.
    #
    # `cost_unusable` (present but carrying no survival numbers) counts as absent, which
    # is what the pre-2026-07-25 backstop did — except that backstop keyed on
    # `isinstance(wfa, dict)`, inferring gauntlet participation from a payload that can
    # VANISH. Losing the walk_forward row therefore disarmed BOTH the WFA checks and the
    # last cost check before capital. Participation now comes from
    # _gauntlet_participation_known, which survives payload loss.
    demanded = {"walk_forward", "cost_stress"}
    demanded.update(_required_battery(gate).intersection(_LIVE_STRICT_EVIDENCE_TYPES))
    absent = sorted(
        name
        for name in demanded
        if (cost_unusable if name == "cost_stress" else _live_evidence_unusable(verdict_payloads.get(name)))
    )
    if absent and _gauntlet_participation_known(strategy_id, row, metrics):
        return GateRejection(
            "Live gate: robustness evidence could not be verified for "
            f"{', '.join(absent)} (artifact missing, empty or superseded) — failing "
            "closed before real capital; re-run the gauntlet suite",
            reason_code="missing_evidence", validation_steps=tuple(absent),
        )

    return None


# DEFAULT values for the editable config["safety_floors"] — the absolute anti-bypass
# floors clamped onto the capital-bearing gauntlet->PAPER entry gate. They bound how
# far a relaxed preset / custom config / automated caller can soften the ->paper path
# (a relaxed value is clamped to these; where lower==stricter, e.g. drawdown, the cap
# is from above). UPDATED 2026-06-24: these are NO LONGER immutable — they are the
# DEFAULTS for config["safety_floors"], which is fully operator-editable from Settings
# (set any to 0 to remove that rail). Entry to PAPER risks no real capital; the
# real-money floors are safety_floors.live_*.
_PAPER_GATE_FLOORS = {
    "min_robustness_score": 0.0,
    "mc_max_dd_p95": 0.50,  # ceiling: tail DD can never be relaxed above 50%
    "wfa_fold_pass_rate_min": 0.20,
    "param_jitter_pass_rate_min": 0.30,
    "min_trades": 3,
    # wfa-min-folds-has-no-safety-floor (2026-07-25): wfa_min_folds was the only
    # gauntlet threshold with NO floor and no clamp, so gauntlet.wfa_min_folds=1
    # let a SINGLE lucky OOS window carry a paper promotion — the fold pass-RATE
    # floor above cannot help when there is only one fold to average (1/1 = 100%).
    # Two folds is the minimum at which "consistent out of sample" means anything.
    # Editable like every other rail (set safety_floors.wfa_min_folds=0 to remove).
    "wfa_min_folds": 2,
}


def robustness_score_floor(gate: dict, floors: dict) -> float:
    """Current unweighted required-test pass threshold, in percentage points."""
    return max(float(gate.get("min_robustness_score", 50)), float(floors["min_robustness_score"]))


def _robustness_score_reason(robustness: float, gate: dict, floors: dict) -> str | None:
    """The pass-rate gate is separate from the margin-weighted ranking."""
    min_robustness = robustness_score_floor(gate, floors)
    record_comparison("robustness", "Robustness score", robustness, "gte", min_robustness, criterion="robustness_score")
    if robustness < min_robustness:
        return f"Gauntlet robustness too low: {robustness:.1f}/100 (minimum {min_robustness:.1f})"
    return None


def _wfa_thresholds(gate: dict, floors: dict) -> dict:
    """P1-9: explicit, configurable walk-forward thresholds."""
    return {
        "max_degradation": float(gate.get("wfa_max_degradation", 0.35)),
        "min_oos_trades": int(gate.get("wfa_min_oos_trades", 20)),
        "min_oos_sharpe": float(gate.get("wfa_min_oos_sharpe", 0.3)),
        # F2 floor (wfa-min-folds-has-no-safety-floor): the only gauntlet threshold
        # that used to reach the gate UNCLAMPED. See _PAPER_GATE_FLOORS.
        "min_folds": max(int(gate.get("wfa_min_folds", 2)),
                         int(floors.get("wfa_min_folds", _PAPER_GATE_FLOORS["wfa_min_folds"]))),
    }


def wfa_pass_rate_floor(thresholds: dict, floors: dict) -> float:
    """Use the same effective fold threshold during execution, scoring and promotion."""
    field = "wfa_fold_pass_rate_min"
    return max(
        _coerce_ratio_threshold(thresholds.get(field), DEFAULT_PIPELINE_CONFIG["robustness_thresholds"][field]),
        _coerce_ratio_threshold(floors.get(field), _PAPER_GATE_FLOORS[field]),
    )


def paper_walk_forward_rejection(raw_verdict: str, pass_rate: float, minimum: float) -> GateRejection | None:
    """Apply only to a completed test with enough usable periods."""
    if raw_verdict == "FAIL" and pass_rate < minimum:
        return GateRejection(
            f"The original walk-forward test failed and {pass_rate:.1%} of usable periods had positive "
            f"out-of-sample Sharpe, below the {minimum:.1%} required for paper.",
            reason_code="wfa_both_reject", validation_steps=("walk_forward",),
        )
    return None


def _wfa_consistency_reason(
    wfa_payload: dict, wfa_thresholds: dict, rob_thresholds: dict, floors: dict, *, paper: bool = False,
) -> str | None:
    """The walk-forward OOS consistency check: enough judgeable folds, enough positive.

    Research paper requires the rate when the original test failed.
    Strict paper and probation always require the rate.
    """
    if wfa_payload.get("status") == "invalid":
        return GateRejection(
            str(wfa_payload.get("error") or "Invalid walk-forward evidence. Re-run validation."),
            reason_code="missing_evidence", validation_steps=("walk_forward",),
        )
    if wfa_payload.get("insufficient_fold_evidence"):
        # Every OOS fold fell below wfa_min_fold_trades: the run judged
        # nothing (window too short for the strategy's trade rate). This is
        # ABSENCE of evidence — block with an actionable reason rather than
        # grading coin-flip folds (S05925) or emitting a merit reject. The
        # trade-frequency-aware default window (forven.wfa_window) makes the
        # re-run produce judgeable folds.
        _min_fold_trades_msg = minimum_fold_trades(rob_thresholds)
        return GateRejection(
            "S00552 BLOCK: walk-forward window insufficient — no OOS fold reached "
            f"{_min_fold_trades_msg} trades; re-run WFA on the trade-frequency-aware window",
            reason_code="wfa_window_insufficient", validation_steps=("walk_forward",),
        )
    # F4(b): the WFA fold-consistency floor fires whenever walk_forward actually
    # ran — narrowing required_tests must NOT disable a ran-but-failed safety
    # check (the membership-gating was a bypass lever).
    wfa_folds = measurement_count(wfa_payload, "folds", "n_folds")
    # Use pass_rate (numeric 0-1) for fold evaluation, NOT the boolean 'passed'
    # flag which reflects the overall verdict (may fail for non-fold reasons like
    # negative IS Sharpe average).
    wfa_pass_rate = _coerce_optional_float(wfa_payload.get("pass_rate"))
    if (wfa_folds is None or isinstance(wfa_payload.get("pass_rate"), bool)
            or wfa_pass_rate is None or not 0 <= wfa_pass_rate <= 1):
        return GateRejection(
            "Walk-forward requires a measured fold count and pass rate. Re-run validation.",
            reason_code="missing_evidence", validation_steps=("walk_forward",),
        )
    # A shortage of usable periods always holds the workflow. Only the share
    # that passed may be advisory under the research policy.
    record_comparison("wfa_folds", "Walk-forward folds", wfa_folds, "gte", wfa_thresholds["min_folds"])
    if wfa_folds < wfa_thresholds["min_folds"]:
        # Same evidence-density class as the insufficient_fold_evidence block
        # above (only N-of-min judgeable folds instead of zero): actionable
        # re-run, not a merit failure — taxonomy maps it to the counter-exempt
        # wfa_window_insufficient code.
        return GateRejection(
            f"S00552 REJECT: Walk-forward has {wfa_folds} folds, requires minimum "
            f"{wfa_thresholds['min_folds']}; re-run WFA on the trade-frequency-aware window",
            reason_code="wfa_window_insufficient", validation_steps=("walk_forward",),
        )
    min_pass_rate = wfa_pass_rate_floor(rob_thresholds, floors)
    original = wfa_payload.get("raw_verdict", "")
    record_comparison("wfa_pass_rate", "Walk-forward pass rate", wfa_pass_rate, "gte", min_pass_rate, "ratio",
                      criterion="" if paper and original == "FAIL" else "walk_forward")
    if paper and (issue := paper_walk_forward_rejection(original, wfa_pass_rate, min_pass_rate)):
        return issue
    if wfa_pass_rate < min_pass_rate:
        return f"S00552 REJECT: Walk-forward pass rate {wfa_pass_rate:.0%} below {min_pass_rate:.0%} minimum"
    return None


def probation_walk_forward_rejection(metrics: dict, payload: dict, config: dict) -> GateRejection | None:
    """A research grade and the original result must both support taking risk."""
    def pending(detail: str) -> GateRejection:
        return GateRejection(detail, reason_code="missing_evidence", validation_steps=("walk_forward",))

    observed, gap = walk_forward_measurements(metrics)
    if gap:
        return pending(gap)
    payload = {**payload, **observed}
    gate = config.get("gauntlet") or {}
    floors = config.get("safety_floors") or {}
    thresholds = config.get("robustness_thresholds") or {}
    limits = _wfa_thresholds(gate, floors)
    if payload.get("total_oos_trades", 0) < limits["min_oos_trades"]:
        return GateRejection(
            f"Walk-forward has {payload.get('total_oos_trades', 0)} out-of-sample trades. "
            f"At least {limits['min_oos_trades']} are needed.",
            reason_code="wfa_window_insufficient", validation_steps=("walk_forward",),
        )
    reason = _wfa_consistency_reason(payload, limits, thresholds, floors)
    if reason:
        if isinstance(reason, GateRejection):
            return reason
        return GateRejection(reason.removeprefix("S00552 REJECT: "), reason_code="wfa_reject")
    if "avg_is_sharpe" in metrics:
        training = _first_observation(observed.get("avg_is_sharpe", metrics["avg_is_sharpe"]))
        if training is None:
            return pending("Verify the in-sample Sharpe for the walk-forward test.")
        if training <= 0:
            return GateRejection("Walk-forward in-sample Sharpe must be positive.", reason_code="wfa_reject")

    reason = measured_live_robustness_rejection({"walk_forward": payload}, config)
    if reason:
        return reason if isinstance(reason, GateRejection) else GateRejection(reason, reason_code="wfa_reject")
    if _verdict_payload_failed(metrics) or metrics.get("robust") is False:
        return GateRejection("The original walk-forward test failed.", reason_code="wfa_reject")

    # The legacy grade checked only measured failures. When a live comparison
    # is required, a missing or short baseline must wait for usable evidence.
    block = payload.get("baseline_hurdle")
    hurdle = evaluate_baseline_hurdle(block if isinstance(block, dict) else None, gate)
    if hurdle["live_mode"] == "enforce" and hurdle["status"] != "pass":
        detail = hurdle.get("insufficient_reason") or "verify the comparison with buy-and-hold and trend"
        return pending(f"Walk-forward baseline incomplete. {detail}")
    return None


def _jitter_reason(jitter_payload: dict, rob_thresholds: dict, floors: dict) -> str | None:
    """Parameter-jitter pass-rate floor: does the edge survive parameter perturbation."""
    # Incomplete required evidence is handled before scoring the battery.
    # An incomplete optional probe has no measured merit decision.
    if jitter_payload.get("error") or jitter_payload.get("non_required_failure") or jitter_payload.get("not_applicable"):
        return None
    jitter_rate = jitter_retention_rate(jitter_payload)
    jitter_min = max(float(rob_thresholds.get("param_jitter_pass_rate_min", 0.60)), floors["param_jitter_pass_rate_min"])  # F2 floor
    record_comparison("jitter_pass_rate", "Parameter jitter pass rate", jitter_rate, "gte", jitter_min, "ratio",
                      criterion="param_jitter")
    if jitter_rate is not None and float(jitter_rate) < jitter_min:
        return (
            f"P25-4 REJECT: Parameter jitter pass rate {float(jitter_rate):.1%} "
            f"below {jitter_min:.0%} target"
        )
    return None


def holdout_gate_reason(
    strategy_id: str, *, submit: bool = False, stage: str = "paper"
) -> tuple[str, str] | None:
    """The research holdout's (message, reason_code) for the hop it guards, or None."""
    from forven.robustness.engine import holdout_gate_reason as engine_holdout_gate_reason

    return engine_holdout_gate_reason(strategy_id, submit=submit, stage=stage)


# --- Paper pool and live evidence: the database side ----------------------------
# forven.paper_pool and forven.live_evidence are leaves (no first-party imports);
# the reads and writes they need are here, next to the gates that call them.


def _paper_pool_family(row) -> str:
    """The strategy family, judged on design fields only (as the held-back test does)."""
    from forven.strategy_diversity import infer_strategy_family

    keys = set(row.keys()) if hasattr(row, "keys") else set()
    family = infer_strategy_family(
        *(row[field] if field in keys else None for field in ("type", "runtime_type", "name", "params"))
    )
    # "Other" means classification is unknown. Variants of the same type
    # still share a limit without grouping every unrelated custom strategy.
    if family == "other":
        identity = next((str(row[key]).lower().strip() for key in ("type", "runtime_type")
                         if key in keys and str(row[key] or "").strip()), None)
        if identity:
            return f"other/{identity}"
    return family


def strategy_breadth(strategy_id: str) -> dict:
    """The stored breadth test state (forven.breadth.get_breadth), or ``{"status": "none"}``."""
    try:
        # Imported by name: breadth runs backtests, so a static import here would
        # pull it into the policy import cycle (tests/test_finish_db_layering.py).
        return importlib.import_module("forven.breadth").get_breadth(strategy_id)
    except Exception as exc:  # noqa: BLE001 — unreadable breadth counts as not run
        log.debug("Breadth state unavailable for %s: %s", strategy_id, exc)
        return {"strategy_id": strategy_id, "status": "none"}


def _breadth_verdict(strategy_id: str) -> str | None:
    state = strategy_breadth(strategy_id)
    if state.get("status") != "done" or state.get("stale"):
        return None
    summary = state.get("summary") if isinstance(state.get("summary"), dict) else {}
    return summary.get("verdict")


def _paper_evidence_score(row) -> float:
    """The paper-queue rank from what the door recorded (paper_pool.evidence_score)."""
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    try:
        summary = _load_metrics_blob(row) or {}
        metrics = _paper_confirmation_metrics(row["id"], row) if "id" in keys else summary
        metrics = metrics or {}
    except Exception:  # noqa: BLE001 — an unreadable blob ranks last, never blocks
        summary = metrics = {}
    oos = confirmation_summary(metrics)
    pace, avg_trade = _backtest_pace(metrics)
    return paper_pool.evidence_score(
        row["deflated_sharpe"] if "deflated_sharpe" in keys else None,
        _resolve_robustness_points(summary) if metrics else None,
        oos.get("sharpe_ratio", oos.get("sharpe")),
        _breadth_verdict(str(row["id"])) if "id" in keys else None,
        trades_per_month=pace,
        timeframe=row["timeframe"] if "timeframe" in keys else None,
        avg_trade=avg_trade,
    )


def _backtest_pace(metrics: dict) -> tuple[float | None, float | None]:
    """(trades per month, net average trade) over the whole backtest window, None when unmeasured."""
    whole = quick_screen_rule.whole_window(metrics) if metrics else {}
    trades = _coerce_optional_float(whole.get("total_trades", whole.get("trades")))
    if trades is None or trades <= 0:
        return None, None
    months = _coerce_optional_float(whole.get("backtest_months"))
    if not months or months <= 0:
        days = quick_screen_rule.window_span_days(metrics)
        months = days / 30.44 if days else None
    pace = trades / months if months else None
    return pace, paper_evidence.net_average(metrics)[0]


def paper_admission_reason(
    strategy_id: str, config: dict | None = None, *, record: bool = True, keep_place: bool = False,
) -> str | None:
    """None when a door-passing strategy may take a paper slot now, else why it waits (paper_pool)."""
    knobs = paper_pool.settings(config if config is not None else load_pipeline_config())
    with get_db() as conn:
        return paper_pool.admission_reason(
            conn,
            strategy_id,
            knobs,
            family_of=_paper_pool_family,
            score_of=_paper_evidence_score,
            record=record,
            keep_place=keep_place,
        )


def paper_admission_version(conn: sqlite3.Connection, strategy_id: str) -> str:
    """Bind paper reviews to the effective rules, workflow inputs and visible results.

    Read through the caller's connection, including under the promotion writer.
    Stream rows into a digest so neither receipts nor memory grow with the battery.
    The promotion step itself is allowed to move from running to awaiting approval.
    """
    from forven.research_contract import research_holdout_settings
    from forven.research_holdout import HoldoutConfigurationError, protected_cutoff

    with kv_read_scope(connection=conn):
        config = _normalize_pipeline_config(kv_get("forven:pipeline_thresholds"))
        settings = _load_pipeline_settings()
        holdout = research_holdout_settings()
    # The lookup and the quarter boundary must still match under the writer.
    # Never unseal data or submit a draw while computing the review digest.
    try:
        cutoff = protected_cutoff(holdout)
    except HoldoutConfigurationError:
        cutoff = None  # The gate reports the error. The digest still binds the invalid policy.
    version = hashlib.sha256()

    def include(value: object) -> None:
        version.update(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())
        version.update(b"\0")

    include({"schema": paper_door.POLICY_VERSION, "policy": config, "readiness": {
        key: value for key, value in settings.items() if key.startswith("gate_")
    }, "holdout": holdout, "cutoff": cutoff.isoformat() if cutoff is not None else None})
    for row in conn.execute(
        """SELECT w.id, w.definition_version, w.settings_snapshot_json, s.id, s.step_key, s.status,
                  s.required, s.attempt_count, s.input_json, s.output_json, s.result_id, s.started_at, s.completed_at
           FROM gauntlet_workflows w LEFT JOIN gauntlet_steps s ON s.workflow_id=w.id
             AND s.step_key!='paper_promotion_gate'
           WHERE w.id=(SELECT id FROM gauntlet_workflows WHERE strategy_id=?
                       ORDER BY definition_version DESC, created_at DESC LIMIT 1)
           ORDER BY s.step_key""", (strategy_id,),
    ):
        include(tuple(row))
    # New visible rows (including pending reruns) can change the selection.
    for row in conn.execute(
        f"""SELECT br.result_id, br.result_type, br.metrics_json, br.config_json, br.symbol, br.timeframe,
                   br.start_date, br.end_date, br.created_at
            FROM backtest_results br WHERE br.strategy_id=? AND {VISIBLE_EVIDENCE_SQL} ORDER BY br.rowid""",
        (strategy_id,),
    ):
        include(tuple(row))
    return version.hexdigest()


def prepare_paper_rank(conn: sqlite3.Connection, strategy_id: str) -> float | None:
    """Read the score, including the just-measured DSR, before taking the writer."""
    with kv_read_scope(connection=conn):
        knobs = paper_pool.settings(kv_get("forven:pipeline_thresholds"))
        if not paper_pool.capped(knobs):
            return None
        row = paper_pool.strategy_row(conn, strategy_id)
        return _paper_evidence_score(row) if row is not None else None


def recheck_paper_admission(
    conn: sqlite3.Connection, strategy_id: str, score: float | None,
) -> GateRejection | None:
    """Recheck caps in the stage writer, retaining rank until approval checks pass.

    Read only the paper-pool block. No KV repair, evidence queries or breadth
    computation may open a second connection while holding the writer.
    """
    with kv_read_scope(connection=conn):
        knobs = paper_pool.settings(kv_get("forven:pipeline_thresholds"))
    if score is None and paper_pool.capped(knobs):
        return GateRejection(
            "Paper pool limits changed during admission. Retry to rank the current evidence.",
            reason_code="stale_validation",
        )
    reason = paper_pool.admission_reason(
        conn, strategy_id, knobs, family_of=_paper_pool_family,
        score_of=lambda _: score if score is not None else 0.0, keep_place=True,
    )
    return GateRejection(reason, reason_code="paper_queue_full") if reason else None


def paper_queue_snapshot(limit: int = 100) -> list[dict]:
    """Strategies waiting for a paper slot, best evidence first."""
    with get_db() as conn:
        return paper_pool.queue_snapshot(conn, limit)


def paper_pool_status(config: dict | None = None) -> dict:
    """Paper occupancy, limits, retirement rules and the queue head."""
    knobs = paper_pool.settings(config if config is not None else load_pipeline_config())
    with get_db() as conn:
        in_paper = paper_pool.occupied_slots(conn)
        in_probation = importlib.import_module("forven.probation")._probation_count(conn)
        queue, waiting = paper_pool.queue_head(conn, 20)
        from forven.portfolio.pool_receipts import kv

        pool = kv(conn, "forven:settings").get("live_allocator") == "pool"
    # The admission cap still uses the durable count. Do not present those
    # admissions as strategies on the legacy size ladder.
    return {**paper_pool.pool_summary(knobs, in_paper, queue, waiting=waiting),
            "in_probation": 0 if pool else in_probation, "shared_pool_active": pool,
            "admission_count": in_probation}


def strategy_container_coins(strategy_id: str, symbol: str | None = None) -> list[str] | None:
    """The frozen multi-coin list of a paper container (forven.multi_coin), or None."""
    try:
        record = kv_get(multi_coin.kv_key(strategy_id), None)
    except Exception:  # noqa: BLE001 — an unreadable record means single-coin
        return None
    if not record:
        return None
    if symbol is None:
        with kv_read_scope() as conn:
            row = conn.execute("SELECT symbol FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        symbol = str(row["symbol"] or "") if row else ""
    home = str(symbol or "").strip().upper().replace("-", "/").split("/")[0] or None
    return multi_coin.coins_from_record(record, home)


def _forward_ledger(strategy_id: str, rows: list) -> tuple[list[float], bool]:
    """Return observable exposure and whether its allocations can be verified.

    A removed basket still traded fractional legs. Count correlated closes
    together even if the operator has since selected just the home market.
    """
    from forven.evidence_quality import stop_issue

    pooled = bool(strategy_container_coins(strategy_id))
    complete = True
    legs = []
    for row in rows:
        sd = result_object(row["signal_data"]) or {}
        if stop_issue(dict(row), sd):
            complete = False
            continue
        weight = multi_coin.recorded_weight(sd, row["asset"] if "asset" in row.keys() else None)
        if weight is None:
            complete = False
            continue
        pooled = pooled or weight < 1
        value = _coerce_optional_float(row["pnl_pct"])
        if value is not None and math.isfinite(value):
            legs.append((row["closed_at"], float(value), weight))
    if pooled:
        complete = complete and all(evidence_timestamp(stamp) for stamp, _, _ in legs)
        return multi_coin.pool_by_day(legs), complete
    return [value for _, value, _ in legs], complete


def _forward_pnls(strategy_id: str, rows: list) -> list[float]:
    """Do not credit a partial ledger to a promotion."""
    values, complete = _forward_ledger(strategy_id, rows)
    return values if complete else []


def _observed_forward_rows(strategy_id: str, since: str | None) -> list[sqlite3.Row]:
    """The full equity-fraction ledger for loss controls, including off-profile exposure."""
    params: list[object] = [strategy_id, strategy_id]
    where_since = ""
    if since:
        where_since = " AND datetime(closed_at) >= datetime(?)"
        params.append(since)
    with kv_read_scope() as conn:
        return conn.execute(
            "SELECT id, asset, direction, timeframe, opened_at, closed_at, signal_data, "
            "entry_price, exit_price, fill_entry_price, fill_exit_price, "
            "COALESCE(net_pnl_pct, pnl_pct) AS pnl_pct FROM trades "
            # Match legacy NULL and empty IDs through both strategy indexes.
            # Keep the planner off the broad status index and preserve the
            # original insertion order for trades closing in the same second.
            "WHERE (strategy_id = ? OR (NULLIF(strategy_id, '') IS NULL AND strategy = ?)) "
            "AND +status = 'CLOSED' "
            "AND LOWER(COALESCE(execution_type, '')) LIKE 'paper%'"
            + _OBSERVED_PNL_FILTER
            + where_since
            + " ORDER BY datetime(closed_at), rowid",
            tuple(params),
        ).fetchall()


@dataclass(frozen=True)
class PaperForwardRecord:
    """Separate verified replay outcomes from the broader record of actual exposure."""

    matched: list[float]
    observed: list[float]
    confirmation: sqlite3.Row | None = None
    error: str | None = None
    contract: dict | None = None
    home_coin: str = ""
    home_rows: tuple[dict, ...] = ()
    unresolved_trades: bool = False

    def retirement_exposure_current(self, strategy_id: str, since: str | None) -> bool:
        """A risk estimate can include disputed losses. A merit archive needs settled fills."""
        if self.unresolved_trades:
            return False
        rows = _observed_forward_rows(strategy_id, since)
        now = datetime.now(timezone.utc)
        seen: set = set()
        probation = importlib.import_module("forven.probation")
        for row in rows:
            signal = result_object(row["signal_data"]) or {}
            opened, closed = evidence_timestamp(row["opened_at"]), evidence_timestamp(row["closed_at"])
            if (not opened or not closed or not opened <= closed <= now
                    or _coerce_optional_float(row["pnl_pct"]) is None or signal.get("close_incomplete")
                    or signal.get("funding_complete", True) is not True
                    or (signal.get("kernel_managed") and not row["timeframe"])
                    or (signal.get("validation_timeframe") and signal["validation_timeframe"] != row["timeframe"])
                    or not probation._unique_trade(dict(row), signal, seen)):
                return False
        # The backtest artifact read may have overlapped a trade correction.
        values, complete = _forward_ledger(strategy_id, rows)
        return complete and values == self.observed

    def retirement_edge(self, strategy_id: str, min_trades: int) -> dict | None:
        """Measure only a complete home sample, once enough trades justify reading the artifact."""
        if self.error or not self.contract or not min_trades or len(self.home_rows) < min_trades:
            return None
        probation = importlib.import_module("forven.probation")
        _, coverage, paper = probation._edge_measurements(strategy_id, self.contract, self.home_coin, self.home_rows)
        if coverage is None or paper["coverage"] is None or paper["trades"] < min_trades:
            return None
        return {**paper, "backtest_coverage": coverage}

    def gate_metrics(self) -> dict:
        """Credit only verified outcomes while retaining losses on the broader ledger."""
        metrics = compute_live_metrics(self.matched)
        if self.observed and self.matched != self.observed:
            full = compute_live_metrics(self.observed)
            metrics["max_drawdown_pct"] = max(metrics["max_drawdown_pct"], full["max_drawdown_pct"])
            metrics["total_return_pct"] = min(metrics["total_return_pct"], full["total_return_pct"])
        return metrics


def paper_forward_record(
    strategy_id: str, since: str | None, *, observed: list[float] | None = None,
) -> PaperForwardRecord:
    """Bind the current stay to the same replay as probation, retaining all container legs."""
    if observed is None:
        observed, complete = _forward_ledger(strategy_id, _observed_forward_rows(strategy_id, since))
        if not complete:
            return PaperForwardRecord([], observed, error="Verify paper allocation weights, close times and exit prices",
                                      unresolved_trades=True)
    if not since:
        # Historical reports explicitly ask for all paper stays.
        return PaperForwardRecord(observed, observed)
    probation = importlib.import_module("forven.probation")
    with kv_read_scope() as conn:
        row = probation._strategy_row(strategy_id)
        if row is None or probation._stage(row) not in {"paper", "paper_trading"}:
            return PaperForwardRecord(observed, observed)
        contract, error = probation._binding(row)
        if error or not contract.get("result_id"):
            # Old ledgers predate execution snapshots. A broken or stale
            # promotion must never be treated as an unbound legacy ledger.
            has_admission = conn.execute(
                """SELECT 1 FROM strategy_events WHERE strategy_id=?
                   AND LOWER(TRIM(to_state)) IN ('paper','paper_trading')
                   AND from_state IS NOT to_state LIMIT 1""", (strategy_id,),
            ).fetchone()
            if not has_admission:
                # Even after a lost event, an explicit replay ID on a fill is
                # evidence that this book used a bound confirmation.
                tagged = conn.execute(
                    """SELECT 1 FROM trades WHERE (strategy_id=:sid OR strategy=:sid)
                       AND COALESCE(NULLIF(strategy_id,''), strategy)=:sid
                       AND LOWER(execution_type) LIKE 'paper%'
                       AND CASE WHEN json_valid(signal_data) THEN
                           json_extract(signal_data, '$.validation_result_id') IS NOT NULL END LIMIT 1""",
                    {"sid": strategy_id},
                ).fetchone()
                if not tagged:
                    return PaperForwardRecord(observed, observed)
            return PaperForwardRecord([], observed, error=error or "Missing promotion backtest ID")
        if not evidence_timestamp(since) or evidence_timestamp(since) != evidence_timestamp(row["stage_changed_at"]):
            return PaperForwardRecord([], observed, error="Verify the current paper start time")
        confirmation = probation._confirmation_reference(strategy_id, contract)
        if confirmation is None:
            return PaperForwardRecord([], observed, error="Promotion backtest unavailable")
        coins = strategy_container_coins(strategy_id) or [contract.get("asset") or multi_coin.coin_key(row["symbol"])]
        rows = [trade for trade in probation._paper_rows(conn, strategy_id, None)
                if str(trade["asset"]).upper() in coins]
    sample = probation._paper_sample(rows, since, contract)
    if sample["unresolved"] or (sample["rows"] and sample["return_pct"] is None):
        return PaperForwardRecord(
            [], observed, confirmation, "Reconcile incomplete or duplicate paper trades", unresolved_trades=True,
        )
    matched = _forward_pnls(strategy_id, [
        {**trade, "pnl_pct": trade["net"]}
        for trade in sample["rows"]
    ])
    home = tuple(trade for trade in sample["rows"] if str(trade["asset"]).upper() == coins[0])
    return PaperForwardRecord(matched, observed, confirmation, contract=contract, home_coin=coins[0], home_rows=home)


def live_forward_pnls(strategy_id: str, since: str | None) -> list[float]:
    """Verified, day-pooled net returns for this paper stay, or all stays when since is None."""
    return paper_forward_record(strategy_id, since).matched


def live_pool_size(lookback_days: int, *, now: datetime | None = None) -> int:
    """Distinct strategies in paper at any point in the last ``lookback_days`` (the pool correction's K)."""
    end = now or datetime.now(timezone.utc)
    cutoff = (end - timedelta(days=int(lookback_days))).isoformat()
    ids: set[str] = set()
    with kv_read_scope() as conn:
        for row in conn.execute(
            "SELECT id FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('paper', 'paper_trading')"
        ).fetchall():
            ids.add(str(row["id"]))
        try:
            # A strategy can enter before the cutoff and leave during the
            # window. Counting only entries would drop those retired trials.
            rows = conn.execute(
                "SELECT DISTINCT strategy_id FROM strategy_events "
                "WHERE (LOWER(TRIM(from_state)) IN ('paper', 'paper_trading') "
                "OR LOWER(TRIM(to_state)) IN ('paper', 'paper_trading')) "
                "AND julianday(created_at) BETWEEN julianday(?) AND julianday(?)",
                (cutoff, end.isoformat()),
            ).fetchall()
        except Exception:  # noqa: BLE001 — an install without the events table counts current paper only
            rows = []
        ids.update(str(row["strategy_id"]) for row in rows)
    return len(ids)


def evaluate_live_evidence(
    strategy_id: str,
    config: dict | None = None,
    *,
    forward: list[float] | PaperForwardRecord | None = None,
    pool_size: int | None = None,
) -> dict:
    """The sequential evidence test (forven.live_evidence) for one paper strategy, read-only.

    Before ``live_min_paper_days`` the state stays ``collecting``; the decision the
    test would reach is kept as ``decision_if_old_enough``.
    """
    if config is None:
        config = load_pipeline_config()
    knobs = live_evidence.settings(config)
    with kv_read_scope() as conn:
        row = conn.execute(
            "SELECT stage, stage_changed_at FROM strategies WHERE id = ?", (strategy_id,)
        ).fetchone()
    if row is None:
        return {"state": live_evidence.STATE_COLLECTING, "reason": "strategy not found", "strategy_id": strategy_id}
    since = str(row["stage_changed_at"] or "").strip() or None
    if not since and normalize_stage(row["stage"]) == "paper":
        return {"state": live_evidence.STATE_COLLECTING, "reason": "Verify the paper start time", "strategy_id": strategy_id}
    record = forward if isinstance(forward, PaperForwardRecord) else paper_forward_record(
        strategy_id, since, observed=forward,
    )
    forward = record.matched
    if record.error:
        return {"state": live_evidence.STATE_COLLECTING, "reason": record.error,
                "strategy_id": strategy_id, "forward_trades": len(forward)}
    try:
        from forven.gauntlet.deflated_sharpe import load_backtest_trade_returns, trade_returns_for_row

        if record.confirmation is not None:
            backtest, backtest_info = trade_returns_for_row(record.confirmation, config)
        else:
            backtest, backtest_info = load_backtest_trade_returns(strategy_id, config)
    except Exception as exc:  # noqa: BLE001 — forward-only fallback applies to legacy ledgers
        log.warning("Backtest trade returns unavailable for %s: %s", strategy_id, exc)
        backtest, backtest_info = [], {"reason": "error"}
    if record.confirmation is not None and not backtest:
        return {"state": live_evidence.STATE_COLLECTING, "reason": "Promotion backtest trades unavailable",
                "strategy_id": strategy_id, "forward_trades": len(forward), "backtest_source": backtest_info}
    if pool_size is None:
        pool_size = live_pool_size(knobs["live_pool_lookback_days"])
    result = live_evidence.sequential_evidence(
        forward,
        backtest,
        alpha=knobs["live_sequential_alpha"],
        backtest_weight=knobs["live_backtest_weight"],
        pool_size=pool_size,
        min_trades=knobs["live_min_forward_trades"],
        correction=knobs["live_pool_correction"],
    )
    days = None
    if since:
        try:
            started = datetime.fromisoformat(since.replace("Z", "+00:00"))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            days = (datetime.now(timezone.utc) - started).days
        except ValueError:
            days = None
    result["paper_days"] = days
    result["min_paper_days"] = knobs["live_min_paper_days"]
    if result["state"] != live_evidence.STATE_COLLECTING and (days is None or days < knobs["live_min_paper_days"]):
        result["decision_if_old_enough"] = result["state"]
        result["state"] = live_evidence.STATE_COLLECTING
        result["reason"] = f"{days if days is not None else '?'}/{knobs['live_min_paper_days']} days in paper"
    result["strategy_id"] = strategy_id
    result["backtest_source"] = backtest_info
    return result


def _live_forward_minimums(config: dict) -> tuple[int, int]:
    """(minimum paper days, minimum closed forward trades) before the live gate judges.

    Sequential mode (2026-10 gate plan): live_min_paper_days / live_min_forward_trades,
    after which the sequential evidence test decides. Fixed mode: the pre-plan
    min_paper_days / min_closed_trades. Both clamped by safety_floors.live_min_closed_trades.
    """
    gate = config.get("paper_trading", {}) or {}
    defaults = DEFAULT_PIPELINE_CONFIG["paper_trading"]
    floors = config.get("safety_floors") or {}
    live_cfg = live_evidence.settings(config)
    if live_cfg["live_gate_mode"] == "sequential":
        min_days = int(live_cfg["live_min_paper_days"])
        min_trades = int(live_cfg["live_min_forward_trades"])
    else:
        min_days = math.ceil(float(gate.get("min_paper_days", defaults["min_paper_days"])))
        min_trades = int(gate.get("min_closed_trades", defaults["min_closed_trades"]))
    return min_days, max(min_trades, int(floors.get("live_min_closed_trades", 3)))


def _required_battery(gate: dict) -> set[str]:
    from forven.gauntlet.settings import required_steps

    return {paper_door.test_for_step(step) for step in required_steps(gate)}


def required_paper_tests(raw_thresholds: dict | None) -> set[str]:
    """Resolve required battery from one frozen settings snapshot, with no KV side effects."""
    return _required_battery(_normalize_pipeline_config(raw_thresholds)["gauntlet"])


def valid_paper_replay_tests(raw_thresholds: dict | None, required: set[str], tests: dict) -> bool:
    """Check the replay against the admission policy on the host, outside the writer."""
    if required != required_paper_tests(raw_thresholds):
        return False
    if "walk_forward" not in tests:
        return "walk_forward" not in required
    grade = tests["walk_forward"]
    return isinstance(grade, dict) and valid_paper_walk_forward_receipt(grade, raw_thresholds)


def valid_paper_walk_forward_receipt(test: dict, raw_thresholds: dict | None) -> bool:
    """Verify a new replay against its frozen settings before renewing paper entries."""
    original = test.get("raw_verdict")
    folds, rate = test.get("folds"), test.get("pass_rate")
    if (original not in ("PASS", "FAIL") or type(folds) is not int
            or type(rate) not in (float, int) or not 0 <= rate <= 1):
        return False
    config = _normalize_pipeline_config(raw_thresholds)
    floors = _paper_gate_floors(config)
    if folds < _wfa_thresholds(config["gauntlet"], floors)["min_folds"]:
        return False
    minimum = wfa_pass_rate_floor(config["robustness_thresholds"], floors)
    if paper_walk_forward_rejection(original, rate, minimum):
        return False
    if rate < minimum and paper_door.enforced_at_paper(config, "walk_forward"):
        return False
    # A raw pass stays a pass in the workflow. Only a raw failure can
    # have been accepted on the strength of its measured periods.
    return test.get("verdict") == "PASS" and test.get("rescued_by_fold_pass_rate") is (original == "FAIL")


def _battery_evidence_reason(verdict_payloads: dict, required_tests: set[str]) -> GateRejection | None:
    available_tests = set(verdict_payloads)
    if not available_tests:
        missing = ", ".join(sorted(required_tests))
        return GateRejection(
            f"Gauntlet missing verdict evidence for required tests: {missing}",
            reason_code="missing_evidence", validation_steps=tuple(sorted(required_tests)),
        )
    missing = sorted(required_tests.difference(available_tests))
    if missing:
        return GateRejection(
            f"Gauntlet missing required verdict tests: {', '.join(missing)}",
            reason_code="missing_evidence", validation_steps=tuple(missing),
        )
    incomplete = sorted(
        name for name in required_tests
        if not isinstance(verdict_payloads[name], dict) or not verdict_payloads[name]
        or verdict_payloads[name].get("error") or verdict_payloads[name].get("non_required_failure")
        or verdict_payloads[name].get("insufficient_fold_evidence")
    )
    if incomplete:
        return GateRejection(
            f"Required Gauntlet evidence failed validation for {', '.join(incomplete)}. Re-run the affected tests.",
            reason_code="missing_evidence", validation_steps=tuple(incomplete),
        )

    return None


def _failed_grades_reason(failing: set[str]) -> GateRejection:
    return GateRejection(
        f"Gauntlet required verdict tests failed: {', '.join(sorted(failing))}", reason_code="robustness_reject",
    )


def _current_battery_score(verdict_payloads: dict, required_tests: set[str]) -> tuple[int, float]:
    # Score only a complete battery. A cached high score cannot override a
    # failed rerun, nor can a stale low score block a new successful battery.
    passed_count = sum(not _verdict_payload_failed(verdict_payloads[name]) for name in required_tests)
    return passed_count, 100.0 * passed_count / len(required_tests)


def _paper_gate_floors(config: dict) -> dict:
    floors = dict(_PAPER_GATE_FLOORS)
    floors.update({k: v for k, v in (config.get("safety_floors") or {}).items() if k in floors})
    return floors


def _paper_door_checks_at_live(strategy_id: str, row, metrics: dict, config: dict) -> str | None:
    """Enforce at paper->live the checks the paper door may only have recorded.

    Walk-forward fold consistency, parameter-jitter pass rate and the composite
    robustness score at the same thresholds the strict paper door uses.
    Never score a subset of required tests or prefer an older cached score.
    """
    gate = config.get("gauntlet", {}) or {}
    rob = config.get("robustness_thresholds", {}) or {}
    floors = _paper_gate_floors(config)
    try:
        verdict_payloads, _ = _extract_gauntlet_verdict_payloads(strategy_id, row, metrics)
    except Exception as exc:  # noqa: BLE001 — fail closed before capital
        return GateRejection(f"Live gate: robustness evidence unavailable: {exc}", reason_code="missing_evidence")
    wfa = verdict_payloads.get("walk_forward")
    if isinstance(wfa, dict):
        reason = _wfa_consistency_reason(wfa, _wfa_thresholds(gate, floors), rob, floors)
        if reason:
            return reason if isinstance(reason, GateRejection) else f"Live gate: {reason}"
    jitter = verdict_payloads.get("param_jitter")
    if isinstance(jitter, dict):
        reason = _jitter_reason(jitter, rob, floors)
        if reason:
            return f"Live gate: {reason}"
    required = _required_battery(gate)
    incomplete = _battery_evidence_reason(verdict_payloads, required)
    if incomplete:
        return incomplete
    _, robustness = _current_battery_score(verdict_payloads, required)
    reason = _robustness_score_reason(robustness, gate, floors)
    if reason:
        return GateRejection(f"Live gate: {reason}", reason_code="robustness_reject")
    return None


def _dsr_measurement(info: object) -> float | None:
    """A DSR is a measured probability. A missing or invalid one cannot pass or fail."""
    if not isinstance(info, dict) or info.get("unavailable") or isinstance(info.get("dsr"), bool):
        return None
    value = _coerce_optional_float(info.get("dsr"))
    return value if value is not None and 0.0 <= value <= 1.0 else None


def _live_dsr_reason(
    strategy_id: str, forward_pnls: list[float], config: dict, *, confirmation_result_id: str | None = None,
    comparison: dict | None = None,
) -> str | None:
    """Deflated Sharpe on backtest PLUS forward trades (enforced while the DSR gate is on)."""
    rob = config.get("robustness_thresholds", {}) or {}
    if not bool(rob.get("deflated_sharpe_gate_enabled", False)):
        return None
    from forven.gauntlet.deflated_sharpe import compute_live_dsr

    try:
        source = {} if confirmation_result_id is None else {"confirmation_result_id": confirmation_result_id}
        info = compute_live_dsr(strategy_id, forward_pnls, pipeline_config=config, **source)
    except Exception:  # Evidence provider failure, never a merit rejection.
        info = {"reason": "computation_unavailable"}
    value = _dsr_measurement(info)
    min_dsr = float(rob.get("min_deflated_sharpe", 0.90))
    record_comparison("deflated_sharpe", "Backtest and forward Deflated Sharpe", value, "gte", min_dsr)
    if comparison is not None:
        comparison.update(current=value, required=min_dsr)
        if value is None:
            comparison["unavailable_reason"] = str(info.get("reason") or "invalid_measurement") if isinstance(info, dict) else "unavailable"
    if value is None:
        why = str(info.get("reason") or "invalid_measurement") if isinstance(info, dict) else "unavailable"
        action = {
            "insufficient_forward_returns": "wait for more closed paper trades with varying returns",
            "invalid_execution_profile_trials": "review the execution profile comparison count on the confirmed backtest",
        }.get(why, "verify the backtest trade history and re-run the backtest if needed")
        return GateRejection(
            f"DSR BLOCK: deflated-Sharpe on backtest plus forward trades could not be computed ({why}) — {action}",
            reason_code="dsr_unavailable",
        )
    if value < min_dsr:
        shown, threshold = f"{value:.2f}", f"{min_dsr:.2f}"
        if shown == threshold:
            shown, threshold = str(value), str(min_dsr)
        return GateRejection(
            f"DSR REJECT: Deflated Sharpe {shown} on backtest plus forward trades below "
            f"{threshold} target ({info.get('n_trials')} trials, "
            f"{info.get('n_obs_backtest')} backtest + {info.get('n_obs_forward')} forward trades)",
            reason_code="sharpe_reject",
        )
    return None


def paper_confirmation_issue(metrics: dict | None, config: dict) -> str | None:
    """Check only the scored confirmation. A clean result cannot authorize admission."""
    gate = config.get("gauntlet", {})
    floors = _paper_gate_floors(config)
    door = paper_door.resolve(config)
    strict_door = door["mode"] == paper_door.MODE_STRICT
    if not metrics:
        return GateRejection(
            "No usable current confirmation backtest. Verify the workflow and rerun confirmation.",
            reason_code="no_metrics_error",
        )

    _, out_of_sample = quick_screen_rule.explicit_slices(metrics)
    target_metrics = out_of_sample or _unwrap_metrics_dict(metrics)

    # === IMPLAUSIBLE-METRICS REJECT (defense-in-depth; primary catch is quick_screen) ===
    # A future-bar leak makes both IS and OOS uniformly amazing, slipping past the
    # IS/OOS-gap overfit detector — reject too-good Sharpe/PF before scoring.
    reason = _implausible_metrics_reason(metrics, config)
    if reason:
        return reason

    # These are the confirmation run's sanity checks. Read missing values as
    # evidence gaps before scoring the battery or computing a new DSR stamp.
    def unmeasured(label: str) -> GateRejection:
        return GateRejection(
            f"The confirmation backtest has no usable {label}. Verify coverage and re-run confirmation.",
            reason_code="no_metrics_error",
        )

    door_min_trades = int(gate.get("min_trades", floors["min_trades"])) if strict_door else int(door["min_trades"])
    sample_min_trades = max(1, door_min_trades, floors["min_trades"])
    sample_trades = _resolve_full_sample_trade_count(metrics)
    record_comparison("trades", "Full sample", sample_trades, "gte", sample_min_trades, "trades")
    if sample_trades is None:
        return unmeasured("trade count")
    if sample_trades < sample_min_trades:
        return GateRejection(
            f"Paper gate: {int(sample_trades)} confirmation trades < {sample_min_trades} minimum. "
            "Check coverage and test a longer window.",
            reason_code="zero_trade" if sample_trades == 0 else "insufficient_trades",
        )

    min_return = float(gate.get("min_total_return_pct", 0.0))
    total_return = _first_observation(target_metrics.get("total_return_pct"), target_metrics.get("total_return"))
    total_return_pct = _to_percent_points(total_return, always_scale=True) if total_return is not None else None
    record_comparison("return_pct", "Out-of-sample return", total_return_pct, "gte", min_return, "%")
    if total_return_pct is None or not math.isfinite(total_return_pct):
        return unmeasured("out-of-sample return")
    if total_return_pct < min_return:
        return GateRejection(
            f"Gauntlet return too low: {total_return_pct:.2f}% (minimum {min_return:.2f}%)",
            reason_code="return_reject",
        )

    max_dd_limit = float(gate.get("max_drawdown_pct", 0.30))
    drawdown = _first_observation(target_metrics.get("max_drawdown_pct"), target_metrics.get("max_drawdown"))
    max_dd = _to_ratio(drawdown) if drawdown is not None and 0 <= drawdown <= 100 else None
    record_comparison("drawdown_pct", "Out-of-sample drawdown", max_dd, "lte", max_dd_limit, "ratio")
    if max_dd is None:
        return unmeasured("out-of-sample drawdown")
    if max_dd > max_dd_limit:
        return GateRejection(
            f"Gauntlet drawdown too high: {max_dd*100:.2f}% (maximum {max_dd_limit*100:.2f}%)",
            reason_code="drawdown_reject",
        )

    if bool(gate.get("gauntlet_enforce_win_rate", False)):
        min_win_rate = float(gate.get("min_win_rate", 40.0))
        wr = _first_observation(target_metrics.get("win_rate"))
        win_rate_pct = _to_percent_points(wr) if wr is not None and 0 <= wr <= 100 else None
        record_comparison("win_rate", "Out-of-sample win rate", win_rate_pct, "gte", min_win_rate, "%")
        if win_rate_pct is None:
            return unmeasured("out-of-sample win rate")
        if win_rate_pct < min_win_rate:
            return GateRejection(
                f"Gauntlet win rate too low: {win_rate_pct:.1f}% (minimum {min_win_rate:.1f}%)",
                reason_code="win_rate_reject",
            )

    min_oos_pf = (
        float(gate.get("min_oos_profit_factor", DEFAULT_PIPELINE_CONFIG["gauntlet"]["min_oos_profit_factor"]))
        if strict_door else float(door["min_oos_profit_factor"])
    )
    raw_pf = target_metrics.get("profit_factor", target_metrics.get("pf"))
    oos_pf = None if isinstance(raw_pf, bool) else resolve_profit_factor(target_metrics)
    record_comparison("oos_profit_factor", "Out-of-sample profit factor", oos_pf, "gte", min_oos_pf)
    if oos_pf is None:
        return unmeasured("out-of-sample profit factor")
    if oos_pf < min_oos_pf:
        return GateRejection(
            f"S00552 REJECT: Gauntlet OOS Profit Factor {oos_pf:.2f} below {min_oos_pf:.2f} minimum",
            reason_code="profit_factor_reject",
        )
    if not strict_door:
        oos_sharpe = _first_observation(target_metrics.get("sharpe"), target_metrics.get("sharpe_ratio"))
        min_oos_sharpe = float(door["min_oos_sharpe"])
        record_comparison("oos_sharpe", "Out-of-sample Sharpe", oos_sharpe, "gt", min_oos_sharpe)
        if oos_sharpe is None:
            return unmeasured("out-of-sample Sharpe")
        if oos_sharpe <= min_oos_sharpe:
            return GateRejection(
                f"S00552 REJECT: Gauntlet OOS Sharpe {oos_sharpe:.2f} not above {min_oos_sharpe:.2f}",
                reason_code="sharpe_reject",
            )
    return None


def _read_paper_confirmation(strategy_id: str) -> tuple[dict | None, dict | None, str | None]:
    try:
        from forven.gauntlet.portfolio_fit import verified_paper_candidate

        with kv_read_scope() as conn:
            result = workflow_confirmation(conn, strategy_id)
            if result is None:
                return None, None, "missing_confirmation"
            row = dict(result)
            metrics = confirmation_metrics(result)
            # A corrupted contract cannot supply a rejection, even when the
            # first score is below its floor or peer comparisons are advisory.
            if metrics and verified_paper_candidate(
                conn, strategy_id, row["result_id"], paper_evidence.revision(row),
            ) is None:
                return row, None, "invalid_confirmation"
            return row, metrics, None
    except Exception:
        log.warning("Cannot load confirmation for %s", strategy_id, exc_info=True)
        return None, None, "lookup_failed"


def paper_evidence_status(strategy_id: str, config: dict) -> paper_evidence.PaperEvidence:
    """Show checks even when the gate stopped at an earlier prerequisite."""
    row, metrics, failure = _read_paper_confirmation(strategy_id)
    return paper_evidence.evaluate(strategy_id, config, row, metrics, failure=failure)


def _evaluate_gauntlet_gate(strategy_id: str, config: dict, *, dry_run: bool = False) -> tuple[bool, str]:
    """Require a current Gauntlet battery and enforce the configured paper door."""
    door = paper_door.resolve(config)
    pipeline_comparisons.recorded_at_paper(door)
    required_tests = _required_battery(config.get("gauntlet", {}))


    row = _load_strategy_row_for_gate(strategy_id)
    if not row:
        return False, "Strategy not found"

    inflight_ok, inflight_msg = _check_validation_in_flight(strategy_id, config)
    if not inflight_ok:
        return False, inflight_msg
    artifact_counts = _load_gauntlet_artifact_counts(strategy_id)
    if artifact_counts["optimization"] <= 0 and artifact_counts["walk_forward"] <= 0:
        return (
            False,
            GateRejection(
                "Gauntlet requires at least one persisted optimization or walk-forward run before promotion to paper",
                reason_code="artifacts_pending",
            ),
        )
    ordering_ok, ordering_msg = _check_artifact_ordering(strategy_id, list(required_tests) if required_tests else None)
    if not ordering_ok:
        return False, ordering_msg
    engine_ok, engine_msg = _check_engine_artifact_freshness(strategy_id, list(required_tests) if required_tests else None)
    if not engine_ok:
        return False, engine_msg

    confirmation, metrics, read_failure = _read_paper_confirmation(strategy_id)
    if read_failure or not metrics:
        # A missing workflow, unreadable store or invalid result cannot
        # authorize a strike against a different, preliminary backtest.
        code, detail = {
            "lookup_failed": ("verification_failure", "Could not read the current confirmation. Retry once the result store is ready."),
            "invalid_confirmation": ("paper_evidence_invalid", "Cannot verify the confirmation against the strategy and its data. Review the binding and rerun confirmation."),
        }.get(read_failure, ("no_metrics_error", "No usable current confirmation backtest. Verify the workflow and rerun confirmation."))
        issue = GateRejection(detail, reason_code=code)
        issue.graded_metrics = {}
        issue.paper_evidence = paper_evidence.evaluate(strategy_id, config, confirmation, metrics, failure=read_failure)
        return False, issue
    passed, reason = _grade_paper_confirmation(
        strategy_id, config, row, confirmation, metrics, door, required_tests, dry_run=dry_run,
    )
    # A correction of the same result ID after we release the readers
    # must not change the measurements saved in a rejection or queue hold.
    if not passed and not isinstance(reason, GateRejection):
        reason = GateRejection(reason, reason_code=_resolve_reason_code(reason))
    if isinstance(reason, (PaperGatePass, GateRejection)):
        reason.graded_metrics = {
            **_compact_metrics(confirmation_summary(metrics)),
            "result_id": confirmation.get("result_id"),
            "result_revision": paper_evidence.revision(confirmation),
            "workflow_id": confirmation.get("workflow_id"),
        }
    return passed, reason


def _grade_paper_confirmation(
    strategy_id: str, config: dict, row: sqlite3.Row, confirmation: dict, metrics: dict,
    door: dict, required_tests: set[str], *, dry_run: bool,
) -> tuple[bool, str]:
    gate = config.get("gauntlet", {})
    # Editable absolute floors (defaults from _PAPER_GATE_FLOORS) clamp how far a
    # relaxed preset / custom config can soften this ->paper gate.
    floors = _paper_gate_floors(config)
    # Research defaults enforce walk-forward, jitter, Monte Carlo, stress,
    # cost coverage, peer correlation and side expectancy. Only checks the
    # effective policy explicitly records may turn a failure into a warning.
    strict_door = door["mode"] == paper_door.MODE_STRICT
    recorded_tests = paper_door.recorded_tests(config)
    recorded: list[str] = []
    if issue := paper_confirmation_issue(metrics, config):
        return False, issue

    # One authoritative snapshot for scoring, thresholds and artifact readiness.
    # A second fetch could see a rerun complete between checks and mix verdicts.
    try:
        verdict_payloads, _ = _extract_gauntlet_verdict_payloads(strategy_id, row, metrics)
    except Exception:
        log.warning("Could not read current Gauntlet results for %s", strategy_id, exc_info=True)
        return False, GateRejection(
            "Gauntlet evidence is unavailable. Retry once the result store is ready.", reason_code="missing_evidence",
        )

    # P25-4: Load robustness thresholds early (needed for WFA pass-rate band below)
    rob_thresholds = config.get("robustness_thresholds", {})

    wfa_thresholds = _wfa_thresholds(gate, floors)
    wfa_payload = verdict_payloads.get("walk_forward")
    if wfa_payload:
        wfa_reason = _wfa_consistency_reason(wfa_payload, wfa_thresholds, rob_thresholds, floors, paper=True)
        if wfa_reason:
            if isinstance(wfa_reason, GateRejection) or paper_door.enforced_at_paper(config, "walk_forward"):
                return False, wfa_reason
            recorded.append(str(wfa_reason))

        # Baseline hurdle — blocks ->paper only when the operator set the paper mode
        # to enforce (default observe). Absent/insufficient measurements never block.
        hurdle_reason = _baseline_hurdle_rejection(wfa_payload, gate, stage="paper")
        if hurdle_reason:
            return False, hurdle_reason

        # PAPER GATE IS LEAN: the OOS *consistency* check above (folds + fold pass
        # rate) is the paper-stage hard gate. The absolute-Sharpe / degradation /
        # OOS-trade-count sub-checks are STRICT-LIVE criteria — they're regime traps
        # at the paper stage (testnet measures real edge anyway) and are enforced in
        # the paper->live gate via _strict_robustness_reject. Emit thresholds for
        # auditability.
        wfa_payload["_resolved_thresholds"] = wfa_thresholds
    
    # S00552: Monte Carlo MaxDD - 95th percentile DD check (configurable via gauntlet.mc_max_dd_p95)
    mc_payload = verdict_payloads.get("monte_carlo") or verdict_payloads.get("mc")
    mc_dd_limit = min(float(gate.get("mc_max_dd_p95", 0.40)), floors["mc_max_dd_p95"])  # F2 ceiling
    # Hard SAFETY FLOORS (baseline-trade count + 95th-percentile drawdown) fire whenever
    # Monte Carlo actually ran — NOT only when monte_carlo is in required_tests. A measured
    # 60% tail drawdown is a real risk signal regardless of operator config. The soft
    # percentile *calibration band* below stays gated behind required_tests.
    if mc_payload:
        mc_trades = measurement_count(mc_payload, "n_trades", "trade_count", "total_trades")
        mc_min_trades = max(
            int(gate.get("min_trades", DEFAULT_PIPELINE_CONFIG["gauntlet"]["min_trades"]) or 1)
            if strict_door
            else int(door["min_trades"]),
            floors["min_trades"],
        )  # F2 floor
        if mc_trades is not None:
            record_comparison("mc_trades", "Monte Carlo baseline", mc_trades, "gte", mc_min_trades, "trades")
        if mc_trades is not None and mc_trades < mc_min_trades:
            return False, GateRejection(
                f"S00552 REJECT: Monte Carlo baseline has {mc_trades} trades, requires minimum {mc_min_trades}",
                reason_code="insufficient_trades",
            )
        mc_dd_reject = _mc_dd_floor_reject(mc_payload, mc_dd_limit)
        if mc_dd_reject:
            return False, GateRejection(mc_dd_reject, reason_code="monte_carlo_reject")
        if not mc_payload.get("non_required_failure") and (
            mc_trades is None or monte_carlo_tail_drawdown(mc_payload) is None
        ):
            return False, GateRejection(
                "Monte Carlo needs a measured baseline trade count and 95th-percentile drawdown.",
                reason_code="missing_evidence", validation_steps=("monte_carlo",),
            )

    incomplete = _battery_evidence_reason(verdict_payloads, required_tests)
    if incomplete:
        return False, incomplete
    passed_count, robustness = _current_battery_score(verdict_payloads, required_tests)
    screen_floor = float((config.get("quick_screen") or {}).get("min_robustness_score", 0) or 0)
    if screen_floor > 0:
        record_comparison("quick_screen_robustness", "Quick-screen robustness", robustness, "gte", screen_floor)
        if robustness < screen_floor:
            return False, GateRejection(
                f"Robustness {robustness:.2f}/100 ({passed_count}/{len(required_tests)} tests passed) "
                f"below quick-screen minimum {screen_floor:g} before paper.",
                reason_code="robustness_reject",
            )
    robustness_reason = _robustness_score_reason(robustness, gate, floors)
    if robustness_reason:
        if paper_door.enforced_at_paper(config, "robustness_score"):
            return False, GateRejection(robustness_reason, reason_code="robustness_reject")
        recorded.append(robustness_reason)

    # Jitter retention is enforced by default. An explicit observe mode
    # defers a measured failure to live review.
    jitter_payload = verdict_payloads.get("param_jitter")
    if jitter_payload:  # F4(b): fire whenever param_jitter ran, regardless of required_tests
        jitter_reason = _jitter_reason(jitter_payload, rob_thresholds, floors)
        if jitter_reason:
            if paper_door.enforced_at_paper(config, "param_jitter"):
                return False, jitter_reason
            recorded.append(jitter_reason)

    # Even if the operator observes the cost-stress grade, the research
    # door blocks a measured loss under double fees and slippage.
    if not strict_door:
        cost_payload = verdict_payloads.get("cost_stress")
        if isinstance(cost_payload, dict) and not cost_payload.get("non_required_failure"):
            stressed = _coerce_optional_float(cost_payload.get("stressed_sharpe"))
            if stressed is not None:
                record_comparison("stressed_sharpe", "Cost-stressed Sharpe", stressed, "gt", 0)
            if stressed is not None and stressed <= 0:
                return False, GateRejection(
                    f"Cost stress REJECT: loses money under 2x fees and slippage "
                    f"(stressed Sharpe {stressed:.2f})",
                    reason_code="robustness_reject",
                )

    # Live calibration thresholds are separate from the individual PASS/FAIL
    # grades, enforced below for required tests unless explicitly observed.
    _log_advisory_robustness_paper(strategy_id, verdict_payloads, rob_thresholds)

    # The profile switch enables the deflated Sharpe check. The effective
    # paper door determines whether a missing or low reading blocks admission.
    dsr_enforced_here = paper_door.enforced_at_paper(config, "deflated_sharpe")
    if bool(rob_thresholds.get("deflated_sharpe_gate_enabled", False)) and not dsr_enforced_here:
        # Research door: the DSR is computed and recorded (it ranks the paper
        # queue); the paper->live gate enforces it on backtest plus forward trades.
        try:
            from forven.gauntlet.deflated_sharpe import compute_strategy_dsr

            _dsr_seen = compute_strategy_dsr(strategy_id, with_reason=True, dry_run=dry_run)
        except Exception:  # noqa: BLE001 — recorded only; absence never blocks here
            _dsr_seen = None
        _dsr_value = _dsr_measurement(_dsr_seen)
        _dsr_min = float(rob_thresholds.get("min_deflated_sharpe", 0.90))
        record_comparison("deflated_sharpe", "Deflated Sharpe", _dsr_value, "gte", _dsr_min,
                          criterion="deflated_sharpe")
        if _dsr_value is None:
            recorded.append("deflated Sharpe not computable")
        elif float(_dsr_value) < _dsr_min:
            recorded.append(f"deflated Sharpe {float(_dsr_value):.2f} below {_dsr_min:.2f}")
    if bool(rob_thresholds.get("deflated_sharpe_gate_enabled", False)) and dsr_enforced_here:
        try:
            from forven.gauntlet.deflated_sharpe import compute_strategy_dsr

            # STATUS-READONLY-1: the SECOND route into the DSR write-through, and
            # the one that survived the first pass at this. evaluate_promotion's
            # dry_run contract ("guarantees NO writes") has to hold through every
            # gate it dispatches to — _evaluate_paper_gate already took the flag,
            # this one did not, so an enabled DSR gate re-stamped
            # strategies.deflated_sharpe on a read of any unlocked gauntlet
            # strategy even after the caller asked for a dry run.
            dsr_info = compute_strategy_dsr(strategy_id, with_reason=True, dry_run=dry_run)
        except Exception:
            dsr_info = {"reason": "DSR gate unavailable"}
        dsr_val = _dsr_measurement(dsr_info)
        min_dsr = float(rob_thresholds.get("min_deflated_sharpe", 0.90))
        record_comparison("deflated_sharpe", "Deflated Sharpe", dsr_val, "gte", min_dsr)
        if dsr_val is None:
            # dsr-gate-fails-open (2026-07-25): this branch used to fall THROUGH — an
            # ENABLED gate silently passed whenever the DSR could not be computed,
            # i.e. exactly for the strategies whose evidence is thinnest (compacted
            # trades artifact, missing backtest row). That is a false green on the
            # capital-bearing ->paper gate, and it contradicted the opt-in contract
            # documented above. Block instead. The code is evidence-ABSENCE (the
            # artifact re-runs and the DSR becomes computable), so it is
            # counter-exempt and must never drive the 5-strike auto-archive.
            _dsr_why = str((dsr_info or {}).get("reason") or "unknown") if isinstance(dsr_info, dict) else "unavailable"
            if _dsr_why == "invalid_execution_profile_trials":
                return False, GateRejection(
                    "DSR BLOCK: review the execution profile comparison count on the confirmed backtest.",
                    reason_code="dsr_unavailable",
                )
            return False, GateRejection(
                "DSR BLOCK: deflated-Sharpe could not be computed "
                f"({_dsr_why}) and the DSR gate is enabled — re-run the backtest so "
                "per-trade returns are persisted, then re-evaluate",
                reason_code="dsr_unavailable",
            )
        if dsr_val < min_dsr:
            swarm_n = int(dsr_info.get("swarm_cluster_attempts") or 0)
            # "3 runs x N combos" — the deflation counts EVERY optimization run,
            # not just the newest (dsr-trials-only-latest-optimization).
            runs_n = int(dsr_info.get("n_optimization_runs") or 0)
            runs_note = f"{runs_n} optimization runs totalling " if runs_n > 1 else ""
            # The optimizer searched no parameters (or never ran): the base is the
            # configured default trial count, not a measured optimizer breadth.
            base_is_default = str(dsr_info.get("trials_source") or "").startswith("default")
            base_label = "default" if base_is_default else "optimizer"
            discarded = max(0, int(dsr_info.get("discovery_trials") or 0) - 1)
            previews = int(dsr_info.get("preview_trials") or 0)
            profiles = int(dsr_info.get("execution_profile_trials") or 0)
            if swarm_n > 0 or discarded or previews or profiles:
                multiplier = f" x {swarm_n + 1} swarm attempts in this idea-cluster" if swarm_n else ""
                research = f" + {discarded} discarded discovery comparisons" if discarded else ""
                if previews:
                    research += f" + {previews} prior preview trial{'s' if previews != 1 else ''}"
                if profiles:
                    research += f" + {profiles} alternative execution profile{'s' if profiles != 1 else ''}"
                trials_note = (
                    f"~{dsr_info.get('n_trials')} effective trials "
                    f"({runs_note}{dsr_info.get('n_trials_base')} {base_label}{multiplier}{research})"
                )
            else:
                trials_note = f"{runs_note}{dsr_info.get('n_trials')} trials"
                if base_is_default:
                    trials_note += " (default count)"
            if str(dsr_info.get("trials_source") or "").startswith("default_unsearched_optimization"):
                trials_note += (
                    "; the optimizer searched no parameters, so the default trial count "
                    "applies — declare parameter_space() to have the search measured"
                )
            from forven.gauntlet.deflated_sharpe import describe_dsr_scope

            scope_note = describe_dsr_scope(dsr_info)
            return False, GateRejection(
                f"DSR REJECT: Deflated Sharpe {dsr_val:.2f} below {min_dsr:.2f} "
                f"target (likely a selection artifact across {trials_note})"
                + (f" [{scope_note}]" if scope_note else ""),
                reason_code="sharpe_reject",
            )

    failing = {name for name in required_tests if _verdict_payload_failed(verdict_payloads[name])}
    if failing - recorded_tests:
        return False, _failed_grades_reason(failing - recorded_tests)
    recorded_failing = sorted(failing & recorded_tests)
    if recorded_failing:
        recorded.append(f"verdict FAIL recorded for {', '.join(recorded_failing)}")

    # === Promotion Readiness Gates (configurable via pipeline settings) ===
    ps = _load_pipeline_settings()
    checks = paper_evidence.evaluate(strategy_id, config, confirmation, metrics)
    if checks.blocker:
        detail, code = checks.blocker
        refusal = GateRejection(detail, reason_code=code)
        refusal.paper_evidence = checks
        return False, refusal
    warnings_list = list(checks.warnings)

    def _gate_check(enabled_key: str, required_key: str, check_fn, *args) -> tuple[bool, str] | None:
        if not ps.get(enabled_key, True):
            return None  # Skipped
        ok, detail, *_ = check_fn(*args)
        if ok:
            return None  # Passed
        if ps.get(required_key, True):
            return False, detail  # Hard block
        warnings_list.append(detail)
        return None  # Soft warning

    # Separate from the robustness policy. Coverage can be a warning even
    # when a strategy passes every required check.
    if not ps.get("gate_multi_tf_sweep_required", True):
        pipeline_comparisons.recorded_at_paper({"multi_tf_sweep": paper_door.OBSERVE})
    result = _gate_check("gate_multi_tf_sweep_enabled", "gate_multi_tf_sweep_required",
                         _check_multi_tf_backtests, strategy_id,
                         positive_int(ps.get("gate_multi_tf_min_timeframes"), 3))
    if result:
        return result

    # Real artifact rows for all required tests
    result = _gate_check("gate_require_artifact_rows_enabled", "gate_require_artifact_rows_required",
                         _check_artifact_rows_exist, strategy_id, sorted(required_tests), recorded_tests, verdict_payloads)
    if result:
        return result

    # Research holdout, LAST: in enforce mode a clean candidate (created after the
    # holdout was established) needs a PASS from its one-shot held-back test.
    # Every check above has passed, so a missing test is due now: a real
    # evaluation submits it (dry runs never do), whichever path is promoting —
    # workflow step, reconcile after validation, stuck-gauntlet sweep, direct
    # promote. Queued/running/budget-spent is evidence absence; a completed FAIL
    # is merit.
    # In the research door the held-back test runs when the strategy applies for
    # live instead (paper_door.holdout_stage), so its per-family budget is spent
    # on live candidates, not on research.
    if paper_door.holdout_at_paper(config):
        holdout = holdout_gate_reason(strategy_id, submit=not dry_run)
        if holdout:
            return False, GateRejection(holdout[0], reason_code=holdout[1])

    suffix = ""
    if warnings_list:
        suffix = f" (warnings: {'; '.join(warnings_list)})"
    if recorded:
        suffix += f" [recorded for the live gate: {'; '.join(recorded)}]"

    if strict_door:
        return True, PaperGatePass(f"Passed robustness gauntlet with S00552 guardrails{suffix}", checks)
    return True, PaperGatePass(f"Passed the research paper door with S00552 safety floors{suffix}", checks)


def _snapshot_graduation_baseline(strategy_id: str, metrics: dict, paper_pnls: list[float]):
    """P4-4: Snapshot paper metrics at graduation for later drift comparison."""
    try:
        from statistics import mean, pstdev
        snapshot = {
            "graduated_at": datetime.now(timezone.utc).isoformat(),
            "backtest_sharpe": float(metrics.get("sharpe", 0.0) or 0.0),
            "backtest_max_dd": float(metrics.get("max_drawdown_pct", 0.0) or 0.0),
            "backtest_pf": float(metrics.get("profit_factor", 0.0) or 0.0),
            "paper_trade_count": len(paper_pnls),
            "paper_avg_pnl": round(mean(paper_pnls), 6) if paper_pnls else 0.0,
            "paper_pnl_std": round(pstdev(paper_pnls), 6) if len(paper_pnls) >= 2 else 0.0,
            "paper_total_return": round(sum(paper_pnls), 6),
        }
        kv_set(f"graduation_baseline:{strategy_id}", snapshot)
        log.info("P4-4: Saved graduation baseline for %s", strategy_id)
    except Exception as exc:
        log.warning("Failed to snapshot graduation baseline for %s: %s", strategy_id, exc)


def _evaluate_paper_gate(strategy_id: str, config: dict, *, dry_run: bool = False) -> tuple[bool, str]:
    """Step 3 -> Step 4 gate: forward paper proof (duration, sample, return, drawdown).

    S00152 OVERFITTING GUARDRAILS (thresholds wired via paper_trading.* settings):
    - OOS>>IS Flag: Block if OOS Sharpe > ``max_oos_is_ratio`` x IS Sharpe
      (default 1.5 — indicates a lucky/overfit OOS window)
    - PF Threshold: Require PF >= ``min_profit_factor_live`` (default 1.5) for
      live; PF below ``pf_position_reduction_threshold`` (default 2.0) passes
      with a 50% position-size reduction
    - Extended Paper Trading: ``min_closed_trades`` (default 50) AND
      ``min_paper_days`` (default 14) — both required
    - Robustness Check: Must have positive live return in paper before promotion
    """
    gate = config.get("paper_trading", {})
    _pt_defaults = DEFAULT_PIPELINE_CONFIG["paper_trading"]
    # Editable absolute live (real-money) floors. Defaults are safe; an operator can
    # lower them from Settings (full control, no fixed backstop — loosen with care).
    _floors = config.get("safety_floors") or {}
    row = _load_strategy_row_for_gate(strategy_id)
    if not row:
        return False, "Strategy not found"

    # A robustness re-validation mid-run is pending evidence, not absence — its
    # verdict may be seconds away and would be enforced by the strict battery
    # below. Never grade the live-money gate on a partial evidence set.
    inflight_ok, inflight_msg = _check_validation_in_flight(strategy_id, config)
    if not inflight_ok:
        return False, inflight_msg

    # STRICT-LIVE robustness battery: the criteria the lean paper gate demoted to
    # advisory (WFA degradation / absolute OOS Sharpe / OOS trade count, Monte-Carlo
    # percentile, cost-stress survival, regime consistency) are ENFORCED here, before
    # capital — operationalizing "achievable paper, strict live". Wired on/off.
    if bool(gate.get("live_strict_robustness_enabled", True)):
        _strict_metrics = _load_metrics_blob(row)
        _strict_reason = _strict_robustness_reject(strategy_id, row, _strict_metrics, config)
        if _strict_reason:
            return False, _strict_reason

    # L-19 (2026-06-09 audit): this is the live-money gate — FAIL CLOSED when the
    # paper stage entry time is unknown. Previously a missing/unparseable
    # stage_changed_at silently skipped the min-duration check AND unbounded the
    # trade-evidence window to all history.
    stage_since = str(row["stage_changed_at"] or "").strip()
    live_cfg = live_evidence.settings(config)
    sequential = live_cfg["live_gate_mode"] == "sequential"
    min_days, min_trades_required = _live_forward_minimums(config)
    started = None
    if stage_since:
        try:
            started = datetime.fromisoformat(stage_since)
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
        except Exception:
            started = None
    if started is None:
        return False, GateRejection(
            "Paper stage entry time unknown (stage_changed_at missing or unparseable) — "
            "failing closed: paper duration and trade-evidence window cannot be verified",
            reason_code="insufficient_paper_evidence",
        )
    days_in_stage = (datetime.now(timezone.utc) - started).days
    if days_in_stage < min_days:
        return False, GateRejection(
            f"Insufficient paper duration: {days_in_stage}/{min_days} days",
            reason_code="insufficient_paper_evidence",
        )

    record = paper_forward_record(strategy_id, stage_since)
    if record.error:
        return False, GateRejection(record.error, reason_code="insufficient_paper_evidence")
    if record.contract:
        from forven.strategies.sizing import LIVE_PROTECTIVE_STOP_HOLD, has_live_protective_stop

        if not has_live_protective_stop(record.contract):
            return False, GateRejection(LIVE_PROTECTIVE_STOP_HOLD, reason_code="protective_stop_missing")
    pnls = record.matched
    live = record.gate_metrics()
    total_trades = int(live.get("total_trades", 0))
    total_return = float(live.get("total_return_pct", 0.0))
    max_dd = float(live.get("max_drawdown_pct", 0.0))

    # S00152: Extended Paper Trading - min trades AND min days (both required)
    # Editable absolute live floors (safe defaults; fully operator-tunable).
    min_trades = min_trades_required
    min_return = float(gate.get("min_total_return_pct", _pt_defaults["min_total_return_pct"]))
    max_dd_limit = min(
        float(gate.get("max_drawdown_pct", _pt_defaults["max_drawdown_pct"])),
        float(_floors.get("live_max_drawdown_pct", 0.25)),
    )

    if total_trades < min_trades:
        return False, GateRejection(
            f"Insufficient paper sample: {total_trades}/{min_trades} closed trades",
            reason_code="insufficient_paper_evidence",
        )

    # === S00152: Load and validate backtest metrics for overfitting guardrails ===
    # Only evaluate these once the strategy has accumulated sufficient forward paper evidence.
    metrics = (confirmation_metrics(record.confirmation) if record.confirmation is not None
               else _load_metrics_blob(row)) or {}

    # S00152: OOS>>IS Flag - Block if OOS Sharpe far exceeds IS Sharpe (overfit/
    # lucky OOS window). M-14 (2026-06-09 audit): real metrics nest Sharpe under
    # in_sample/out_of_sample — the old flat-only is_sharpe/oos_sharpe read made
    # this check dead code. M-15: ratio limit wired via paper_trading.max_oos_is_ratio.
    is_sharpe, oos_sharpe = _extract_is_oos_sharpe(metrics)
    max_oos_is_ratio = _coerce_float(
        gate.get("max_oos_is_ratio", _pt_defaults["max_oos_is_ratio"]),
        _pt_defaults["max_oos_is_ratio"],
    )
    if is_sharpe > 0 and oos_sharpe > 0:
        oos_is_ratio = oos_sharpe / is_sharpe
        if oos_is_ratio > max_oos_is_ratio:
            return False, (
                f"S00152 REJECT: OVERFITTING RISK - OOS Sharpe {oos_sharpe:.2f} > "
                f"{max_oos_is_ratio:.2f}x IS Sharpe {is_sharpe:.2f} (ratio: {oos_is_ratio:.2f})"
            )

    # S00152: PF Threshold — M-15 (2026-06-09 audit): floors wired via
    # paper_trading.min_profit_factor_live (hard floor, default 1.5) and
    # paper_trading.pf_position_reduction_threshold (below it -> 50% sizing,
    # default 2.0). Defaults preserve the previously-hardcoded live-money values.
    min_pf_live = _coerce_float(
        gate.get("min_profit_factor_live", _pt_defaults["min_profit_factor_live"]),
        _pt_defaults["min_profit_factor_live"],
    )
    pf_reduction_below = _coerce_float(
        gate.get("pf_position_reduction_threshold", _pt_defaults["pf_position_reduction_threshold"]),
        _pt_defaults["pf_position_reduction_threshold"],
    )
    # A measured OOS zero is a losing result. A missing measurement needs
    # evidence, and only an unsplit legacy run may use its headline alone.
    oos_section = _metrics_section(metrics, "out_of_sample", "oos")
    if "oos_profit_factor" in metrics:
        oos_section = {**oos_section, "profit_factor": metrics["oos_profit_factor"]}
    eval_pf = resolve_profit_factor(oos_section or metrics)
    if eval_pf is None:
        return False, GateRejection("Backtest Profit Factor not measured", reason_code="missing_evidence")

    pf_position_reduction = False
    if eval_pf < min_pf_live:
        return False, (
            f"S00152 REJECT: Profit Factor {eval_pf:.2f} below "
            f"{min_pf_live:.2f} minimum for live deployment"
        )
    if eval_pf < pf_reduction_below:
        pf_position_reduction = True
    
    # S00152: Robustness Check - Must have positive live return in paper before promotion
    if total_return <= 0:
        return False, f"S00152 REJECT: Paper return not positive: {total_return:.2f}% (must be > 0 for promotion)"
    
    if total_return <= min_return:
        return False, f"Paper return not positive enough: {total_return:.2f}% (minimum {min_return:.2f}%)"
    if max_dd >= max_dd_limit:
        return False, f"Paper drawdown too high: {max_dd*100:.2f}% (maximum {max_dd_limit*100:.2f}%)"

    # Launch hardening (define "winning"): the PF floor above proves HISTORICAL
    # edge; the live-money gate must ALSO require the FORWARD paper trades
    # themselves to show real edge — not merely a non-negative return.
    # compute_live_metrics() already derived these from the paper PnLs. Each
    # floor is opt-out via 0 (so "achievable paper" deployments can disable it).
    paper_sharpe = float(live.get("sharpe", 0.0) or 0.0)
    paper_pf = float(live.get("profit_factor", 0.0) or 0.0)
    min_paper_sharpe = _coerce_float(
        gate.get("min_paper_sharpe", _pt_defaults.get("min_paper_sharpe", 0.0)),
        _pt_defaults.get("min_paper_sharpe", 0.0),
    )
    min_paper_pf = _coerce_float(
        gate.get("min_profit_factor_paper", _pt_defaults.get("min_profit_factor_paper", 0.0)),
        _pt_defaults.get("min_profit_factor_paper", 0.0),
    )
    # The forward Sharpe is a t-stat (mean/stdev * sqrt(n)) and is only
    # meaningful when the paper PnLs actually disperse. compute_live_metrics()
    # returns 0.0 for a degenerate zero-variance series (every trade identical),
    # which would otherwise falsely fail a deterministically-positive strategy —
    # so the significance floor is skipped when there is no dispersion (the PF
    # floor below still binds). Real paper data always disperses.
    has_return_dispersion = len(pnls) > 1 and pstdev(pnls) > 1e-12
    if not sequential:
        if min_paper_sharpe > 0 and has_return_dispersion and paper_sharpe < min_paper_sharpe:
            return False, (
                f"S00152 REJECT: forward paper Sharpe {paper_sharpe:.2f} below "
                f"{min_paper_sharpe:.2f} minimum (no demonstrated forward edge)"
            )
        if min_paper_pf > 0 and paper_pf < min_paper_pf:
            return False, (
                f"S00152 REJECT: forward paper profit factor {paper_pf:.2f} below "
                f"{min_paper_pf:.2f} minimum (no demonstrated forward edge)"
            )

    # 2026-10 gate plan: the checks the research paper door only RECORDS are
    # enforced here, at today's bars (walk-forward fold consistency, parameter
    # jitter, composite robustness score; MC percentile, cost stress and regime
    # split are in the strict battery above), then the deflated Sharpe on
    # backtest plus forward trades and the sequential evidence test. Under the
    # Strict paper door those checks (and the DSR) already blocked paper entry,
    # so the live gate is exactly the pre-plan one there.
    if not paper_door.is_strict(config):
        moved_reason = _paper_door_checks_at_live(strategy_id, row, metrics, config)
        if moved_reason:
            return False, moved_reason
        dsr_reason = _live_dsr_reason(
            strategy_id, pnls, config,
            confirmation_result_id=record.confirmation["result_id"] if record.confirmation is not None else None,
        )
        if dsr_reason:
            return False, dsr_reason
    if sequential:
        evidence = evaluate_live_evidence(strategy_id, config, forward=record)
        state = evidence.get("state")
        if state == live_evidence.STATE_FAIL:
            return False, GateRejection(
                f"Live evidence FAIL: {evidence.get('reason')}", reason_code="live_evidence_fail"
            )
        if state != live_evidence.STATE_GO:
            return False, GateRejection(
                f"Live evidence pending: {evidence.get('reason')}", reason_code="live_evidence_pending"
            )
        # The breadth test is required for live (2026-10 gate plan): the rule
        # must not be fitted to its home coin. A missing or stale result is
        # started here and holds the strategy in paper until it finishes.
        if live_evidence.settings(config)["live_require_breadth"]:
            breadth_state = strategy_breadth(strategy_id)
            breadth_block = live_evidence.breadth_reason(breadth_state)
            if breadth_block:
                if not dry_run and breadth_state.get("status") != "running" and "pending" in breadth_block:
                    try:
                        importlib.import_module("forven.breadth").start_breadth(
                            strategy_id, refresh=bool(breadth_state.get("stale"))
                        )
                    except Exception as exc:  # noqa: BLE001 — retried on the next gate pass
                        log.warning("Could not start the breadth test for %s: %s", strategy_id, exc)
                code = "breadth_home_only" if "home_only" in breadth_block else "breadth_pending"
                return False, GateRejection(breadth_block, reason_code=code)

    # Multi-coin containers trade in paper only (forven.multi_coin): the live
    # order path is single-coin until it is reviewed for several coins per
    # strategy. The record is judged above; going live waits for that review.
    container_coins = strategy_container_coins(strategy_id)
    if container_coins:
        return False, GateRejection(
            f"Multi-coin live review pending: this strategy trades {len(container_coins)} coins "
            f"({', '.join(container_coins)}) in paper; the live order path supports one coin "
            "per strategy until it is reviewed for several (docs/multi-coin-live-followup.md)",
            reason_code="multi_coin_live_review",
        )

    # === Paper-to-Live Optimization Gates ===
    ps = _load_pipeline_settings()

    for enabled_key, required_key, check_fn in [
        ("paper_live_gate_optimization_enabled", "paper_live_gate_optimization_required",
         _check_optimization_exists),
        ("paper_live_gate_params_applied_enabled", "paper_live_gate_params_applied_required",
         _check_params_applied),
        ("paper_live_gate_confirmation_backtest_enabled", "paper_live_gate_confirmation_backtest_required",
         _check_confirmation_backtest),
    ]:
        if not ps.get(enabled_key, True):
            continue
        ok, detail, *_ = check_fn(strategy_id)
        if not ok and ps.get(required_key, True):
            return False, detail

    # The one-shot held-back test, LAST: every other live check passed, so the
    # family's test budget is spent only on a genuine live candidate. (The Strict
    # paper door runs it at the paper hop instead; it has already passed there.)
    if not paper_door.holdout_at_paper(config):
        holdout = holdout_gate_reason(strategy_id, submit=not dry_run, stage="live")
        if holdout:
            return False, GateRejection(holdout[0], reason_code=holdout[1])

    allocation_cap = _resolve_live_allocation_pct(days_in_stage, config, strategy_id=strategy_id)

    # P4-4: Snapshot paper metrics at graduation for drift comparison
    if not dry_run:
        _snapshot_graduation_baseline(strategy_id, metrics, pnls)

    # S00152: Apply PF-based position reduction if applicable
    if pf_position_reduction:
        allocation_cap = allocation_cap * 0.5
        return True, f"Passed paper gate with S00152 PF warning (50% size reduction, live cap: {allocation_cap:.0f}%)"

    return True, f"Passed paper forward-proof gate (live graduated cap: {allocation_cap:.0f}% allocation)"


def compute_live_metrics(pnls: list[float]) -> dict:
    """Shared utility to compute performance metrics from a PnL list."""
    total_trades = len(pnls)
    if total_trades <= 0:
        return {
            "total_trades": 0,
            "total_return_pct": 0.0,
            "profit_factor": 0.0,
            "max_drawdown_pct": 0.0,
            "win_rate": 0.0,
            "sharpe": 0.0,
        }

    gross_profit = sum(p for p in pnls if p > 0)
    gross_loss = abs(sum(p for p in pnls if p < 0))
    if gross_loss <= 1e-12:
        profit_factor = 999.0 if gross_profit > 0 else 0.0
    else:
        profit_factor = gross_profit / gross_loss

    wins = sum(1 for p in pnls if p > 0)
    win_rate = wins / total_trades

    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0
    for pnl in pnls:
        equity *= max(0.0, 1.0 + pnl)
        if equity > peak:
            peak = equity
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak)

    sharpe = 0.0
    if total_trades > 1:
        stdev = pstdev(pnls)
        if stdev > 1e-12:
            sharpe = (mean(pnls) / stdev) * math.sqrt(total_trades)

    return {
        "total_trades": total_trades,
        "total_return_pct": (equity - 1.0) * 100.0,
        "profit_factor": float(profit_factor),
        "max_drawdown_pct": float(max_drawdown),
        "win_rate": float(win_rate),
        "sharpe": float(sharpe),
    }
