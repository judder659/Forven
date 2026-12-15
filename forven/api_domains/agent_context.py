"""Read-only research instructions shared by the CLI, MCP and REST clients."""

import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


def strategy_generation_context() -> dict[str, Any]:
    """Machine-readable context for IDE agents — everything needed to generate and test strategies."""
    from forven.api_domains import data as data_domain
    from forven.strategies.certification import EXECUTION_CERTIFIED_FAMILIES
    from forven.strategies.params import _FAMILY_ALLOWED_PARAMS, _COMMON_ALLOWED_PARAMS

    template_path = Path(__file__).parent.parent / "strategies" / "STRATEGY_TEMPLATE.md"
    template_content = ""
    try:
        template_content = template_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        log.warning("Cannot read the installed strategy template: %s", exc)
    issues = {}
    if not template_content.strip():
        issues["template_error"] = "The strategy template is unavailable. Check the installed package and retry."

    custom_dir = Path(__file__).parent.parent / "strategies" / "custom"
    existing_files = []
    try:
        existing_files = sorted(f.name for f in custom_dir.glob("*.py") if f.name != "__init__.py")
    except OSError as exc:
        log.warning("Cannot read the custom strategy directory: %s", exc)
        issues["workspace_error"] = "Check access to the custom strategy directory before saving a new module."

    # Get available datasets
    datasets_stub = []
    try:
        from forven.dataeng.dead_markets import drop_dead_datasets

        # Dead markets (delisted or renamed coins) are left out of the agents' choices.
        datasets_stub = drop_dead_datasets(data_domain.get_datasets_stub(remote_skip=True))
    except Exception as exc:
        log.warning("Cannot load the strategy dataset catalog: %s", exc)
        issues["datasets_error"] = "The dataset catalog is unavailable. Check Data and Diagnostics, then retry."

    return {
        **issues,
        "role": "strategy_generation_agent",
        "description": (
            "Design testable strategies with BaseStrategy. Check data availability, evaluate the registered "
            "candidate once and report the result, including failed criteria or missing evidence."
        ),
        "workspace": os.getcwd(),
        "strategy_template": template_content,
        "file_location": str(custom_dir),
        "existing_custom_strategies": existing_files,
        "prebuilt_families": sorted(EXECUTION_CERTIFIED_FAMILIES),
        "family_restriction": None,
        "creative_freedom": (
            "Choose a unique snake_case TYPE_NAME for your custom strategy. Check registered and built-in "
            "families before saving the module."
        ),
        "canonical_params": {
            "_common": sorted(_COMMON_ALLOWED_PARAMS),
            **{family: sorted(params) for family, params in _FAMILY_ALLOWED_PARAMS.items()
               if family in EXECUTION_CERTIFIED_FAMILIES},
        },
        "param_naming_rules": (
            "You have full freedom to use any parameter names your strategy needs. "
            "Composite strategies mixing indicators from multiple families are encouraged. "
            "For pre-built families, using canonical_params names enables automatic alias "
            "resolution and chart overlays. Extra params beyond the canonical list are accepted. "
            "Only rule-blob params (entry_conditions, exit_conditions, filters, indicators) "
            "and invalid value ranges (e.g., oversold > overbought) will block execution."
        ),
        "available_datasets": datasets_stub,
        "api_endpoints": {
            "intake_register_file": {
                "method": "POST",
                "path": "/api/strategies/intake/register-file",
                "description": "Preferred for agents: register ONE strategy file. Body: {\"file_path\": \"<absolute path to .py>\"}. Returns strategy_id + stage.",
            },
            "intake_scan": {
                "method": "POST",
                "path": "/api/strategies/intake/scan",
                "description": "Operator-driven bulk scan of custom/. Defaults to dry-run; pass {\"do_register\": true} to also create DB containers for every new file.",
            },
            "intake_recent": {"method": "GET", "path": "/api/strategies/intake/recent", "description": "Recently ingested strategies"},
            "backtest_run": {"method": "POST", "path": "/api/backtesting/run", "description": "Submit a backtest run"},
            "backtest_submit": {"method": "POST", "path": "/api/backtests", "description": "Submit single backtest"},
            "optimization": {"method": "POST", "path": "/api/optimizations", "description": "Submit parameter optimization"},
            "results": {"method": "GET", "path": "/api/results", "description": "Get backtest results (query: ?strategy={id})"},
            "runs": {"method": "GET", "path": "/api/backtesting/runs", "description": "Recent backtesting runs"},
            "strategies": {"method": "GET", "path": "/api/strategies", "description": "List all strategies"},
            "bootstrap": {"method": "GET", "path": "/api/backtesting/bootstrap", "description": "Datasets, capabilities, prompt packs"},
            "quant_skills": {"method": "GET", "path": "/api/quant-skills", "description": "Curated quant insights — check before writing strategies. Params: regime, skill_type, min_confidence, limit"},
            "session_create": {"method": "POST", "path": "/api/ai-dropzone/sessions", "description": "Open a session to group your work. Body: {label, actor, objective}. Returns session id (ADZ-####)."},
            "session_list": {"method": "GET", "path": "/api/ai-dropzone/sessions", "description": "List recent sessions with strategy counts"},
            "session_detail": {"method": "GET", "path": "/api/ai-dropzone/sessions/{id}", "description": "Session detail: tagged strategies and recent runs"},
            "session_close": {"method": "POST", "path": "/api/ai-dropzone/sessions/{id}/close", "description": "Close a session (idempotent)"},
            "robustness_walk_forward": {"method": "POST", "path": "/api/robustness/walk-forward/submit", "description": "PERSISTED walk-forward analysis. Body: {strategy_id, symbol, timeframe}. Returns {job_id, result_id}; poll /api/robustness/results/{result_id}."},
            "robustness_cost_stress": {"method": "POST", "path": "/api/robustness/cost-stress/submit", "description": "PERSISTED cost-stress (2x fees/slippage). Body: {strategy_id, symbol, timeframe, baseline_result_id}; the rerun replays the baseline backtest's window, so pass the same baseline as param_jitter."},
            "robustness_param_jitter": {"method": "POST", "path": "/api/robustness/param-jitter/submit", "description": "PERSISTED parameter-jitter stability. Body: {strategy_id, result_id} where result_id is a baseline backtest result."},
            "robustness_result": {"method": "GET", "path": "/api/robustness/results/{result_id}", "description": "Poll a submitted robustness run: status + verdict scorecard."},
            "data_readiness": {"method": "POST", "path": "/api/data/readiness", "description": "Check coverage before submitting. Send symbol, timeframe and any required streams."},
            "strategy_data_readiness": {"method": "GET", "path": "/api/data/readiness/strategy/{strategy_id}", "description": "Check the registered strategy's data requirements and repairs."},
            "pipeline": {"method": "GET", "path": "/api/lifecycle/pipeline/activity", "description": "Inspect stage totals, pending work and the latest worker observation."},
            "enqueue": {"method": "POST", "path": "/api/lifecycle/strategies/{id}/enqueue", "description": "Queue or reuse a canonical workflow for this registered strategy."},
            "gate_report": {"method": "GET", "path": "/api/lifecycle/strategies/{id}/gate-report", "description": "Read current measurements, thresholds, failures, waits and the next action."},
            "readiness": {"method": "GET", "path": "/api/lifecycle/strategies/{id}/readiness", "description": "Structured promotion checklist: per-gate pass/fail + actionable next step."},
            "promote": {"method": "POST", "path": "/api/strategies/{id}/promote", "description": "Attempt a lifecycle promotion. Body: {to_status, reason, force:false}. Never pass force=true to skip gates."},
        },
        "workflow": [
            "1. Read this context (it is sectioned — fetch only what you need).",
            "2. GET /api/quant-skills to review prior findings. POST /api/data/readiness for the exact market, timeframe and streams before writing code.",
            "3. Design a strategy and write a .py file extending BaseStrategy into file_location. Read the gotchas list FIRST — it encodes every registration/gate trap.",
            "4. POST /api/strategies/intake/register-file with {\"file_path\": \"<absolute path>\", \"session_id\": \"<optional>\"} → strategy_id + stage (quick_screen if certified; otherwise archived with an untestable_reason — fix the file and register again).",
            "5. POST /api/lifecycle/strategies/{id}/enqueue with {dataset_id} to queue or reuse the registered candidate's Quick Screen and Gauntlet workflow. Enqueued means pending.",
            "6. GET /api/lifecycle/strategies/{id}/gate-report for measurements and next_action. Wait for queued work instead of launching duplicate backtests or robustness jobs.",
            "7. Inspect data_readiness before retrying missing evidence. Only failed_gates reflects measured failures. Use /api/backtesting/run separately for manual experiments.",
            "8. Only request a research promotion when agent_may_promote is true for that target. Set agent_request to true. Leave live probation and graduation to the operator.",
            "9. Report honest failures — gates rejecting a weak strategy is the system working. Never force a pass.",
        ],
        "gotchas": [
            "TYPE_NAME must be globally unique snake_case and must not reuse a registered family name — duplicates are rejected at registration. certified:false ('no runtime class registered') is NORMAL for novel families and does not block backtests.",
            "Declare '_timeframe' in default_params (e.g. '4h') matching the dataset you validate on — intake defaults to 1h and the gates evaluate on the stored timeframe, so a 4h-only edge dies at a 1h quick_screen.",
            "Gates test registered defaults. Use separate manual runs for exploratory parameters. Keep validation and held-back periods out of parameter selection.",
            "Re-registering the same TYPE_NAME/file is rejected ('already registered as Sxxxxx'). Logic edits take effect on the next backtest without re-registering (code loads live from the file), but the default_params snapshot does NOT refresh — changing defaults means a new file + new TYPE_NAME.",
            "Implement vectorized generate_signals() (return the 4-tuple long_entry/long_exit/short_entry/short_exit for dual-side) and keep it STATELESS — the engine owns position state. Without it the per-bar fallback is O(N^2) and can hit the timeout kill.",
            "Trading short or both sides? Declare BOTH: `supported_trade_modes = {'long_only', 'short_only', 'both'}` (class attribute, the subset you actually implement) AND `trade_mode` in default_params ('both'/'short_only'). Without either declaration the engine defaults to long_only and rejects the run with \"does not support trade_mode='both'\" — an explicit trade_mode in YOUR default_params is honored, but a mode passed only as a backtest request override on an undeclared class is not.",
            "generate_signal/generate_signals are STATELESS: the engine does NOT inject a current position. Reading self.position / self.entry_price / self.position_size / self.position_manager (any per-trade state) raises AttributeError and the run is rejected at registration (execution smoke probe) — and would otherwise crash every backtest. Gate exits on indicator conditions (e.g. z reverting past a threshold), never on a tracked position side.",
            "Use closed bars only. Registration checks for lookahead and can archive a leaky strategy as untestable. Check the current gate report for measured limits.",
            "Banned imports: the 'ta' library and os/subprocess/socket/eval/etc. — the AST security scan rejects the file. Compute indicators in native pandas/numpy.",
            "Signal contract: `from forven.strategies.base import BaseStrategy, Signal` — this is the ONLY allowlisted import path (there is NO forven.strategies.signal module; guessing one costs a rejected registration). Signal is a DATACLASS, not an enum: fields are entry_signal/exit_signal (bool), price (float), direction ('long'|'short'), confidence (float), indicators (dict). There is no Signal.NEUTRAL/BUY/SELL — 'no trade' is Signal(entry_signal=False). trade_mode values are the strings 'long_only'|'short_only'|'both'.",
            "Do not put risk_pct/risk_per_trade or stop_loss_pct/take_profit_pct in default_params — sizing/risk is engine-owned. Bound drawdown with logic-based exits using your own param names.",
            "A TYPE_NAME containing a mean-reversion token (reversion, stochastic, williams, zscore, bb_fade, funding, gap_fill, pivot_point, connors_rsi) can activate a regime filter. Inspect the effective ADX settings when interpreting results.",
            "Derivatives enrichment columns (funding_rate, open_interest, ls_ratio, taker_buy_sell_ratio, ...) join only when collected and may have shallow in-sample history. Guard `if col in df.columns` and probe that in_sample.total_trades > 0 before committing to a flow-based design.",
            "funding_rate is a per-hour rate. The engine normalizes exchange settlements by the applicable interval. Check source coverage before relying on it.",
            "Verify whole-window and out-of-sample trade counts against the active gate report. A sparse sample may need more history before it can be judged.",
            "Transient verdict probes do NOT count toward promotion. Only the persisted robustness endpoints (/api/robustness/*/submit) write the validation artifacts the paper gate reads.",
            "A Monte Carlo PASS is NOT evidence the edge is real — it bootstraps the realized trades, so it only certifies sequencing/tail-risk stability of that trade set. Never cite it as edge proof when arguing for promotion; edge existence is what walk-forward and regime-split test.",
            "Beating zero is not alpha. Every walk-forward also measures out-of-sample alpha after removing buy-and-hold of the same asset and a fixed trend-following rule (same days, same costs) — the payload's baseline_hurdle block. A strategy that mostly rides market direction scores ~0 there and is blocked at paper->live by default. Design for returns that market exposure and a basic trend rule do not explain.",
            "When the research holdout is on (GET /api/robustness/holdout/{strategy_id} shows the cutoff), every backtest, optimization and walk-forward ends at the cutoff — a window past it shifts back, keeping its length — and get_local_ohlcv returns bars before it. The held-back period is for ONE test per candidate before paper, spent automatically the moment every other paper check is green (usually as the last robustness result lands, else on a promote attempt); the gate answers 'Held-back test pending' until the verdict lands (poll that GET; a PASS promotes on its own, a FAIL is final). It is never re-run for the same params and each strategy family gets a few per quarter, so finalize params BEFORE the last robustness run, and don't spend variants hoping for a second draw.",
        ],
        "sessions": {
            "purpose": "A session is a lightweight grouping token. Tag registrations and backtests with session_id to make 'what did I try in iteration #7' queryable.",
            "create": "POST /api/ai-dropzone/sessions with {label, actor, objective} → returns id (e.g. ADZ-0007).",
            "tag_intake": "Pass session_id in the intake/register-file body.",
            "tag_backtest": "Pass session_id at the top level of the /api/backtesting/run body — recorded in the run's config_json.",
            "list": "GET /api/ai-dropzone/sessions?limit=20",
            "detail": "GET /api/ai-dropzone/sessions/{id} — returns strategies + recent runs tagged to this session.",
            "close": "POST /api/ai-dropzone/sessions/{id}/close",
            "lifecycle": "Sessions idle beyond the TTL (default 6h, FORVEN_DROPZONE_IDLE_TTL_HOURS) are auto-closed; the MCP server also closes its own sessions on disconnect. Activity on a tagged session keeps it open.",
        },
    }
