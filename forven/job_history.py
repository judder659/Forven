"""SQLite expressions shared by compatibility job history and its indexes."""

TASK_UPDATED_AT = "COALESCE(NULLIF(completed_at, ''), created_at)"
TASK_JOB_ID = """COALESCE(NULLIF(CASE WHEN json_valid(payload)
    THEN CAST(json_extract(payload, '$.job_id') AS TEXT) END, ''), 'task_' || id)"""
BACKTEST_JOB_ID = "CASE WHEN json_valid(config_json) THEN trim(json_extract(config_json, '$.job_id')) END"


def time_bucket(value: str) -> str:
    """Return a deterministic SQL bucket for a trusted timestamp expression.

    SQLite rounds Julian days to milliseconds. The reader compares exact
    timestamps within a bucket and handles naive or malformed values separately.
    """
    return f"""CASE
        WHEN {value} GLOB '????-??-??[ T]??:??:??*'
         AND ({value} GLOB '*Z' OR {value} GLOB '*[-+]??:??')
         AND substr({value}, 20) NOT GLOB '*[^0-9.:Z+-]*'
         AND substr({value}, 1, 4) <> '0000'
         AND date(substr({value}, 1, 10), '+0 days') = substr({value}, 1, 10)
         AND CAST(substr({value}, 12, 2) AS INTEGER) BETWEEN 0 AND 23
        THEN julianday({value}) END"""


TASK_BUCKET = time_bucket(TASK_UPDATED_AT)
