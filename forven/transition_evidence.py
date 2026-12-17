"""Shared read-only evidence checks for lifecycle transitions and dry runs."""

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from forven import quick_screen_rule
from forven.engine_provenance import is_stale_engine_artifact
from forven.metrics_integrity import check_metrics_integrity
from forven.symbols import normalize_symbol

# Apply this predicate to backtest_results AS br before ORDER BY / LIMIT.
# Otherwise a batch of example or what-if runs can displace a real baseline.
# Legacy rows without a config predate both flags.
VISIBLE_EVIDENCE_SQL = """
    NULLIF(TRIM(br.deleted_at), '') IS NULL
    AND NOT EXISTS (SELECT 1 FROM backtest_result_trash trash WHERE trash.result_id = br.result_id)
    AND CASE WHEN json_valid(br.config_json) THEN
        COALESCE(json_extract(br.config_json, '$.what_if'), 0) = 0
        AND COALESCE(json_extract(br.config_json, '$.offline_example'), 0) = 0
    ELSE 1 END
"""
VISIBLE_BASELINE_SQL = f"LOWER(TRIM(br.result_type)) = 'backtest' AND {VISIBLE_EVIDENCE_SQL}"


# New paper-test simulations and older forced signals are diagnostics. Keep
# their rows visible in the ledger, outside all forward evidence samples.
# Legacy rows without metadata still count for activity, never for parity.
PAPER_FORWARD_SQL = """
    CASE WHEN signal_data IS NULL OR TRIM(signal_data) = '' THEN 1
         WHEN json_valid(signal_data) THEN
             COALESCE(json_extract(signal_data, '$.paper_test_simulation'), 0) = 0
             AND COALESCE(json_extract(signal_data, '$.forced_test_signal'), 0) = 0
         ELSE 0 END
"""


VALIDATION_PENDING_STATUSES = frozenset({"pending", "queued", "running", "started", "submitted"})
_VALIDATION_NONRESULT_STATUSES = {
    "failed", "error", "errored", "cancelled", "canceled", "timeout", "timed_out", "crashed",
}


def result_object(raw: object) -> dict | None:
    """Keep legacy empty blobs distinct from broken JSON and non-object payloads."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def validation_job_status(metrics_blob: object, config_blob: object) -> str:
    """Both halves of a stored job must agree it finished before it can be scored."""
    status = ""
    for blob in (metrics_blob, config_blob):
        if blob is None:
            continue
        if not isinstance(blob, dict) or str(blob.get("error") or "").strip():
            return "error"
        current = str(blob.get("status") or "").strip().lower()
        if current in _VALIDATION_NONRESULT_STATUSES:
            return current
        if not status or current in VALIDATION_PENDING_STATUSES:
            status = current
    return status


def is_errored_validation_row(metrics_blob: object, config_blob: object) -> bool:
    """A crashed, cancelled or invalid job cannot issue a merit verdict."""
    return validation_job_status(metrics_blob, config_blob) in _VALIDATION_NONRESULT_STATUSES


def is_nonresult_validation_row(metrics_blob: object, config_blob: object) -> bool:
    """Pending and unsuccessful jobs carry no measured verdict."""
    status = validation_job_status(metrics_blob, config_blob)
    return status in VALIDATION_PENDING_STATUSES or status in _VALIDATION_NONRESULT_STATUSES


def optimizer_market_matches(expected: str | None, observed: str | None, config: dict) -> bool:
    """Match the actual pair in the search report and any explicit request market."""
    market = normalize_symbol(expected)
    if not market.ok:
        return False
    for raw in (observed, config.get("symbol", observed)):
        if not isinstance(raw, str):
            return False
        checked = normalize_symbol(raw)
        if not checked.ok or checked.symbol != market.symbol:
            return False
    return True


def workflow_confirmation(conn: sqlite3.Connection, strategy_id: str) -> sqlite3.Row | None:
    """Read the exact confirmation that can be bound at paper admission.

    Only a strategy with no workflow returns None. A workflow with missing
    evidence must never fall through to an older workflow or the screen.
    """
    return conn.execute(
        f"""SELECT w.id AS workflow_id, s.result_id AS step_result_id,
                   CASE WHEN json_valid(s.output_json) THEN json_extract(s.output_json, '$.result_id') END
                       AS output_result_id,
                   br.result_id, br.metrics_json, br.config_json, br.symbol, br.timeframe,
                   br.start_date, br.end_date, br.created_at
            FROM gauntlet_workflows w
            LEFT JOIN gauntlet_steps s ON s.workflow_id=w.id
              AND s.step_key='confirmation_backtest' AND s.status='passed'
            LEFT JOIN backtest_results br ON br.result_id=s.result_id
              AND br.strategy_id=w.strategy_id AND {VISIBLE_BASELINE_SQL}
            WHERE w.strategy_id=?
            ORDER BY w.definition_version DESC, w.created_at DESC LIMIT 1""",
        (strategy_id,),
    ).fetchone()


def execution_profile_trials(
    conn: sqlite3.Connection, strategy_id: str, confirmation_result_id: str | None,
) -> int | None:
    """Count the profile search recorded on this exact confirmation.

    Only a passed step can attest to the selection that preceded the
    confirmation. Replays may repeat it, but cannot add a second search.
    Untracked history adds zero. A corrupted count leaves DSR unavailable.
    """
    if not confirmation_result_id:
        return 0
    counts: set[int] = set()
    for row in conn.execute(
        """SELECT s.workflow_id, s.output_json FROM gauntlet_workflows w
           JOIN gauntlet_steps s ON s.workflow_id=w.id
           WHERE w.strategy_id=? AND s.step_key='confirmation_backtest'
             AND s.status='passed' AND s.result_id=?""", (strategy_id, confirmation_result_id),
    ):
        output = result_object(row["output_json"])
        if output is None or output.get("result_id") not in (None, "", confirmation_result_id):
            return None
        if "execution_profile_selection" not in output:
            continue
        record = output["execution_profile_selection"]
        if not isinstance(record, dict):
            return None
        if "selection" not in record:
            continue  # Manually specified profile or no comparison performed.
        selection = record["selection"]
        if not isinstance(selection, dict) or selection.get("workflow_id") not in (None, row["workflow_id"]):
            return None
        for field in ("n_candidates", "n_eligible", "n_alternatives"):
            if field in selection and (type(selection[field]) is not int or selection[field] < 0):
                return None
        total = selection.get("n_candidates")
        extras = selection.get("n_alternatives")
        if total is not None:
            if selection.get("n_eligible", 0) > total or (
                selection.get("status") == "selected" and (total == 0 or selection.get("n_eligible") == 0)
            ):
                return None
            # Historical Gauntlet grids included exactly one default profile.
            # A missing reference can only be counted from an explicit tally.
            if selection.get("status") == "baseline_unavailable":
                if extras is None and total:
                    return None
                if extras is not None and extras not in (total, total - 1):
                    return None
            elif extras is not None and extras != max(total - 1, 0):
                return None
            if extras is None:
                extras = max(total - 1, 0)
        if extras is not None:
            counts.add(extras)
    return None if len(counts) > 1 else next(iter(counts), 0)


def confirmation_metrics(result: sqlite3.Row, *, include_stale_for_review: bool = False) -> dict | None:
    """Reject incomplete jobs even if they carry partial performance numbers."""
    if ("output_result_id" in result.keys() and result["output_result_id"]
            and result["output_result_id"] != result["result_id"]):
        return None
    metrics = result_object(result["metrics_json"])
    config = result_object(result["config_json"])
    if (not result["result_id"] or not metrics or config is None
            or is_nonresult_validation_row(metrics, config)
            or (not include_stale_for_review and is_stale_engine_artifact(config))):
        return None
    return metrics


def evidence_timestamp(raw: object) -> datetime | None:
    """Use UTC for native naive SQLite timestamps, preserving sub-millisecond ordering."""
    try:
        stamp = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp


def validation_placeholder_current(
    created_at: object, config: dict | None = None, *, now: datetime | None = None,
) -> bool:
    """Age out crashed validation placeholders identically on the gate and status paths."""
    gate = config.get("gauntlet") if isinstance(config, dict) else None
    try:
        minutes = float(gate.get("validation_inflight_max_age_minutes", 60)) if isinstance(gate, dict) else 60
    except (TypeError, ValueError, OverflowError):
        minutes = 60
    if not math.isfinite(minutes) or minutes <= 0:
        minutes = 60
    created = evidence_timestamp(created_at)
    if created is None:
        return True  # No proof of expiry. A real outstanding job must still block.
    return ((now or datetime.now(timezone.utc)) - created).total_seconds() <= minutes * 60


# Large test ledgers need not cross the SQLite boundary to decide timing or
# availability. Keep the full row for zero-fold WFA (the OOS trade count
# matters), legacy non-finite JSON and malformed payloads, so these still
# take the same Python validation path as the actual verdict reader.
JOB_SUMMARY_SQL = """
    CASE WHEN json_valid(br.metrics_json) THEN
        CASE WHEN json_type(br.metrics_json)='object'
                   AND COALESCE(json_array_length(br.metrics_json, '$.splits'), -1) != 0
             THEN json_object('status', json_extract(br.metrics_json, '$.status'),
                              'error', json_extract(br.metrics_json, '$.error'))
             ELSE br.metrics_json END
         ELSE br.metrics_json END
"""


def _same_time(left: object, right: object) -> bool:
    timestamp = evidence_timestamp(left)
    return timestamp is not None and timestamp == evidence_timestamp(right)


@dataclass(frozen=True)
class _ValidationBinding:
    """Provenance of the confirmation and the steps that evaluated it."""

    strategy_id: str
    baseline: sqlite3.Row
    config: dict
    steps: dict[str, sqlite3.Row]

    def accepts(self, row: sqlite3.Row, job: dict) -> bool:
        # A prior engine's verdict must remain discoverable for remeasurement
        # after an upgrade. A stale baseline cannot support a current verdict.
        if is_stale_engine_artifact(self.config) and not is_stale_engine_artifact(job):
            return False
        kind = str(row["result_type"]).strip().lower()
        step = self.steps.get("parameter_jitter" if kind == "param_jitter" else kind)
        request = job.get("request", {})
        if not isinstance(request, dict):
            return False
        for blob in (job, request):
            if blob.get("strategy_id") and blob["strategy_id"] != self.strategy_id:
                return False
        # A request can name an old baseline even when the job wrapper
        # has no link (older cost-stress writers), or vice versa.
        links = [job.get("baseline_result_id"), request.get("baseline_result_id"), request.get("result_id")]
        ids = [value for value in links if value not in (None, "")]
        if any(value != self.baseline["result_id"] for value in ids):
            return False
        created, confirmed = evidence_timestamp(row["created_at"]), evidence_timestamp(self.baseline["created_at"])
        if confirmed and (not created or created < confirmed):
            return False
        market = normalize_symbol(self.baseline["symbol"] or self.config.get("symbol"))
        timeframe = self.baseline["timeframe"] or self.config.get("timeframe")
        for value in (row["symbol"], job.get("symbol"), request.get("symbol")):
            if value and market.symbol:
                candidate = normalize_symbol(value)
                if (not candidate.ok or not market.ok or candidate.symbol != market.symbol
                        or (candidate.timeframe and timeframe and candidate.timeframe != timeframe)):
                    return False
        if timeframe and any(value and value != timeframe for value in (
            row["timeframe"], job.get("timeframe"), request.get("timeframe"),
        )):
            return False
        if request.get("as_of") and not _same_time(request["as_of"], self.config.get("as_of")):
            return False

        # A completed step identifies its exact saved result, including
        # historical jobs without a request and explicitly reused replay jobs.
        linked = step is not None and step["status"] == "passed" and step["result_id"] == row["result_id"]
        claim = job.get("gauntlet_attempt")
        # A scratch workflow links its pre-verified cache without ever
        # dispatching a local attempt. A real dispatch must still match.
        if claim is not None and not (linked and step["attempt_count"] == 0):
            if (not isinstance(claim, dict) or not step or claim.get("step_id") != step["id"]
                    or type(claim.get("attempt")) is not int or claim["attempt"] < 1
                    or claim.get("attempt") != step["attempt_count"]
                    or (step["result_id"] and step["result_id"] != row["result_id"])
                    or (claim.get("started_at") and claim["started_at"] != step["started_at"])):
                return False
        if kind == "walk_forward":
            # Walk-forward is run on a dated OOS interval, without a baseline
            # ID. A manual result needs the same boundaries and data snapshot.
            if linked or claim:
                return True
            if job.get("source") == "gauntlet" or (not request.get("as_of") and self.config.get("as_of")):
                return False
            if request.get("oos_start"):
                prefix = evidence_timestamp(request.get("start_date"))
                boundary = evidence_timestamp(request["oos_start"])
                if not prefix or not boundary or prefix >= boundary:
                    return False
            start = request.get("oos_start") or request.get("start_date")
            return (_same_time(start, self.baseline["start_date"])
                    and _same_time(request.get("end_date"), self.baseline["end_date"]))
        if kind == "cost_stress":
            for key in ("start_date", "end_date"):
                if request.get(key) and not _same_time(request[key], self.baseline[key]):
                    return False
        # Prefer the newest measurement *on this baseline*, including
        # manual failures newer than a completed workflow pass.
        return bool(ids) or (linked and "request" not in job and "baseline_result_id" not in job)


def _validation_binding(
    conn: sqlite3.Connection, strategy_id: str, baseline: sqlite3.Row,
) -> _ValidationBinding | None:
    if confirmation_metrics(baseline, include_stale_for_review=True) is None:
        return None
    steps = conn.execute(
        """SELECT step_key, id, status, result_id, attempt_count, started_at
           FROM gauntlet_steps WHERE workflow_id=?""", (baseline["workflow_id"],),
    )
    return _ValidationBinding(
        strategy_id, baseline, result_object(baseline["config_json"]) or {}, {s["step_key"]: s for s in steps},
    )


def validation_artifacts(
    conn: sqlite3.Connection, strategy_id: str, current_hash: str | None, *, show_stale: bool = False,
    summary_only: bool = False,
) -> list[tuple[sqlite3.Row, dict]]:
    """Current-parameter artifacts first, then unstamped history, newest first.

    The status and ordering readers can identify superseded parameters.
    The caller decides whether to display pending jobs or skip non-results.
    Defer parsing large metric ledgers until a reader needs a particular test.
    """
    baseline = workflow_confirmation(conn, strategy_id)
    binding = _validation_binding(conn, strategy_id, baseline) if baseline is not None else None
    metrics_sql = JOB_SUMMARY_SQL if summary_only else "br.metrics_json"
    rows = conn.execute(
        f"""SELECT br.result_id, br.result_type, {metrics_sql} AS metrics_json, br.config_json,
                   br.symbol, br.timeframe, br.created_at
            FROM backtest_results br
            WHERE br.strategy_id=? AND {VISIBLE_EVIDENCE_SQL}
              AND LOWER(TRIM(br.result_type)) IN (
                  'walk_forward','monte_carlo','param_jitter','parameter_jitter','cost_stress','regime_split'
              )
            ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC""",
        (strategy_id,),
    )
    matching, legacy, stale = [], [], []
    for row in rows:
        config = result_object(row["config_json"])
        if config is None:
            continue
        # Workflow-less history remains available for diagnostics. Once a
        # workflow exists, only its confirmation can provide measurements.
        # An outstanding job remains visible to every in-flight check even
        # while its confirmation is missing or being replaced.
        if baseline is not None and (binding is None or not binding.accepts(row, config)):
            if validation_job_status(result_object(row["metrics_json"]), config) not in VALIDATION_PENDING_STATUSES:
                continue
        stamp = str(config.get("params_hash") or "").strip()
        if not current_hash or not stamp:
            legacy.append((row, config))
        elif stamp == current_hash:
            matching.append((row, config))
        elif show_stale:
            stale.append((row, config))
    return matching + legacy + stale


def has_traded_backtest(conn: sqlite3.Connection, strategy_id: str) -> bool:
    """Require the same recent, successful, non-trashed run on both paths."""
    rows = conn.execute(
        f"""SELECT br.metrics_json, br.config_json FROM backtest_results br
            WHERE br.strategy_id = ? AND {VISIBLE_BASELINE_SQL}
            ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC LIMIT 50""",
        (strategy_id,),
    )
    for row in rows:
        try:
            metrics = json.loads(row["metrics_json"] or "{}")
            config = json.loads(row["config_json"] or "{}")
        except (ValueError, TypeError, OverflowError):
            continue
        if not isinstance(metrics, dict) or not isinstance(config, dict) or is_nonresult_validation_row(metrics, config):
            continue
        if check_metrics_integrity(metrics):
            continue
        if (quick_screen_rule.largest_sample_trades(metrics) or 0) >= 1:
            return True
    return False
