"""Read-only workflow predicates shared by scheduler and inventory."""

# Broad recovery sweeps need only a handful of statuses. Filter on the
# existing narrow index before reading step bodies (including large JSON).
# init_gauntlet_schema installs it on new and upgraded profiles.
STEP_STATUS_SCAN_SQL = "gauntlet_steps st INDEXED BY idx_gauntlet_steps_workflow_status"

OPERATOR_STAGES = (
    "paper", "paper_trading", "papertrading", "paper-trading", "paper_queued", "paper_running",
    "paper_evaluated", "paper_staging", "probation", "live_graduated", "deployed", "live", "execution", "promoted",
)
TERMINAL_STAGES = (
    "archived", "retired", "trash", "killed", "deprecated", "rejected", "failed",
    "backtest_failed", "backtest-failed", "backtestfailed", "research_only", "research-only", "researchonly",
)

# Only the stages accepted by automatic candidate writes may run research.
# Never use normalize_stage's display fallback (unknown -> quick_screen) here.
# Legacy migrations can default a missing stage to quick_screen even when
# status says live. Reject conflicting lifecycle statuses, allowing ordinary
# job statuses such as active or ready. Keep system templates
# outside the candidate inventory, even if a stale workflow references one.
STRATEGY_STAGE_SQL = "LOWER(COALESCE(NULLIF(TRIM(s.stage), ''), TRIM(s.status), ''))"
_PROTECTED_STATUSES = (*OPERATOR_STAGES, *TERMINAL_STAGES, "manual", "prebuilt", "template", "reference", "catalog")
CANDIDATE_SQL = (
    f"{STRATEGY_STAGE_SQL} IN ('quick_screen','researching','developing','gauntlet','backtesting') "
    f"AND LOWER(TRIM(COALESCE(s.status, ''))) NOT IN {_PROTECTED_STATUSES} "
    "AND LOWER(TRIM(COALESCE(s.owner, ''))) <> 'system'"
)
NO_APPROVAL_SQL = (
    "NOT EXISTS (SELECT 1 FROM approvals a WHERE a.target_type='strategy' AND a.target_id=s.id "
    "AND a.status IN ('pending_approval','pending'))"
)
NO_OPERATOR_HOLD_SQL = (
    f"{NO_APPROVAL_SQL} AND w.status <> 'blocked_operator' "
    "AND NOT EXISTS (SELECT 1 FROM gauntlet_steps held WHERE held.workflow_id=w.id "
    "AND held.status='blocked_operator')"
)
ACTIVE_WORKFLOW_SQL = (
    f"{CANDIDATE_SQL} AND {NO_OPERATOR_HOLD_SQL} "
    "AND w.status NOT IN ('passed','failed_gate','cancelled') "
    "AND NOT EXISTS (SELECT 1 FROM gauntlet_workflows newer "
    "WHERE newer.strategy_id=w.strategy_id AND newer.definition_version>w.definition_version)"
)
# A worker, retry, or recovery write can race a change after the queue scan.
ACTIVE_STEP_SQL = (
    "EXISTS (SELECT 1 FROM gauntlet_workflows w JOIN strategies s ON s.id=w.strategy_id "
    f"WHERE w.id=gauntlet_steps.workflow_id AND {ACTIVE_WORKFLOW_SQL})"
)

# The workflow alias must be w. A late result from an older attempt cannot
# make this job collectable, even if it belongs to the same step.
FINISHED_RESULT_SQL = (
    "EXISTS (SELECT 1 FROM gauntlet_steps done JOIN gauntlet_artifacts a "
    "ON a.step_id = done.id AND a.artifact_type = 'background_outcome' "
    "AND a.artifact_key = CASE WHEN json_valid(done.output_json) "
    "THEN json_extract(done.output_json, '$.background_job_id') END "
    "WHERE done.workflow_id = w.id AND done.status = 'running')"
)
