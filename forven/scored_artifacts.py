"""Writer provenance for the full-resolution ledgers of a scored backtest.

The row and file writers run successively in the same submission. Only that
writer can complete a pending publication. Reading existing files, importing
an old report or rebuilding a chart must never manufacture this evidence.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4


KEY = "scored_artifacts"
_VERSION = 1
_FILES = {"equity", "trades"}
_JOB_FIELDS = {"heartbeat_at", "progress", "completed_at", "status"}


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _source(strategy_id: str, result: sqlite3.Row, config: dict, metrics: dict) -> str:
    # The workflow confirmation SELECT has extra workflow columns and omits
    # strategy_id. Bind the same persisted fields with or without that join.
    identity = {key: result[key] for key in (
        "result_id", "symbol", "timeframe", "start_date", "end_date", "created_at",
    )}
    identity.update(strategy_id=strategy_id, result_type="backtest")
    # A background job finishes after file publication. Its status and
    # heartbeat change without changing the run, dataset or execution inputs.
    excluded = _JOB_FIELDS | {KEY} if config.get("background_submit") else {KEY}
    identity["config"] = {k: v for k, v in config.items() if k not in excluded}
    # Bind the scored slices and series measurements. Independent summary
    # annotations are still covered by the paper receipt's full row revision.
    identity["scored"] = {key: metrics[key] for key in (
        "scored_window", "in_sample", "out_of_sample", "start_date", "end_date", "total_trades",
        "sharpe", "sharpe_ratio", "by_side", "window_risk", "total_return_pct", "max_drawdown_pct",
        "data_source", "scored_input_sha256", "execution_contract", "execution_identity",
    ) if key in metrics}
    return _digest(identity)


@dataclass(frozen=True)
class Publication:
    result_id: str
    job_id: str
    pending: str
    source: str


_publication: ContextVar[Publication | None] = ContextVar("scored_publication", default=None)


def prepare(config: dict, result_type: str) -> None:
    """Discard caller-supplied claims, including a previous write of the same ID."""
    _publication.set(None)
    config.pop(KEY, None)
    if result_type == "backtest" and config.get("execution_contract"):
        config[KEY] = {"pending": uuid4().hex}


def stage(conn: sqlite3.Connection, result_id: str, config: dict) -> None:
    """Capture the exact row while the submission still owns its transaction."""
    if KEY not in config:
        return
    row = conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (result_id,)).fetchone()
    source = _source(row["strategy_id"], row, json.loads(row["config_json"]), json.loads(row["metrics_json"]))
    _publication.set(Publication(result_id, config.get("job_id", ""), config[KEY]["pending"], source))


def take_publication(result_id: str, job_id: str) -> Publication | None:
    """Consume once, even on partial writes or interruption."""
    publication = _publication.get()
    _publication.set(None)
    if (publication and publication.result_id == result_id
            and not (job_id and publication.job_id and job_id != publication.job_id)):
        return publication
    return None


def publish(
    conn: sqlite3.Connection, publication: Publication, files: dict[str, str], *, trades: int, in_sample: int,
) -> None:
    """Attach digests of the writer's bytes only after every scored file was saved."""
    if not _FILES.issubset(files):
        return
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        """SELECT * FROM backtest_results br WHERE result_id=? AND result_type='backtest'
           AND NULLIF(TRIM(deleted_at), '') IS NULL
           AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=br.result_id)""",
        (publication.result_id,),
    ).fetchone()
    if row is None:
        return
    try:
        config, metrics = json.loads(row["config_json"]), json.loads(row["metrics_json"])
    except (TypeError, ValueError, RecursionError):
        return
    if (not isinstance(config, dict) or not isinstance(metrics, dict)
            or config.get(KEY) != {"pending": publication.pending}
            or _source(row["strategy_id"], row, config, metrics) != publication.source):
        return
    training = metrics.get("in_sample", {})
    if (metrics.get("total_trades") != trades or not isinstance(training, dict)
            or training.get("total_trades", 0) != in_sample):
        return
    config[KEY] = {
        "version": _VERSION, "files": files, "binding": _digest([_VERSION, publication.source, files]),
    }
    conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id=?",
                 (json.dumps(config, separators=(",", ":")), publication.result_id))


def acceptance(config: dict) -> dict[str, str | None]:
    """Pin the writer's binding outside the mutable result at execution review."""
    manifest = config.get(KEY)
    return {"scored_binding": manifest.get("binding") if isinstance(manifest, dict) else None}


def verified_files(
    strategy_id: str, result: sqlite3.Row, config: dict, metrics: dict, accepted: dict | None,
) -> dict[str, str]:
    """Unstamped history is viewable, but cannot supply comparison observations."""
    if KEY not in config:
        if accepted and accepted.get("scored_binding"):
            raise ValueError("missing_scored_artifacts")
        return {}
    if "scored_input_sha256" in config and not re.fullmatch("[a-f0-9]{64}", str(config["scored_input_sha256"])):
        raise ValueError("invalid_scored_input")
    manifest = config[KEY]
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if (not isinstance(files, dict) or set(files) not in (_FILES, _FILES | {"trades_is"})
            or type(manifest.get("version")) is not int or manifest["version"] != _VERSION
            or any(not isinstance(v, str) or not re.fullmatch("[a-f0-9]{64}", v) for v in files.values())):
        raise ValueError("invalid_scored_artifacts")
    binding = _digest([_VERSION, _source(strategy_id, result, config, metrics), files])
    if manifest.get("binding") != binding or (accepted and accepted.get("scored_binding", binding) != binding):
        raise ValueError("scored_artifact_mismatch")
    return files
