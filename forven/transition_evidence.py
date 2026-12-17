"""Shared read-only evidence checks for lifecycle transitions and dry runs."""

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from forven import quick_screen_rule
from forven.candle_intervals import INTERVAL_TO_MS
from forven.engine_provenance import artifact_data_fingerprint, is_stale_engine_artifact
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


def walk_forward_plan(
    conn: sqlite3.Connection, strategy_id: str, result_id: str, workflow_id: str | None = None,
) -> dict | None:
    """Recover a linked optimizer's original dates, including a scratch replay's output-only link."""
    plan = conn.execute(
        f"""SELECT opt.result_id, CASE WHEN json_valid(opt.output_json)
                    THEN json_extract(opt.output_json,'$.result_id') END AS output_id,
                   br.config_json, CASE WHEN json_valid(w.settings_snapshot_json)
                    THEN json_extract(w.settings_snapshot_json,'$.walk_forward.n_folds') END AS folds
            FROM gauntlet_workflows w
            JOIN gauntlet_steps c ON c.workflow_id=w.id AND c.step_key='confirmation_backtest'
                 AND c.status='passed' AND c.result_id=?
            JOIN gauntlet_steps opt ON opt.workflow_id=w.id AND opt.step_key='validation_optimization'
            LEFT JOIN backtest_results br ON br.strategy_id=w.strategy_id AND br.result_type='optimization'
                 AND br.result_id=COALESCE(NULLIF(opt.result_id,''),CASE WHEN json_valid(opt.output_json)
                    THEN json_extract(opt.output_json,'$.result_id') END) AND {VISIBLE_EVIDENCE_SQL}
            WHERE w.strategy_id=? AND (? IS NULL OR w.id=?)
            ORDER BY w.definition_version DESC,w.created_at DESC LIMIT 1""",
        (result_id, strategy_id, workflow_id, workflow_id),
    ).fetchone()
    if not plan or not (plan["result_id"] or plan["output_id"]):
        return None
    if plan["result_id"] and plan["output_id"] and plan["result_id"] != plan["output_id"]:
        return {}
    config = result_object(plan["config_json"]) or {}
    selection = result_object(config.get("selection_window")) or {}
    validation = result_object(config.get("validation_window")) or {}
    try:
        folds = int(plan["folds"] or 5)
    except (TypeError, ValueError, OverflowError):
        return {}
    return {"start_date": selection.get("start"), "selection_end": selection.get("end"),
            "oos_start": validation.get("start"), "end_date": validation.get("end"), "n_splits": folds}


def wfa_matches_comparison(wfa: dict, comparison: dict) -> bool:
    """Verify actual OOS folds stay inside the reserved comparison dates."""
    start = evidence_timestamp(comparison.get("start"))
    end = evidence_timestamp(comparison.get("end"))
    splits = wfa.get("splits")
    if not (start and end and isinstance(splits, list) and len(splits) == comparison.get("n_splits")):
        return False
    if evidence_timestamp(wfa.get("oos_start")) != start:
        return False
    previous = None
    for split in splits:
        dates = split.get("date_range") if isinstance(split, dict) else None
        if not isinstance(dates, dict):
            return False
        first, last = evidence_timestamp(dates.get("split_at")), evidence_timestamp(dates.get("end"))
        if not (first and last and start <= first < last <= end and (previous is None or previous < first)):
            return False
        previous = last
    return previous == end


def walk_forward_matches_confirmation(
    baseline: sqlite3.Row | dict, config: dict, request: dict, metrics: dict | None = None, *, plan: dict | None = None,
) -> bool:
    """Check the requested holdout, then the actual bars and economics when measured."""
    from forven.strategies.execution_contract import EXECUTION_WARMUP

    contract = config.get("execution_contract")
    if (not isinstance(contract, dict) or contract.get("warmup") != EXECUTION_WARMUP
            or contract.get("regime_gate") is not False or config.get("data_venue") not in (None, "", "canonical")
            or type(request.get("n_splits")) is not int or request["n_splits"] <= 0
            or not baseline["result_id"] or request.get("baseline_result_id") != baseline["result_id"]):
        return False
    pin = config.get("as_of")
    if (pin or request.get("as_of")) and not _same_time(pin, request.get("as_of")):
        return False
    interval = INTERVAL_TO_MS.get(str(baseline["timeframe"]))
    first, last = evidence_timestamp(baseline["start_date"]), evidence_timestamp(baseline["end_date"])
    prefix = evidence_timestamp(request.get("start_date"))
    left, right = evidence_timestamp(request.get("oos_start")), evidence_timestamp(request.get("end_date"))
    if not (interval and first and last and prefix and left and right):
        return False
    if plan is not None:
        chosen = evidence_timestamp(plan.get("selection_end"))
        if (not chosen or not prefix < chosen < left
                or any(not _same_time(request.get(key), plan.get(key)) for key in ("start_date", "oos_start", "end_date"))
                or request.get("n_splits") != plan.get("n_splits")):
            return False
    bar = timedelta(milliseconds=interval)
    if config.get("whole_window") is not True:
        # A replay of a legacy split includes the indicator prefix in its
        # baseline dates. The walk-forward scores all of the optimizer holdout.
        try:
            first += EXECUTION_WARMUP * bar
        except OverflowError:
            return False
        if first != left:
            return False
    # A finer optimizer grid may put the requested edges between two candles.
    if not (prefix < left <= first < last <= right and first - left < bar and right - last < bar):
        return False
    if metrics is None:
        return True
    loaded = evidence_timestamp(metrics.get("start_date"))
    if (not loaded or loaded >= first or metrics.get("execution_contract") != contract
            or metrics.get("timeframe") != baseline["timeframe"]
            or normalize_symbol(metrics.get("symbol")).symbol != normalize_symbol(baseline["symbol"]).symbol
            or metrics.get("trade_mode") != contract.get("trade_mode")
            or ((pin or metrics.get("as_of")) and not _same_time(pin, metrics.get("as_of")))
            or evidence_timestamp(metrics.get("end_date")) != last
            or not wfa_matches_comparison(metrics, {"start": first, "end": last, "n_splits": request.get("n_splits")})):
        return False
    purge, embargo = metrics.get("purge_bars", 0), metrics.get("embargo_bars", 0)
    if any(type(value) is not int or value < 0 for value in (purge, embargo)):
        return False
    previous = None
    for number, fold in enumerate(metrics["splits"], 1):
        dates = fold["date_range"]
        train_start = evidence_timestamp(dates.get("start"))
        train_end = evidence_timestamp(dates.get("train_end"))
        split_at = evidence_timestamp(dates["split_at"])
        training, oos = fold.get("in_sample"), fold.get("out_of_sample")
        if (not train_start or not train_end or not max(loaded, prefix) <= train_start <= train_end < split_at
                or fold.get("split", number) != number or fold.get("warmup_bars", EXECUTION_WARMUP) != EXECUTION_WARMUP
                or fold.get("purge_bars", purge) != purge or fold.get("embargo_bars", embargo) != embargo
                or not isinstance(training, dict) or not isinstance(oos, dict)
                or not _same_time(training.get("start_date"), train_start)
                or not _same_time(training.get("end_date"), train_end)
                or not _same_time(oos.get("start_date"), split_at)
                or not _same_time(oos.get("end_date"), dates["end"])):
            return False
        # Checking only the outer dates lets an interior fold silently skip
        # part of the comparison. Allow just the recorded purge and embargo.
        if (divmod(split_at - train_end, bar) != (purge + 1, timedelta(0))
                or (previous is None and first - train_end != bar)
                or (previous is not None and divmod(train_end - previous, bar) != (embargo, timedelta(0)))):
            return False
        previous = evidence_timestamp(dates["end"])
    hurdle = metrics.get("baseline_hurdle")
    trend = hurdle.get("trend_baseline") if isinstance(hurdle, dict) else None
    if isinstance(trend, dict):
        try:
            cost = round(float(contract["fee_bps"]) + float(contract["slippage_bps"]), 4)
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if trend.get("cost_bps") != cost or trend.get("trade_mode") != contract.get("trade_mode"):
            return False
    return True


@dataclass(frozen=True)
class _ValidationBinding:
    """Provenance of the confirmation and the steps that evaluated it."""

    strategy_id: str
    baseline: sqlite3.Row
    config: dict
    steps: dict[str, sqlite3.Row]
    plan: dict | None = None

    def _bound_walk_forward(self, row: sqlite3.Row) -> bool:
        return (str(row["result_type"]).strip().lower() == "walk_forward"
                and (self.config.get("whole_window") is True or bool(self.config.get("execution_contract")))
                and not is_stale_engine_artifact(self.config))

    def validated_metrics(self, row: sqlite3.Row, job: dict) -> dict | None:
        """None is unrelated. Empty is a current measurement whose proof is broken."""
        bound = self._bound_walk_forward(row)
        if not self.accepts(row, job):
            if bound:
                step = self.steps.get("walk_forward")
                claim = job.get("gauntlet_attempt")
                if step and (step["result_id"] == row["result_id"] or (
                    isinstance(claim, dict) and claim.get("step_id") == step["id"]
                    and claim.get("attempt") == step["attempt_count"]
                )):
                    return {}
            return None
        metrics = result_object(row["metrics_json"]) or {}
        if (bound and not is_nonresult_validation_row(metrics, job)
                and not walk_forward_matches_confirmation(self.baseline, self.config, job["request"], metrics)):
            return {}
        return metrics

    def accepts(self, row: sqlite3.Row, job: dict) -> bool:
        """Identify the job first, including unfinished retries that have no measurements."""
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
            if self._bound_walk_forward(row):
                contract = self.config.get("execution_contract")
                fingerprint = artifact_data_fingerprint(self.config)
                if (not isinstance(contract, dict) or not job.get("params_hash")
                        or job.get("baseline_result_id") != self.baseline["result_id"]
                        or job.get("execution_identity") != contract.get("execution_identity")
                        or job.get("engine_version") != contract.get("engine_version")
                        or (fingerprint and artifact_data_fingerprint(job) != fingerprint)
                        or (job.get("source") == "gauntlet" and not (linked or claim))):
                    return False
                return walk_forward_matches_confirmation(self.baseline, self.config, request, plan=self.plan)
            # Historical diagnostics predate execution contracts and result IDs.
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
    config = result_object(baseline["config_json"]) or {}
    plan = None
    if baseline["workflow_id"] and config.get("execution_contract"):
        plan = walk_forward_plan(conn, strategy_id, baseline["result_id"], baseline["workflow_id"])
    return _ValidationBinding(
        strategy_id, baseline, config, {s["step_key"]: s for s in steps}, plan,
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
    if summary_only and binding and binding.config.get("execution_contract"):
        metrics_sql = f"CASE WHEN LOWER(TRIM(br.result_type))='walk_forward' THEN br.metrics_json ELSE {metrics_sql} END"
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
    interrupted_walk_forward = False
    for row in rows:
        config = result_object(row["config_json"])
        bound = binding is not None and binding._bound_walk_forward(row)
        if config is None and not bound:
            continue
        config = config or {}
        # Workflow-less history remains available for diagnostics. Once a
        # workflow exists, only its confirmation can provide measurements.
        # An outstanding job remains visible to every in-flight check even
        # while its confirmation is missing or being replaced.
        # Keep the other validation ledgers lazy. Only walk-forward requires
        # its measured folds to decide which rows are usable.
        metrics = binding.validated_metrics(row, config) if bound else None
        accepted = metrics is not None if bound else binding and binding.accepts(row, config)
        if baseline is not None and not accepted:
            if validation_job_status(result_object(row["metrics_json"]), config) not in VALIDATION_PENDING_STATUSES:
                continue
        stamp = str(config.get("params_hash") or "").strip()
        if bound and metrics is not None and (not stamp or not current_hash or stamp == current_hash):
            # A broken or incomplete current retry must not revive an older
            # success on a gate that skips non-results.
            if interrupted_walk_forward:
                continue
            if not metrics or is_nonresult_validation_row(metrics, config):
                interrupted_walk_forward = True
                if not metrics and validation_job_status(None, config) not in VALIDATION_PENDING_STATUSES:
                    continue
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
