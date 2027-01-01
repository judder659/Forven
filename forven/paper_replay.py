"""Private, local-only replay of an existing paper admission.

Run only as a subprocess of paper_revalidation. The input profile is opened
read-only. All jobs, scores, trades and workflow state live in a disposable
home. The host accepts only a current, matching, complete admission proof.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.transition_evidence import (
    VISIBLE_BASELINE_SQL,
    VISIBLE_EVIDENCE_SQL,
    is_nonresult_validation_row,
    optimizer_market_matches,
    result_object,
    walk_forward_matches_confirmation,
)


class _Hold(Exception):
    """Only stable, public reason codes cross the worker boundary."""


def _offline(event: str, args: tuple) -> None:
    if event == "socket.getaddrinfo" or (
        event in {"socket.connect", "socket.sendto"}
        and getattr(args[0], "family", None) in {socket.AF_INET, socket.AF_INET6}
    ):
        raise PermissionError("Paper replay uses local history only")
    if event == "open" and isinstance(args[0], (str, bytes)):
        path = os.fsdecode(args[0])
        if os.path.basename(path) == ".env":
            raise FileNotFoundError("No profile environment in paper replay")
        flags = args[2]
        if isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            if not Path(path).resolve().is_relative_to(Path.cwd().resolve()) and path != os.devnull:
                raise PermissionError("Only scratch writes are allowed")


def _insert(conn: sqlite3.Connection, table: str, record: dict) -> None:
    keys = list(record)
    conn.execute(
        f"INSERT INTO {table} ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
        tuple(record.values()),
    )


def _trial_history(origin: sqlite3.Connection, scratch: sqlite3.Connection, strategy: dict, config: dict) -> None:
    """Carry over real sibling trials for selection bias, without duplicating full histories."""
    from datetime import datetime, timedelta, timezone

    from forven.gauntlet.deflated_sharpe import _base_asset, _judgeable_trade_count
    from forven.strategy_diversity import infer_strategy_family

    robustness = config["robustness_thresholds"]
    if not robustness.get("dsr_swarm_trials_enabled", True):
        return
    family = infer_strategy_family(strategy["type"], strategy["runtime_type"], strategy["name"])
    asset = _base_asset(strategy["symbol"])
    if family in ("", "other") or not asset:
        return
    days = int(robustness.get("dsr_swarm_lookback_days", 90))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(0, days))).isoformat()
    candidates = {
        row["id"]: dict(row)
        for row in origin.execute(
            """SELECT id,type,runtime_type,name,symbol,status_reason,source,origin_agent_id,
                      dropzone_session_id,stage,stage_changed_at,updated_at,created_at
               FROM strategies WHERE stage IN ('rejected','archived') AND
                 (?<=0 OR COALESCE(stage_changed_at,updated_at,created_at)>=?)""", (days, cutoff),
        )
        if _base_asset(row["symbol"]) == asset
        and infer_strategy_family(row["type"], row["runtime_type"], row["name"]) == family
    }
    ids = list(candidates)
    # DSR needs one judgeable backtest per failed sibling, not its entire ledger.
    floor = max(1, int(config["quick_screen"]["min_trades"]))
    for offset in range(0, len(ids), 400):
        batch = ids[offset:offset + 400]
        for raw in origin.execute(
            f"""SELECT result_id,strategy_id,metrics_json,config_json FROM backtest_results br
                WHERE strategy_id IN ({','.join('?' for _ in batch)}) AND {VISIBLE_BASELINE_SQL}""", batch,
        ):
            sid = raw["strategy_id"]
            if sid not in candidates or _judgeable_trade_count(result_object(raw["metrics_json"]) or {}) < floor:
                continue
            _insert(scratch, "strategies", candidates.pop(sid))
            _insert(scratch, "backtest_results", dict(raw))


def _scored_window(inputs: dict, validation: dict) -> None:
    """Never score legacy warm-up rows or enlarge the approved OOS interval."""
    from datetime import timedelta

    from forven.market_data import INTERVAL_TO_MS
    from forven.strategies.execution_contract import EXECUTION_WARMUP
    from forven.transition_evidence import evidence_timestamp

    contract = inputs["contract"]
    bar_ms = INTERVAL_TO_MS.get(contract["timeframe"])
    timestamps = [evidence_timestamp(x) for x in (
        validation.get("start"), validation.get("end"), inputs["start"], inputs["end"],
        inputs["oos_start"], inputs["oos_end"],
    )]
    if not bar_ms or not all(timestamps) or contract.get("warmup") != EXECUTION_WARMUP:
        raise _Hold("missing_history")
    left, right, start, end, oos_start, oos_end = timestamps
    bar = timedelta(milliseconds=bar_ms)
    # An optimizer on a finer grid can start between two bars of this strategy.
    # Only the first complete bar inside the holdout may begin evaluation.
    if not (left <= oos_start < oos_end == end <= right and right - end < bar):
        raise _Hold("missing_history")
    if inputs["whole_window"]:
        if not (oos_start - left < bar and oos_start - start in {timedelta(0), EXECUTION_WARMUP * bar}):
            raise _Hold("missing_history")
        # Older confirmations dated the empty in-sample leg with the
        # indicator prefix. Only that exact prefix can be discarded.
        if inputs["is_start"] is not None or inputs["is_end"] is not None:
            if (evidence_timestamp(inputs["is_start"]) != start
                    or oos_start - start != EXECUTION_WARMUP * bar
                    or evidence_timestamp(inputs["is_end"]) != oos_start - bar):
                raise _Hold("missing_history")
    else:
        # A legacy IS/OOS split used the warm-up in IS, never in scored OOS.
        first = evidence_timestamp(inputs["is_start"])
        last = evidence_timestamp(inputs["is_end"])
        if (first != start or last is None or not start <= last < oos_start
                or last + bar != oos_start or start + EXECUTION_WARMUP * bar != left):
            raise _Hold("missing_history")


def _same_window(inputs: dict, baseline: sqlite3.Row) -> bool:
    from forven.transition_evidence import evidence_timestamp

    cfg = result_object(baseline["config_json"]) or {}
    metrics = result_object(baseline["metrics_json"]) or {}
    out = metrics.get("out_of_sample") or metrics
    ins = metrics.get("in_sample") or {}
    if not isinstance(out, dict) or not isinstance(ins, dict):
        return False
    whole = inputs["whole_window"]
    # _scored_window checked the historical prefix. The current engine
    # reports no in-sample dates or trades for a whole-window confirmation.
    if whole and (ins.get("start_date") is not None or ins.get("end_date") is not None
                  or ins.get("total_trades", 0) != 0):
        return False
    expected = inputs["oos_start"] if whole else inputs["start"]
    if not whole and any(evidence_timestamp(ins.get(field)) != evidence_timestamp(inputs[key])
                         for field, key in (("start_date", "is_start"), ("end_date", "is_end"))):
        return False
    return (
        (cfg.get("whole_window") is True) == inputs["whole_window"] and cfg.get("as_of") == inputs["as_of"]
        and all(evidence_timestamp(a) == evidence_timestamp(b) for a, b in [
            (baseline["start_date"], expected), (baseline["end_date"], inputs["end"]),
            (out.get("start_date"), inputs["oos_start"]), (out.get("end_date"), inputs["oos_end"]),
        ])
    )


def _copy_trades(row: sqlite3.Row, folder: Path) -> bool:
    """Copy only the bounded, verified trade pair and its scored equity ledger."""
    from forven.config import repo_results_dir
    from forven.paper_revalidation import _replay_manifest
    from forven.result_artifacts import open_result_file, write_artifact

    limit = 8 * 1024**2
    try:
        files = _replay_manifest(row)
        metrics = result_object(row["metrics_json"]) or {}
        copies = {}
        for suffix, digest in files.items():
            name = f"{row['result_id']}_{suffix}.json"
            with open(folder / name, "rb", opener=open_result_file) as fh:
                if os.fstat(fh.fileno()).st_size > limit:
                    return False
                data = fh.read(limit + 1)
            if len(data) > limit or hashlib.sha256(data).hexdigest() != digest:
                return False
            if suffix != "equity":
                trades = json.loads(data)
                portion = "out_of_sample" if suffix == "trades" else "in_sample"
                section = metrics.get(portion) or {}
                expected = section.get("total_trades", 0) if isinstance(section, dict) else None
                if (type(expected) is not int or not isinstance(trades, list) or len(trades) != expected
                        or not all(isinstance(t, dict) for t in trades)):
                    return False
            copies[name] = data.decode("utf-8")
        destination = repo_results_dir()
        destination.mkdir(parents=True, exist_ok=True)
        for name, text in copies.items():
            write_artifact(destination, name, text)
    except (OSError, ValueError, TypeError, RecursionError):
        return False
    return True


def _reuse(
    origin: sqlite3.Connection, scratch: sqlite3.Connection, inputs: dict, strategy: dict, results: Path,
    optimizer: dict, config: dict, stamps: dict,
) -> None:
    """Reuse only current, matching, visible evidence. Never reuse an old verdict alone."""
    from forven.data_provenance import artifact_data_fingerprint, is_stale_data_artifact
    from forven.paper_revalidation import _result_stamp
    from forven.robustness.engine import _validation_params_hash
    from forven.robustness.models import (
        CostStressBody, MonteCarloBody, ParamJitterBody, RegimeSplitBody, WalkForwardBody,
    )
    from forven.strategies.live_revalidation import validated_contract
    from forven.symbols import normalize_symbol

    sid = strategy["id"]
    for baseline in origin.execute(
        f"""SELECT br.* FROM backtest_results br WHERE br.strategy_id=? AND {VISIBLE_BASELINE_SQL}
            AND json_valid(br.config_json) AND json_extract(br.config_json,'$.engine_version')=?
            ORDER BY julianday(br.created_at) DESC,br.rowid DESC LIMIT 32""", (sid, BACKTEST_ENGINE_VERSION),
    ):
        if not _same_window(inputs, baseline):
            continue
        try:
            contract = validated_contract(
                strategy, baseline, admission={"created_at": inputs["admitted_at"]}, require_fresh=True,
            )
        except (TypeError, ValueError, KeyError):
            continue
        if (contract == {**inputs["contract"], "engine_version": BACKTEST_ENGINE_VERSION}
                and artifact_data_fingerprint(result_object(baseline["config_json"]))
                and _copy_trades(baseline, results)):
            break
    else:
        return
    rid = baseline["result_id"]
    _insert(scratch, "backtest_results", dict(baseline))
    stamps[rid] = _result_stamp(baseline)
    wf = config["walk_forward"]
    common = dict(strategy_id=sid, symbol=strategy["symbol"], timeframe=strategy["timeframe"], as_of=inputs["as_of"])
    expected = {
        "walk_forward": WalkForwardBody(
            **common, baseline_result_id=rid, n_splits=int(wf.get("n_folds") or 5),
            train_ratio=float(wf.get("in_sample_pct") or 0.7),
            start_date=optimizer["selection_window"]["start"], end_date=optimizer["validation_window"]["end"],
            oos_start=optimizer["validation_window"]["start"],
        ),
        "cost_stress": CostStressBody(**common, baseline_result_id=rid),
        "monte_carlo": MonteCarloBody(result_id=rid),
        "param_jitter": ParamJitterBody(strategy_id=sid, result_id=rid, as_of=inputs["as_of"]),
        "regime_split": RegimeSplitBody(result_id=rid),
    }
    for record in origin.execute(
        f"""SELECT br.* FROM backtest_results br WHERE br.strategy_id=? AND {VISIBLE_EVIDENCE_SQL}
            AND br.result_type IN ('walk_forward','cost_stress','monte_carlo','param_jitter','regime_split')
            AND julianday(br.created_at)>=julianday(?) ORDER BY julianday(br.created_at) DESC,br.rowid DESC""",
        (sid, baseline["created_at"]),
    ):
        kind, cfg = record["result_type"], result_object(record["config_json"]) or {}
        if kind not in expected or cfg.get("request") != expected[kind].model_dump(mode="json"):
            continue
        del expected[kind]  # Do not search behind a newer failure for an older pass.
        metrics = result_object(record["metrics_json"]) or {}
        if (not metrics or is_nonresult_validation_row(metrics, cfg)
                or cfg.get("engine_version") != BACKTEST_ENGINE_VERSION or cfg.get("status") != "succeeded"
                or cfg.get("execution_identity") != contract["execution_identity"]
                or not cfg.get("params_hash") or cfg["params_hash"] != _validation_params_hash(strategy["params"], kind)
                or not artifact_data_fingerprint(cfg) or is_stale_data_artifact(cfg, record["symbol"], record["timeframe"])):
            continue
        if kind == "walk_forward" and (
            cfg.get("baseline_result_id") != rid
            or record["timeframe"] != baseline["timeframe"]
            or normalize_symbol(record["symbol"]).symbol != normalize_symbol(baseline["symbol"]).symbol
            or not walk_forward_matches_confirmation(
                baseline, result_object(baseline["config_json"]) or {}, cfg["request"], metrics,
            )
        ):
            continue
        _insert(scratch, "backtest_results", dict(record))
        stamps[record["result_id"]] = _result_stamp(record)


def _project(
    origin: sqlite3.Connection, inputs: dict, config: dict, results: Path, stamps: dict,
) -> tuple[dict, str]:
    """Copy only strategy code inputs, actual trial history and sealed decisions."""
    from forven.backtest_publication import strategy_snapshot
    from forven.db import get_db

    sid = inputs["strategy_id"]
    row = origin.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
    if not row or strategy_snapshot(dict(row)) != inputs["snapshot"]:
        raise _Hold("strategy_changed")
    fields = (
        "id", "name", "type", "runtime_type", "symbol", "timeframe", "params", "definition_json", "sandbox_only", "compatible_regimes",
        "source", "source_ref", "origin_agent_id", "dropzone_session_id", "created_at", "stage_changed_at",
    )
    strategy = {k: row[k] for k in fields if k in row.keys()}
    strategy.update(stage="gauntlet", status="gauntlet", metrics="{}")
    # A separate scratch workflow must never choose, improve, or apply parameters.
    # Keep the optimizer whose untouched window produced the approved confirmation.
    optimizers = origin.execute(
        f"""SELECT DISTINCT br.result_id,br.symbol,br.config_json,br.metrics_json FROM gauntlet_steps confirmation
            JOIN gauntlet_workflows w ON w.id=confirmation.workflow_id
            JOIN gauntlet_steps opt ON opt.workflow_id=w.id AND opt.step_key='validation_optimization'
            JOIN backtest_results br ON br.strategy_id=w.strategy_id AND br.result_id=opt.result_id
            WHERE w.strategy_id=? AND confirmation.step_key='confirmation_backtest'
              AND confirmation.result_id=? AND confirmation.status='passed'
              AND opt.status='passed' AND br.result_type='optimization' AND {VISIBLE_EVIDENCE_SQL}
            LIMIT 2""", (sid, inputs["result_id"]),
    ).fetchall()
    if len(optimizers) != 1:
        raise _Hold("missing_history")
    optimizer = optimizers[0]
    ocfg = result_object(optimizer["config_json"])
    measured = result_object(optimizer["metrics_json"])
    if not ocfg or not measured or is_nonresult_validation_row(measured, ocfg):
        raise _Hold("missing_history")
    # Cached and legacy split confirmations need the same market proof as a
    # new confirmation, even when these paths skip the normal Gauntlet task.
    if not optimizer_market_matches(strategy["symbol"], optimizer["symbol"], ocfg):
        raise _Hold("optimizer_market")
    validation = ocfg.get("validation_window") or {}
    from forven.gauntlet.tasks import _selection_precedes_holdout

    if not _selection_precedes_holdout(ocfg.get("selection_window") or {}, validation):
        raise _Hold("missing_history")
    _scored_window(inputs, validation)
    with get_db() as scratch:
        _insert(scratch, "strategies", strategy)
        _trial_history(origin, scratch, strategy, config)
        _reuse(origin, scratch, inputs, strategy, results, ocfg, config, stamps)
        for historical in origin.execute(
            """SELECT result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,
                      metrics_json,config_json,created_at,deleted_at
               FROM backtest_results WHERE strategy_id=? AND result_type IN ('optimization','holdout')
               ORDER BY rowid""", (sid,),
        ):
            _insert(scratch, "backtest_results", dict(historical))
        for trash in origin.execute(
            """SELECT t.* FROM backtest_result_trash t JOIN backtest_results b USING(result_id)
               WHERE b.strategy_id=? AND b.result_type IN ('optimization','holdout')""", (sid,),
        ):
            _insert(scratch, "backtest_result_trash", dict(trash))
        # Keep fresh interval proofs. The actual sweep gate validates market,
        # parameters, data and source before deciding what still has to run.
        for interval in origin.execute(
            f"""SELECT br.* FROM backtest_results br WHERE br.strategy_id=? AND {VISIBLE_EVIDENCE_SQL}
                AND br.result_type='timeframe_coverage' AND json_valid(br.config_json)
                AND json_extract(br.config_json,'$.engine_version')=?""", (sid, BACKTEST_ENGINE_VERSION),
        ):
            _insert(scratch, "backtest_results", dict(interval))
    return strategy, optimizer["result_id"]


def _confirmation(
    inputs: dict, row: dict, optimizer: str, *, profile_trials: int = 0,
) -> tuple[dict, str, dict, dict]:
    from forven.db import get_db
    from forven.gauntlet import tasks, worker
    from forven.gauntlet.settings import build_settings_snapshot
    from forven.gauntlet.store import create_or_get_workflow
    from forven.strategies.execution_contract import contract_error

    workflow = create_or_get_workflow(
        strategy_id=row["id"], created_by="paper_engine_revalidation", settings_snapshot=build_settings_snapshot(),
    )
    if inputs["as_of"]:
        workflow["created_at"] = inputs["as_of"]
    if tasks._workflow_as_of(workflow) != inputs["as_of"]:
        raise _Hold("strategy_changed")
    w = workflow["id"]
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET status='running' WHERE id=?", (w,))
        conn.execute(
            """UPDATE gauntlet_steps SET output_json=? WHERE workflow_id=? AND step_key='validation_optimization'""",
            (json.dumps({"result_id": optimizer}), w),
        )
        conn.execute(
            """UPDATE gauntlet_steps SET status='running',attempt_count=1,started_at=updated_at
               WHERE workflow_id=? AND step_key='confirmation_backtest'""", (w,),
        )
        step = dict(conn.execute(
            "SELECT * FROM gauntlet_steps WHERE workflow_id=? AND step_key='confirmation_backtest'", (w,),
        ).fetchone())
    selection, validation = tasks._workflow_optimization_windows(workflow)
    if not tasks._selection_precedes_holdout(selection, validation):
        raise _Hold("missing_history")
    _scored_window(inputs, validation)
    # Authorize only this pre-verified pair of historical windows in this
    # scratch process. No database flag or creator name grants the exception.
    workflow["_paper_replay_windows"] = (optimizer, selection, {
        key: value for key, value in validation.items() if key != "minimum_validation_bars"
    })
    workflow["_paper_replay_coverage_window"] = {"start": inputs["oos_start"], "end": inputs["oos_end"]}
    if tasks._data_quality_block(row["symbol"], row["timeframe"], 1,
                                 start=validation["start"], end=validation["end"]):
        raise _Hold("missing_data")
    with get_db() as conn:
        cached = conn.execute(
            "SELECT result_id FROM backtest_results WHERE strategy_id=? AND result_type='backtest'", (row["id"],),
        ).fetchone()
    with worker.validation_attempt(step):
        if cached:
            rid = cached["result_id"]
        elif inputs["whole_window"]:
            out = tasks.run_confirmation_backtest(workflow, step)
            if out.get("status") != "passed":
                if out.get("completed_confirmation"):
                    raise _Hold("intervals")
                raise _Hold(_test_hold("confirmation", out))
            rid = out["result_id"]
        else:
            from forven.api_core import BacktestSubmitBody

            # Legacy split confirmations include 210 warm-up bars in IS.
            # Reproduce that split and verify both exact scored boundaries.
            try:
                out = tasks._submit_backtest(BacktestSubmitBody(
                    strategy_id=row["id"], strategy_name=row["name"], symbol=row["symbol"],
                    timeframe=row["timeframe"], params=json.loads(row["params"]),
                    start=inputs["start"], end=inputs["end"], as_of=inputs["as_of"], whole_window=False,
                ))
            except Exception as exc:
                raise _Hold(_test_hold("confirmation", tasks._classify_exception(exc))) from None
            if not isinstance(out, dict) or out.get("error") or not out.get("result_id"):
                raise _Hold("runtime")
            rid = out.get("result_id")
        if cached or not inputs["whole_window"]:
            coverage = tasks._complete_timeframe_coverage(workflow, row, validation)
            if coverage["status"] != "passed":
                raise _Hold("intervals")
    with get_db() as conn:
        result = conn.execute(
            f"SELECT * FROM backtest_results br WHERE result_id=? AND strategy_id=? AND {VISIBLE_BASELINE_SQL}",
            (rid, row["id"]),
        ).fetchone()
        if not result:
            raise _Hold("confirmation")
        cfg = result_object(result["config_json"]) or {}
        contract = cfg.get("execution_contract") or {}
        if (contract_error(row, contract)
                or contract != {**inputs["contract"], "engine_version": BACKTEST_ENGINE_VERSION}):
            raise _Hold("strategy_changed")
        if cfg.get("engine_version") != BACKTEST_ENGINE_VERSION or not _same_window(inputs, result):
            raise _Hold("missing_history")
        metrics = result_object(result["metrics_json"])
        if not metrics or is_nonresult_validation_row(metrics, cfg):
            raise _Hold("confirmation")
        conn.execute("UPDATE strategies SET metrics=? WHERE id=?", (result["metrics_json"], row["id"]))
        # Transfer the original comparison count only after verifying this
        # replay's exact execution contract and dates. Never rerun selection.
        output: dict = {"result_id": rid}
        if profile_trials:
            output["execution_profile_selection"] = {
                "skipped": True, "reason": "replayed admitted profile",
                "selection": {"n_alternatives": profile_trials},
            }
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed',result_id=?,output_json=? WHERE id=?""",
            (rid, json.dumps(output), step["id"]),
        )
    return workflow, rid, contract, metrics


def _test_hold(kind: str, outcome: dict) -> str:
    """A sparse sample cannot be repaired by downloading the same bars again."""
    if kind == "walk_forward" and outcome.get("reason_code") == "wfa_both_reject":
        return "wfa_both_reject"
    if outcome.get("reason_code") in {"invalid_strategy_code", "runtime_unloadable"}:
        return "implementation"
    if outcome.get("reason_code") == "insufficient_evidence":
        return {
            "regime_split": "regime_coverage",
            "walk_forward": "fold_coverage",
        }.get(kind, "sample_insufficient")
    if outcome.get("status") == "failed_gate":
        return "confirmation" if kind == "confirmation" else "robustness"
    if outcome.get("status") == "blocked_operator":
        return "operator_review"
    if outcome.get("status") == "blocked_data":
        return "missing_data"
    if kind == "confirmation" or outcome.get("status") == "blocked_runtime" or outcome.get("retryable"):
        return "runtime"
    return "robustness"


def _battery(workflow: dict, required: set[str]) -> dict:
    from forven.gauntlet import tasks

    steps = {
        "walk_forward": tasks.run_walk_forward,
        "monte_carlo": tasks.run_monte_carlo,
        "cost_stress": tasks.run_cost_stress,
        "param_jitter": tasks.run_parameter_jitter,
        "regime_split": tasks.run_regime_split,
    }
    if not required or not required <= steps.keys():
        raise _Hold("operator_review")
    from forven.db import get_db

    with get_db() as conn:
        reused = {r["result_type"]: r for r in conn.execute(
            "SELECT * FROM backtest_results WHERE strategy_id=?", (workflow["strategy_id"],),
        ) if r["result_type"] in steps}
    measured = {}
    for kind, step in steps.items():
        if kind in reused:
            saved = reused[kind]
            response = {**json.loads(saved["metrics_json"]), "persisted_result_id": saved["result_id"]}
            key = "parameter_jitter" if kind == "param_jitter" else kind
            out = tasks._robustness_outcome(key, response, required_tests=tasks._required_tests(workflow))
        else:
            out = step(workflow, {})
        if out.get("status") != "passed":
            raise _Hold(_test_hold(kind, out))
        evidence = tasks._load_result_payload(out.get("result_id"))
        if (out.get("non_required_failure") and not out.get("recorded_at_paper_door")) or not evidence:
            if kind in required:
                raise _Hold("unverified_test")
            continue
        cfg = evidence.get("config") or {}
        metrics = evidence.get("metrics") or {}
        if (evidence.get("strategy_id") != workflow["strategy_id"] or evidence.get("result_type") != kind
                or not metrics or is_nonresult_validation_row(metrics, cfg)
                or cfg.get("engine_version") != BACKTEST_ENGINE_VERSION):
            raise _Hold("unverified_test")
        measured[kind] = {
            "engine_version": cfg["engine_version"], "measured": True, "result_id": evidence["result_id"],
            "verdict": str(out.get("verdict") or "")[:32],
        }
        if kind == "walk_forward":
            # The paper decision may accept enough positive periods despite
            # excessive deterioration. Preserve the actual grade before the
            # temporary result disappears. This receipt remains paper-only.
            from forven.policy import _validation_row_to_verdict_payload

            vote = _validation_row_to_verdict_payload(kind, metrics, cfg)
            measured[kind].update(
                raw_verdict=str(metrics.get("verdict") or "").strip().upper()[:32],
                rescued_by_fold_pass_rate=out.get("rescued_by_fold_pass_rate") is True,
                folds=vote.get("folds"), pass_rate=vote.get("pass_rate"),
            )
        # This disposable workflow does not dispatch the regular worker.
        # Bind the exact measured result here, including cached jobs whose
        # dispatch IDs belong to the original database.
        with get_db() as conn:
            conn.execute(
                """UPDATE gauntlet_steps SET status='passed', result_id=?
                   WHERE workflow_id=? AND step_key=?""",
                (evidence["result_id"], workflow["id"], "parameter_jitter" if kind == "param_jitter" else kind),
            )
    return measured


def _blocked_by_baseline_funding(strategy_id: str, reason: object, tests: dict, config: dict) -> bool:
    """Only the exact enforced measurement failure is a repairable data hold."""
    if (getattr(reason, "reason_code", None) != "missing_evidence"
            or getattr(reason, "validation_steps", None) != ("walk_forward",)):
        return False
    from forven.baseline_hurdle import baseline_hurdle_gate_reason
    from forven.gauntlet.tasks import _load_result_payload

    record = _load_result_payload((tests.get("walk_forward") or {}).get("result_id"))
    if record.get("strategy_id") != strategy_id or record.get("result_type") != "walk_forward":
        return False
    metrics = record.get("metrics") or {}
    baseline = metrics.get("baseline_hurdle")
    return (
        isinstance(baseline, dict)
        and baseline.get("measurement_error") == "incomplete funding for scored trend baseline holds"
        and baseline_hurdle_gate_reason(metrics, config.get("gauntlet"), stage="paper") == str(reason)
    )


def _gate_hold(reason: object, comparisons: list[dict]) -> str:
    """Keep a measured shortfall distinct from an inconclusive or unavailable test."""
    code = str(getattr(reason, "reason_code", ""))
    negative = {r["metric"] for r in comparisons if r.get("passed") is False and not r.get("advisory")}
    if code.startswith("holdout"):
        return "holdout_review"
    if code in {"invalid_strategy_code", "runtime_unloadable"}:
        return "implementation"
    if "source" in code or "divergence" in code:
        return "source"
    if getattr(reason, "validation_steps", None) == ("timeframe_sweep",):
        return "intervals"
    if code == "wfa_window_insufficient":
        return "fold_coverage"
    if code in {"missing_evidence", "dsr_unavailable", "artifacts_pending", "no_metrics_error"}:
        return "unverified_test"
    if code == "sharpe_reject" and "deflated_sharpe" in negative:
        return "insufficient_confidence"
    if code == "robustness_reject" and "stressed_sharpe" in negative:
        return "cost_stress"
    if code in {"insufficient_trades", "zero_trade"}:
        return "sample_insufficient"
    if code in {"drawdown_reject", "return_reject", "profit_factor_reject", "sharpe_reject", "win_rate_reject",
                "wfa_both_reject"}:
        return code
    return "robustness"


def _battery_after_confirmation(workflow: dict, metrics: dict, config: dict, required: set[str]) -> dict:
    """Avoid simulating a known hold. Passing still requires the full, independent gate below."""
    from forven import policy

    if issue := policy.paper_confirmation_issue(metrics, config):
        code = _gate_hold(issue, []) if getattr(issue, "reason_code", None) else "confirmation"
        scored = policy.confirmation_summary(metrics)
        if (code not in {"sample_insufficient", "unverified_test"}
                and (metrics.get("funding_complete") is False or scored.get("funding_complete") is False)):
            # A cost gap can change a measured outcome. Never call that a proven loss.
            raise _Hold("missing_data")
        raise _Hold(code)
    return _battery(workflow, required)


def run_in_scratch(inputs: dict) -> dict:
    """Run one fixed-window backtest through the normal writer inside the offline worker."""
    from forven.api_models import BacktestSubmitBody
    from forven.db import get_db
    from forven.gauntlet.tasks import _submit_backtest

    strategy, contract = inputs["strategy"], inputs["contract"]
    with get_db() as conn:
        _insert(conn, "strategies", dict(strategy, stage="gauntlet", status="gauntlet", metrics="{}"))
    result = _submit_backtest(BacktestSubmitBody(
        strategy_id=strategy["id"], symbol=strategy["symbol"], whole_window=True,
        start=inputs["start"], end=inputs["end"], as_of=inputs["as_of"],
        **{k: contract[k] for k in ("timeframe", "leverage", "initial_capital", "fee_bps", "slippage_bps", "trade_mode")},
    ))
    return {"reason_code": "comparison", "result_id": result["result_id"]}


def replay(inputs: dict, source: Path, results: Path) -> dict:
    from forven import policy
    from forven.config import FORVEN_DB, repo_results_dir
    from forven.db import get_db, init_db
    from forven.paper_revalidation import _fingerprint, _selection_history
    from forven.strategies.registry import discover_for_single_module

    home = Path.cwd().resolve()
    if not Path(FORVEN_DB).resolve().is_relative_to(home) or not repo_results_dir().resolve().is_relative_to(home):
        raise _Hold("runtime")
    if Path(FORVEN_DB).exists() or source.resolve().is_relative_to(home):
        raise _Hold("runtime")
    init_db()
    with get_db() as conn:
        for k, v in inputs["policy"].items():
            conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES (?,?)", (k, json.dumps(v, allow_nan=False)))
    config = policy.load_pipeline_config()
    identity = inputs["contract"]["execution_identity"]
    module = str(identity.get("module") or "")
    name = module.rsplit(".", 1)[-1]
    if not name.isidentifier():
        raise _Hold("strategy_changed")
    # Only load the accepted custom module. Imported code remains sandboxed.
    package = "custom" if module.startswith("forven.strategies.custom.") else "imported"
    discover_for_single_module(name, package)
    if inputs.get("purpose") == "peer_comparison":
        return run_in_scratch(inputs)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as origin:
        origin.row_factory = sqlite3.Row
        origin.execute("PRAGMA query_only=ON")
        origin.execute("BEGIN")
        stamps: dict[str, str] = {}
        history = _selection_history(origin, inputs["strategy_id"], inputs["result_id"])
        if history is None or history[0] != inputs.get("selection_digest"):
            raise _Hold("missing_history")
        profiles = history[1]
        row, optimizer = _project(origin, inputs, config, results, stamps)
    # Do not retain the input DB handle while executing any strategy code.
    workflow, result_id, contract, metrics = _confirmation(inputs, row, optimizer, profile_trials=profiles)
    required = policy._required_battery(config["gauntlet"])
    from forven.robustness.engine import replay_search_dimensions

    with replay_search_dimensions():
        tests = _battery_after_confirmation(workflow, metrics, config, required)
    from forven.pipeline_comparisons import capture

    with capture() as comparisons:
        ok, reason = policy.evaluate_promotion(
            row["id"], "gauntlet", "paper", dry_run=True, record_rejection=False,
        )
    if not ok:
        if _blocked_by_baseline_funding(row["id"], reason, tests, config):
            raise _Hold("missing_data")
        raise _Hold(_gate_hold(reason, comparisons))
    return {
        "reason_code": "passed", "admitted": True, "result_id": result_id, "contract": contract,
        "comparisons": comparisons, "reused": stamps,
        "fingerprint": _fingerprint(inputs), "required": sorted(required), "tests": tests,
    }


def main() -> None:
    if not os.environ.get("FORVEN_HOME") or Path.cwd().resolve() != Path(os.environ["FORVEN_HOME"]).resolve():
        raise SystemExit(2)
    if hasattr(os, "nice"):
        os.nice(12)
    sys.addaudithook(_offline)
    request = Path("request.json")
    payload = json.loads(request.read_text(encoding="utf-8"))
    if not payload.get("launch_id") or payload["launch_id"] != os.environ.pop("FORVEN_PAPER_REPLAY_ID", None):
        raise SystemExit(2)
    request.unlink()
    from forven.market_data import local_market_replay

    try:
        with local_market_replay():
            result = replay(payload["inputs"], Path(payload["source"]), Path(payload["results"]))
    except _Hold as held:
        result = {"reason_code": str(held)}
    Path("response.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
