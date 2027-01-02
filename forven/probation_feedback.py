"""Map probation checks to the same blocker and next step in both readiness views."""

PROBATION_ACTIONS = {
    "holdout_configuration": ("review_settings", "Verify the protected cutoff in Research settings before continuing."),
    "holdout_reject": ("new_candidate", "Use a new hypothesis. Do not tune against the failed held-back period."),
    "holdout_review": ("review_strategy", "Review the original held-back result. Do not repeat the test for these parameters."),
    "source_reconciliation_pending": ("wait", "Source reconciliation has not measured this pair yet — it runs on schedule"),
    "source_divergence_reject": ("fix_data", "Validation data diverges from the venue — backfill/reconcile data, then re-test"),
}

# Probation entry checks (forven.probation.entry_check) -> how the pipeline
# view reads a failing one: an evidence wait, a capacity conflict or merit.
_PROBATION_CHECKS = {
    "protective_stop": ("evidence", "protective_stop_missing",
                        ("review_strategy", "Validate a fixed, trailing or ATR stop before live trading")),
    "funding": ("evidence", "funding_incomplete", ("fix_data", "Verify funding on the admitted confirmation")),
    "paper_window": ("evidence", "invalid_paper_window", ("review_strategy", "Verify when paper trading started")),
    "probation_size": ("evidence", "invalid_probation_size", ("review_settings", "Review both reduced sizes in probation settings")),
    "coin_volume": ("evidence", "low_market_volume", ("review_strategy", "Review liquidity on the home market")),
    "pool_fit": ("evidence", "trial_size_unavailable", ("review_strategy", "Review the current market and first live size")),
    "trial_review": ("evidence", "stale_validation", ("review_strategy", "Refresh the offer and review the new terms")),
    "paper_confirmation": ("evidence", "insufficient_paper_evidence", ("wait", "Keep paper trading until its trades confirm the backtest")),
    "held_back": ("evidence", "holdout_pending", ("wait", "Wait for the held-back test")),
    "deflated_sharpe": ("evidence", "dsr_unavailable",
                        ("review_strategy", "Check the confirmation trades and matching paper returns")),
    "engine_fresh": ("evidence", "stale_engine_artifacts", ("wait", "Results predate the current engine — re-validation is queued automatically")),
    "cooldown": ("evidence", "probation_cooldown", ("wait", "Cooling down after a demotion")),
    "capacity": ("contention", "probation_full", ("review_slot", "Probation is full — graduate or demote one first")),
    "live_admission": ("contention", "live_admission", ("review_slot", "Another live strategy holds this coin, or the wallet is full")),
    # Losing paper is a wait, not a verdict: it recovers, or the paper retire
    # sweep archives it once enough trades prove the loss.
    "paper_breakeven": ("evidence", "paper_losing", ("wait", "Wait for a positive net result on matching paper trades")),
    "edge_covers_costs": ("merit", "edge_below_costs", ("review_strategy", "The backtest's average trade is too thin for costs")),
    "robustness": ("merit", "robustness_failed", ("review_strategy", "Failed required robustness tests for probation")),
    "execution_verified": ("evidence", "execution_unverified", ("run_validation_suite", "Execution settings need fresh validation before live trading")),
    "backtest_trades": ("evidence", "missing_backtest_trades", ("run_backtest", "Re-run its backtest so probation drawdown, streak, and band limits can be measured")),
}

# Paper probation checks whose blocker depends on more than the check key: the
# check's own code (written by probation.entry_check) says which case it is.
_HOLDOUT_BUDGET_WAIT = (
    "evidence", "holdout_budget_exhausted",
    ("wait", "Its strategy type has used this quarter's held-back tests — it waits for the next quarter, best paper record first"),
)
_BACKTEST_TRADE_CASES = {
    "confirmation_unavailable": (
        "evidence", "confirmation_unavailable",
        ("run_validation_suite", "Restore the accepted confirmation trades or revalidate through Gauntlet"),
    ),
    "backtest_rebuilding": (
        "evidence", "backtest_rebuilding",
        ("wait", "Its backtest trades file is missing — Forven is re-running the backtest automatically"),
    ),
    "backtest_rebuild_failed": (
        "evidence", "backtest_rebuild_failed",
        ("run_backtest", "Automatic backtest re-runs did not restore its trades — re-run it on the strategy page or archive it"),
    ),
    "backtest_too_few_trades": (
        "evidence", "backtest_too_few_trades",
        ("run_backtest", "Its backtest makes too few trades to set probation limits"),
    ),
}


def classify_probation_check(check: dict) -> tuple[str, str, tuple[str, str]]:
    """Keep the strategy checklist and the fleet view on the same blocker and repair."""
    default = _PROBATION_CHECKS.get(
        check.get("key"), ("evidence", "probation_check", ("review_strategy", "Review this probation check"))
    )
    return _paper_check_override(check, *default)


def _paper_check_override(check: dict, kind: str, code: str, action: tuple[str, str]) -> tuple[str, str, tuple[str, str]]:
    key = check.get("key")
    check_code = str(check.get("code") or "")
    if key == "pool_fit" and check_code in {"market_lot_unavailable", "stale_validation"}:
        return "evidence", check_code, ("review_strategy", "Refresh the offer on the strategy page")
    if key == "coin_volume" and (check_code == "market_volume_unavailable" or check.get("ok") is None):
        return "evidence", "market_volume_unavailable", (
            "retry", "Check public market volume and refresh the probation checks"
        )
    if key == "deflated_sharpe":
        if check_code == "sharpe_reject":
            return "merit", check_code, ("review_strategy", "Review selection bias and the confirmed paper results")
        unavailable = check.get("unavailable_reason")
        if unavailable == "insufficient_forward_returns":
            return "evidence", "dsr_unavailable", ("wait", "Wait for more matching paper trades with varying returns")
        if unavailable in {"insufficient_backtest_returns", "confirmation_unavailable"}:
            return "evidence", "dsr_unavailable", ("run_backtest", "Restore or rerun the confirmation backtest")
    if key == "held_back" and check.get("ok") is False:
        # A spent family quota is not a failed test: older cached checks carry
        # no code, so the message is the fallback.
        if check_code == "holdout_budget_exhausted" or "budget for the" in str(check.get("detail") or ""):
            return _HOLDOUT_BUDGET_WAIT
        if check_code in {"holdout_review", "holdout_configuration"}:
            return "evidence", check_code, PROBATION_ACTIONS[check_code]
        if check_code == "holdout_reject" or "held-back test failed" in str(check.get("detail")).lower():
            return "merit", "holdout_reject", PROBATION_ACTIONS["holdout_reject"]
        return "evidence", check_code or "holdout_unavailable", (
            "review_strategy", "Check held-back test availability before requesting another evaluation"
        )
    if check_code == "unresolved_paper_trades":
        return "evidence", check_code, ("reconcile_trades", "Reconcile incomplete or duplicate paper trades")
    if key == "live_admission" and "unavailable" in str(check.get("detail") or "").lower():
        return "evidence", "live_admission_unavailable", ("review_strategy", "Verify the live account and retry the admission check")
    if key == "backtest_trades" and check_code in _BACKTEST_TRADE_CASES:
        return _BACKTEST_TRADE_CASES[check_code]
    if key == "robustness" and check_code == "robustness_missing":
        return "evidence", "robustness_missing", ("run_validation_suite", "Run its robustness tests before probation")
    if key == "source_reconciliation":
        code = "source_divergence_reject" if check_code == "source_divergence_reject" else "source_reconciliation_pending"
        return "merit" if code == "source_divergence_reject" else "evidence", code, PROBATION_ACTIONS[code]
    if key == "edge_covers_costs":
        if check.get("unmeasured") or "not measured" in str(check.get("detail")):
            return "evidence", "no_metrics_error", ("run_backtest", "Run a backtest to measure average trade costs")
        retire_at = int(check.get("retire_trades") or 0)
        if retire_at > 0:
            # Paper settles a thin backtest edge on its own: enough matching
            # paper trades above the cost floor pass it, and the retire sweep archives
            # it at retire_at trades under. Until then it is a wait.
            need = int(check.get("paper_need") or 0)
            done = int(check.get("paper_trades") or 0)
            floor = check.get("min_cost_coverage")
            requirement = f"{floor:g}× costs" if floor is not None else "the configured cost floor"
            return "evidence", "edge_unproven", (
                "wait",
                f"Backtest edge is thin — paper decides it ({done} matching trades so far; "
                + (f"passes at {need} averaging {requirement}, " if need else "")
                + f"archived at {retire_at} if under)",
            )
    return kind, code, action
