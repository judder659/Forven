"""Read-only workflow predicates shared by scheduler and inventory."""

# The workflow alias must be w. A late result from an older attempt cannot
# make this job collectable, even if it belongs to the same step.
FINISHED_RESULT_SQL = (
    "EXISTS (SELECT 1 FROM gauntlet_steps done JOIN gauntlet_artifacts a "
    "ON a.step_id = done.id AND a.artifact_type = 'background_outcome' "
    "AND a.artifact_key = CASE WHEN json_valid(done.output_json) "
    "THEN json_extract(done.output_json, '$.background_job_id') END "
    "WHERE done.workflow_id = w.id AND done.status = 'running')"
)
