"""Read the saved owners of built-in examples across strategy ID normalization."""

import re
import sqlite3
from typing import Any

# Registered runtime keys and the optional per-spec suffix are not strategy
# names. Never choose a strategy by name, market or a result ID prefix here.
_REFERENCE_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,127}")


def is_reference(row: sqlite3.Row | dict[str, Any]) -> bool:
    """Only untouched system templates can be addressed by a runtime key."""
    return (
        row["owner"] == "system" and row["source"] in ("prebuilt", "manual_adhoc")
        and row["status"] == row["stage"] == "prebuilt"
    )


def saved_reference_id(conn: sqlite3.Connection, key: str, result_id: str | None = None) -> str | None:
    """Resolve a former template ID, optionally bound to a particular saved report.

    Startup can assign canonical S numbers to standalone references
    created for manual experiments. The original key survives in the
    saved config. An ad-hoc runtime can represent many unrelated visual drafts,
    so it always requires a match on that exact per-draft key.
    """
    if not _REFERENCE_KEY.fullmatch(key) or re.fullmatch(r"[Ss][0-9]+", key):
        return None
    runtime, separator, suffix = key.partition("__")
    if separator and not suffix:
        return None
    source = "manual_adhoc" if separator else "prebuilt"
    params = {"source": source, "runtime": runtime, "key": key, "result_id": result_id}
    evidence = ""
    if separator:
        evidence = """
            AND EXISTS (
                SELECT 1 FROM backtest_results br
                WHERE br.strategy_id = s.id
                  AND CASE WHEN json_valid(br.config_json)
                           THEN json_extract(br.config_json, '$.strategy_id') END = :key
            )"""
    if result_id:
        evidence += """
            AND EXISTS (
                SELECT 1 FROM backtest_results br
                WHERE br.strategy_id = s.id AND br.result_id = :result_id
                  AND CASE WHEN json_valid(br.config_json)
                           THEN json_extract(br.config_json, '$.strategy_id') END IN (:key, s.id)
            )"""
    # A prior version could create a fresh template after every restart. Use
    # the original matching reference unless the request names a later report.
    row = conn.execute(
        f"""SELECT s.id FROM strategies s
            WHERE s.source = :source AND s.owner = 'system'
              AND s.status = 'prebuilt' AND s.stage = 'prebuilt'
              AND s.type = :runtime AND s.runtime_type = :runtime
              {evidence}
            ORDER BY s.created_at, s.id LIMIT 1""",
        params,
    ).fetchone()
    return str(row["id"]) if row else None


def container_owner(conn: sqlite3.Connection, target: str, result_id: str | None) -> sqlite3.Row | None:
    """Keep exact user identities authoritative, including display ID collisions."""
    select = """SELECT s.*, h.display_id AS hypothesis_display_id FROM strategies s
                LEFT JOIN hypotheses h ON h.id = s.hypothesis_id"""
    row = conn.execute(f"{select} WHERE s.id = ?", (target,)).fetchone()
    if row is None:
        row = conn.execute(
            f"""{select} WHERE LOWER(TRIM(s.id)) = LOWER(TRIM(?))
                 OR LOWER(TRIM(COALESCE(s.display_id, ''))) = LOWER(TRIM(?))
                 ORDER BY CASE WHEN LOWER(TRIM(s.id)) = LOWER(TRIM(?)) THEN 0 ELSE 1 END
                 LIMIT 1""",
            (target, target, target),
        ).fetchone()
    if row is not None and (not result_id or not is_reference(row)):
        return row
    resolved = saved_reference_id(conn, target, result_id)
    if not resolved or (row is not None and row["id"] == resolved):
        return row
    return conn.execute(f"{select} WHERE s.id = ?", (resolved,)).fetchone()
