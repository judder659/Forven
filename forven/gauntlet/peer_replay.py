"""Comparison-only replay of frozen peer settings. Never issue execution receipts."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.paper_revalidation import _fingerprint, _policy, _replay_manifest, _run_isolated
from forven.research_holdout import protected_cutoff
from forven.strategies.execution_contract import accepted_for_stage, contract_error
from forven.transition_evidence import VISIBLE_BASELINE_SQL, evidence_timestamp

log = logging.getLogger(__name__)


def retain(home: Path, result_id: str, destination: Path) -> dict:
    """Keep only the original writer's verified bytes outside the disposable profile."""
    from contextlib import closing
    from forven.result_artifacts import open_result_file, write_artifact
    from forven.gauntlet.portfolio_series import FileRevision

    with closing(sqlite3.connect((home / "forven.db").as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        result = conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (result_id,)).fetchone()
        if result is None or result["deleted_at"]:
            raise ValueError("missing_replay")
        files = _replay_manifest(result)
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    for suffix, digest in files.items():
        name = f"{result_id}_{suffix}.json"
        source = FileRevision.inspect(str(home / "results" / name), digest)
        with open(source.path, "rb", opener=open_result_file) as stream:
            payload = stream.read()
        source.check_unchanged()
        write_artifact(destination, name, payload.decode("utf-8"))
        FileRevision.inspect(str(destination / name), digest)
    return dict(result)


def generate(inputs: dict, data_dir: Path, destination: Path) -> dict:
    proof = _run_isolated(inputs, str(destination), data_dir, retain_to=destination)
    if not proof.get("comparison"):
        raise ValueError(proof.get("reason_code", "replay_failed"))
    return proof["comparison"]


def directory(conn: sqlite3.Connection) -> Path:
    profile = conn.execute("PRAGMA database_list").fetchone()[2]
    if not profile:
        raise ValueError("missing_profile")
    return Path(profile).with_name(Path(profile).name + ".peer-comparisons")


def _check_result(inputs: dict, result: dict) -> dict:
    """No selection, substitution, window changes or new execution permissions."""
    cfg = json.loads(result["config_json"])
    contract = {**inputs["contract"], "engine_version": BACKTEST_ENGINE_VERSION}
    if (result["strategy_id"] != inputs["strategy_id"] or result["deleted_at"]
            or result["start_date"] != inputs["start"] or result["end_date"] != inputs["end"]
            or cfg.get("as_of") != inputs["as_of"] or cfg.get("whole_window") is not True
            or cfg.get("what_if") or cfg.get("offline_example") or cfg.get("data_venue")
            or cfg.get("execution_contract") != contract
            or (inputs["scored_input"] and inputs["scored_input"] != cfg.get("scored_input_sha256"))):
        raise ValueError("changed_replay")
    metrics = json.loads(result["metrics_json"])
    if any(metrics.get(key) != value for key, value in inputs["baseline"].items()):
        raise ValueError("changed_baseline")
    _replay_manifest(result)
    return {"contract": contract, "scored_binding": cfg["scored_artifacts"]["binding"]}


def _create(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS gauntlet_peer_evidence (
        strategy_id TEXT PRIMARY KEY, source TEXT NOT NULL, result_json TEXT, receipt TEXT,
        reason TEXT, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")


def blocked_fit(payload: dict) -> dict:
    """Recognize legacy workflow holds too. A measured rejection always takes priority."""
    if not isinstance(payload, dict):
        return {}
    snapshot = payload.get("gauntlet_status")
    fit = snapshot.get("portfolio_fit") if isinstance(snapshot, dict) else None
    if (payload.get("reason_code") in ("missing_evidence", "peer_coverage")
            and isinstance(fit, dict) and fit.get("reason") == "incomplete_peer_coverage"
            and fit.get("blocking") is True and fit.get("verdict") is None
            and isinstance(fit.get("coverage"), dict) and isinstance(fit.get("exclusions"), dict)
            and not payload.get("validation_reruns")):
        return fit
    return {}


def message(fit: dict) -> str:
    matched, total = fit.get("matched_peer_count", 0), fit.get("peer_count", 0)
    if fit.get("exclusions"):
        return f"Peer comparison blocked · {matched}/{total} matched. Check peer reports and execution settings."
    return f"Peer comparison blocked · {matched}/{total} matched. Check overlapping days and return variation."


def changed(fit: dict, peers: set[str], revisions: dict[str, str]) -> bool:
    if peers != set(fit.get("coverage") or {}):
        return True
    if len(revisions) < len(peers):
        return False
    previous = fit.get("projection_revisions") or {}
    return any(previous.get(sid) != rev for sid, rev in revisions.items())


def pending(conn: sqlite3.Connection) -> list[str]:
    from forven.gauntlet.queries import ACTIVE_WORKFLOW_SQL, STEP_STATUS_SCAN_SQL

    rows = conn.execute(
        f"""SELECT st.error_json FROM {STEP_STATUS_SCAN_SQL}
            JOIN gauntlet_workflows w ON w.id=st.workflow_id JOIN strategies s ON s.id=w.strategy_id
            WHERE st.status='blocked_runtime' AND st.step_key='paper_promotion_gate'
            AND {ACTIVE_WORKFLOW_SQL} AND json_valid(st.error_json)""",
    )
    ids: set[str] = set()
    for row in rows:
        fit = blocked_fit(json.loads(row[0]))
        ids.update(sid for sid, reason in (fit.get("exclusions") or {}).items()
                   if reason in {"missing_bound_result", "missing_scored_artifacts", "missing_execution_binding"})
    if not ids:
        return []
    _create(conn)
    recent = conn.execute(
        "SELECT strategy_id FROM gauntlet_peer_evidence WHERE reason IS NOT NULL "
        "AND updated_at > datetime('now','-6 hours')",
    )
    return sorted(ids.difference(r[0] for r in recent))


@dataclass(frozen=True)
class PeerReplay:
    """The gate supplies the same admission, ledger and file checks used by ordinary peers."""

    check_original: Callable[[dict, sqlite3.Row, dict, dict], None]
    portfolio_item: Callable[..., dict]
    scored_sources: Callable[[dict], tuple]

    def plan(self, conn: sqlite3.Connection, row: dict[str, Any]) -> dict:
        """Only replay a verified admission. An older engine may supply settings, never observations."""
        sid = row["id"]
        binding = accepted_for_stage(conn, row)
        contract = binding.get("contract") or {}
        if not isinstance(contract, dict) or row["stage"] not in (
            "paper", "paper_trading", "probation", "live_graduated", "live", "deployed",
        ):
            raise ValueError("ineligible_stage")
        version = contract.get("engine_version")
        if (binding.get("verified") is not True or not binding.get("result_id") or binding.get("scored_binding")
                or row["stage"] != row["status"] or type(version) is not int or not 0 < version <= BACKTEST_ENGINE_VERSION
                or contract_error(row, {**contract, "engine_version": BACKTEST_ENGINE_VERSION})):
            raise ValueError("unverified_admission")
        rid = binding["result_id"]
        if binding.get("scope") == "paper_only":
            if row["stage"] not in ("paper", "paper_trading"):
                raise ValueError("paper_only_binding")
            event = conn.execute(
                "SELECT details_json FROM strategy_events WHERE strategy_id=? AND actor='paper_engine_revalidation' "
                "AND from_state=to_state AND to_state='paper' ORDER BY id DESC LIMIT 1", (sid,),
            ).fetchone()
            details = json.loads(event[0]) if event else {}
            if (details.get("execution_validation") != binding or rid in (details.get("reused") or {})
                    or details.get("stage_changed_at") != row["stage_changed_at"]):
                raise ValueError("invalid_recheck")
            rid = details["original_result_id"]
        original = conn.execute(
            f"SELECT br.* FROM backtest_results br WHERE br.result_id=? AND br.strategy_id=? AND {VISIBLE_BASELINE_SQL}",
            (rid, sid),
        ).fetchone()
        if not original:
            raise ValueError("missing_history")
        cfg = json.loads(original["config_json"])
        old = cfg["execution_contract"]
        if (not cfg.get("as_of") or cfg.get("whole_window") is not True or cfg.get("data_venue")
                or {**old, "engine_version": version} != contract
                or (rid == binding["result_id"] and (old != contract or "scored_artifacts" in cfg))):
            raise ValueError("ineligible_history")
        self.check_original(row, original, old, cfg)
        original_metrics = json.loads(original["metrics_json"])
        policy = _policy(conn, None)
        settings = policy.get("forven:settings", {})
        cutoff = protected_cutoff(settings.get("research_settings", {}).get("research_holdout", {}))
        if cutoff is not None and evidence_timestamp(original["end_date"]) >= cutoff:
            raise ValueError("protected_window")
        return {
            "purpose": "peer_comparison", "strategy_id": sid, "contract": contract, "accepted_id": binding["result_id"],
            "source": _fingerprint([row["stage"], row["stage_changed_at"], binding, dict(original), BACKTEST_ENGINE_VERSION]),
            "start": original["start_date"], "end": original["end_date"], "as_of": cfg["as_of"],
            "baseline": {key: original_metrics[key] for key in (
                "total_trades", "sharpe", "total_return_pct", "max_drawdown_pct", "data_source",
            ) if original_metrics.get(key) is not None and old["engine_version"] == BACKTEST_ENGINE_VERSION},
            "scored_input": cfg.get("scored_input_sha256"), "policy": {"forven:settings": settings},
            "strategy": {k: row[k] for k in (
                "id", "name", "type", "runtime_type", "symbol", "timeframe", "params", "sandbox_only",
                "compatible_regimes", "source", "source_ref", "created_at", "stage_changed_at",
            )},
        }

    def publish(self, conn: sqlite3.Connection, source: str, result: dict) -> None:
        """Recheck admission under the writer lock. Keep reports out of all execution and ranking queries."""
        from forven.gauntlet.portfolio_series import daily_returns, trade_intervals

        if not conn.in_transaction:
            raise ValueError("transaction_required")
        sid = result["strategy_id"]
        current = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
        if current is None:
            raise ValueError("missing_strategy")
        row = dict(current)
        inputs = self.plan(conn, row)
        if inputs["source"] != source:
            raise ValueError("admission_changed")
        binding = _check_result(inputs, result)
        root = directory(conn)
        item = self.portfolio_item(row, str(root), result, binding, root)
        files = self.scored_sources(item)
        if not daily_returns(files[0], item["window"]) or not trade_intervals(files[1], item["window"]):
            raise ValueError("incomplete_ledger")
        for file in files:
            file.check_unchanged()
        _create(conn)
        conn.execute(
            """INSERT OR REPLACE INTO gauntlet_peer_evidence(strategy_id,source,result_json,receipt)
               VALUES (?,?,?,?)""",
            (sid, source, json.dumps(result, allow_nan=False), _fingerprint([source, result])),
        )

    def comparison(self, conn: sqlite3.Connection, row: dict) -> dict | None:
        """Resolve only for a paper gate's peer. Never called to validate the candidate or size an order."""

        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gauntlet_peer_evidence'").fetchone():
            return None
        cached = conn.execute(
            "SELECT * FROM gauntlet_peer_evidence WHERE strategy_id=? AND result_json IS NOT NULL", (row["id"],),
        ).fetchone()
        if not cached:
            return None
        try:
            inputs = self.plan(conn, row)
        except (ValueError, KeyError, TypeError):
            # A newer ordinary admission owns its own artifacts. Never let
            # obsolete comparison data shadow it or replace missing proof.
            return None
        if cached["source"] != inputs["source"]:
            return None
        result = json.loads(cached["result_json"])
        if cached["receipt"] != _fingerprint([inputs["source"], result]):
            raise ValueError("changed_peer_report")
        root = directory(conn)
        item = self.portfolio_item(row, str(root), result, _check_result(inputs, result), root)
        item["revision"] = cached["receipt"]
        return item

    def repair_one(self, db: Any, data_dir: Path, sid: str) -> None:
        """One bounded attempt. Retain a failure separately from all strategy verdicts."""
        with db() as conn:
            row = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
            if not row:
                return
            root = directory(conn)
            try:
                inputs = self.plan(conn, dict(row))
            except (ValueError, KeyError, TypeError):
                return
            if conn.execute(
                "SELECT 1 FROM gauntlet_peer_evidence WHERE strategy_id=? AND source=? AND result_json IS NOT NULL",
                (sid, inputs["source"]),
            ).fetchone():
                return
        try:
            report = generate(inputs, data_dir, root)
            with db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self.publish(conn, inputs["source"], report)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("Peer comparison held for %s (%s)", sid, type(exc).__name__)
            with db() as conn:
                conn.execute(
                    """INSERT INTO gauntlet_peer_evidence(strategy_id,source,reason) VALUES (?,?,'replay_failed')
                       ON CONFLICT(strategy_id) DO UPDATE SET reason=excluded.reason, updated_at=CURRENT_TIMESTAMP
                       WHERE gauntlet_peer_evidence.result_json IS NULL OR gauntlet_peer_evidence.source<>excluded.source""",
                    (sid, inputs["source"]),
                )
