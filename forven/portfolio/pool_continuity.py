"""Read the exact research files behind an already admitted trial.

A recorded decision and the measurements behind it are different facts.
Historical measurements retain their original engine and cannot activate a
sender or qualify a new, changed or transferred strategy.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import sqlite3
from typing import Any

from forven.portfolio import book, pool_upgrade
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.portfolio.ownership import Account

BASE_TESTS = ("cost_stress", "param_jitter", "monte_carlo", "walk_forward")
TESTS = (*BASE_TESTS, "regime_split")
_ERRORS = (
    ArithmeticError,
    AttributeError,
    ValueError,
    KeyError,
    TypeError,
    sqlite3.Error,
    IndexError,
)


@dataclass(frozen=True)
class Archive:
    strategy: str
    asset: str
    start: str
    end: str
    contract: dict[str, Any]
    current: str
    gate: str
    tier_pct: str
    holdout: str
    tests: dict[str, str]
    workflow: str
    matched: int
    unresolved: int
    positive: bool | None
    digest: str
    increase_reviewable: bool = False

    def summary(self) -> dict[str, Any]:
        failed = [k for k, v in self.tests.items() if v == "fail"]
        missing = [k for k, v in self.tests.items() if v == "unknown"]
        return {
            "strategy": self.strategy,
            "asset": self.asset,
            "engine": self.contract["engine_version"],
            "status": "recorded_failure"
            if failed
            else "incomplete"
            if missing
            else "recorded_pass",
            "reviewed_tests": list(self.tests),
            "failed": failed,
            "missing": missing,
            "workflow": self.workflow,
            "paper_closes": self.matched,
            "paper_unresolved": self.unresolved,
            "paper_positive": self.positive,
        }

    def require_clean(self) -> None:
        if (
            self.tier_pct not in ("25", "50", "75")
            or not self.gate.startswith("prior-v1.")
            or not self.holdout
        ):
            raise Conflict("prior_trial_unavailable")
        if set(self.tests) not in (set(BASE_TESTS), set(TESTS)) or any(
            v != "pass" for v in self.tests.values()
        ):
            raise Conflict("prior_tests_need_review")
        if not self.matched or self.unresolved or self.positive is not True:
            raise Conflict("prior_paper_needs_review")

    def verify_holdout(self, row: dict[str, Any]) -> None:
        """Validate the single archived draw in its original engine scope.

        The original ledger is reviewed again here for visibility, source,
        data and measurements. Current execution freshness remains a separate
        mandatory gate and never consumes a second held-back draw.
        """
        from forven.data_provenance import artifact_data_fingerprint, data_fingerprint
        from forven.research_holdout import HoldoutConfigurationError, protected_cutoff, verdict
        from forven.robustness import engine
        from forven.strategies.identity import stale_source_identity
        from forven.util import params_fingerprint

        self.require_clean()
        settings = engine.holdout_settings()
        try:
            protected_cutoff(settings)
        except HoldoutConfigurationError as exc:
            raise Conflict("holdout_configuration") from exc
        records = [
            r
            for r in engine.holdout_rows(self.strategy)
            if not (
                r["config"].get("status") == "failed"
                and not r["config"].get("holdout_spent")
                and str(r["config"].get("error") or "").startswith(
                    "robustness executor"
                )
            )
        ]
        if len(records) != 1 or records[0]["result_id"] != self.holdout:
            raise Conflict("prior_holdout_changed")
        record = records[0]
        cfg, m = record["config"], record["metrics"]
        stamp = artifact_data_fingerprint(cfg)
        code = cfg.get("execution_identity")
        if (
            record.get("hidden") is not False
            or row["id"] != self.strategy
            or (record["symbol"], record["timeframe"])
            != (row["symbol"], row["timeframe"])
            or cfg.get("request", {}).get("strategy_id") != self.strategy
            or cfg.get("engine_version") != self.contract["engine_version"]
            or cfg.get("params_hash") != params_fingerprint(self.contract["params"])
            or not code
            or code != self.contract["execution_identity"]
            or code.get("runtime_type") != (row.get("runtime_type") or row.get("type"))
            or stale_source_identity(cfg)
            or not stamp
            or data_fingerprint(record["symbol"], record["timeframe"])[0] != stamp
            or cfg.get("status") != "succeeded"
            or cfg.get("holdout_spent")
            or cfg.get("error")
            or m.get("error")
            or m.get("verdict") != "PASS"
            or verdict(
                m,
                m.get("baseline_hurdle") or {},
                int(settings["min_trades"]),
            )[0]
            != "PASS"
        ):
            raise Conflict("prior_holdout_changed")

    def version(self, current: str) -> str:
        return "continued-v1." + self.digest + "." + current

    def verify_candidate(self, candidate: Any) -> None:
        from forven.portfolio.sizing import positive
        from forven.portfolio.pool_trial import respects_trial

        self.require_clean()
        a = candidate.access
        tier = positive(self.tier_pct) / 100
        if (
            (
                candidate.tracking.strategy,
                candidate.tracking.asset,
                candidate.tracking.source,
            )
            != (self.strategy, self.asset, self.current)
            or self.gate != a.gate_revision
            or candidate.holdout != self.holdout
            or not candidate.report_version.startswith(self.version(""))
            or not respects_trial(candidate, tier, allowed=self.increase_reviewable)
        ):
            raise Conflict("prior_review_changed")


def _review_scope(raw: str) -> tuple[str, ...]:
    """Use the original workflow's requirements in addition to the pilot checks."""
    config = json.loads(raw)
    gauntlet = config.get("gauntlet") if isinstance(config, dict) else None
    required = gauntlet.get("required_tests") if isinstance(gauntlet, dict) else None
    if not isinstance(required, list) or any(
        not isinstance(name, str) or name not in (*TESTS, "parameter_jitter")
        for name in required
    ):
        raise Conflict("prior_workflow_scope_unknown")
    return TESTS if not required or "regime_split" in required else BASE_TESTS


def _measured(
    conn: sqlite3.Connection,
    prior: dict[str, Any],
    old: dict[str, Any],
    through: int,
) -> tuple[str, dict[str, str], str]:
    from forven import transition_evidence as evidence
    from forven.paper_revalidation import _post_admission_cleanup
    from forven.util import params_fingerprint

    sid = prior["strategy"]
    refs = conn.execute(
        """SELECT br.*, w.id AS workflow_id,w.status AS workflow_state,
                  w.settings_snapshot_json AS original_settings
             FROM backtest_results br
             JOIN gauntlet_steps s ON s.result_id=br.result_id
             JOIN gauntlet_workflows w ON w.id=s.workflow_id AND w.strategy_id=br.strategy_id
            WHERE br.strategy_id=? AND br.result_id=? AND br.deleted_at IS NULL
              AND s.step_key='confirmation_backtest' AND s.status='passed'""",
        (sid, old["result_id"]),
    ).fetchall()
    if len(refs) != 1:
        raise Conflict("prior_workflow_unverified")
    ref = refs[0]
    linked = evidence._validation_binding(conn, sid, ref)
    if (
        not linked
        or linked.config.get("execution_contract")
        != {k: v for k, v in old.items() if k != "result_id"}
        or ref["workflow_state"] not in ("passed", "cancelled")
        or ref["timeframe"] != old["timeframe"]
        or pool_upgrade._time(ref["created_at"]) > through
    ):
        raise Conflict("prior_confirmation_changed")
    if ref["workflow_state"] == "cancelled":
        workflow = conn.execute(
            "SELECT * FROM gauntlet_workflows WHERE id=? AND strategy_id=?",
            (ref["workflow_id"], sid),
        ).fetchone()
        if not workflow or not _post_admission_cleanup(
            conn,
            workflow,
            {
                "result_id": old["result_id"],
                "contract": linked.config["execution_contract"],
            },
        ):
            raise Conflict("original_workflow_cancelled")
    params = params_fingerprint(old["params"])
    tests: dict[str, str] = {}
    inputs: list[Any] = [tuple(ref)]
    # Correlate measurements with this very confirmation. Some old writers
    # linked the test by its request, others by the completed workflow step.
    for name in _review_scope(ref["original_settings"]):
        values: list[str] = []
        kinds = (name, "parameter_jitter" if name == "param_jitter" else name)
        for row in conn.execute(
            """SELECT * FROM backtest_results WHERE strategy_id=?
               AND result_type IN (?,?) ORDER BY created_at,result_id""",
            (sid, *kinds),
        ):
            if pool_upgrade._time(row["created_at"]) > through:
                continue
            job = json.loads(row["config_json"])
            metrics = linked.validated_metrics(row, job)
            if metrics is None:
                continue
            inputs.append(tuple(row))
            reported = (metrics or {}).get("verdict")
            if (
                row["deleted_at"] is not None
                or job.get("status") != "succeeded"
                or job.get("error")
                or job.get("params_hash") != params
                or job.get("execution_identity") != old["execution_identity"]
                or job.get("engine_version") != old["engine_version"]
                or not pool_upgrade._time(row["created_at"])
                <= pool_upgrade._time(job["completed_at"])
                <= through
                or reported not in ("PASS", "FAIL")
                or metrics.get("non_required_failure")
                or job.get("non_required_failure")
            ):
                values.append("unknown")
            else:
                values.append(reported.lower())
        # Never choose a more favorable duplicate. A measured failure is
        # visible even if a second job later reported success.
        tests[name] = (
            "fail" if "fail" in values else "pass" if values == ["pass"] else "unknown"
        )
    return ref["workflow_state"], tests, identity("prior-tests-v1", inputs)


def archive(conn: sqlite3.Connection, prior: dict[str, Any]) -> Archive:
    from forven import probation

    if (
        not prior.get("gate_revision")
        or prior["research"]["status"] != "prior_evidence_matched"
    ):
        raise Conflict("prior_trial_unavailable")
    sid = prior["strategy"]
    start = conn.execute(
        """SELECT id,created_at,details_json,from_state,to_state FROM strategy_events
           WHERE strategy_id=? AND id<? AND from_state IS NOT to_state ORDER BY id DESC LIMIT 1""",
        (sid, prior["admission_id"]),
    ).fetchone()
    end = conn.execute(
        "SELECT created_at FROM strategy_events WHERE id=? AND strategy_id=?",
        (prior["admission_id"], sid),
    ).fetchone()
    if (
        not start
        or not end
        or (start["from_state"], start["to_state"]) != ("gauntlet", "paper")
    ):
        raise Conflict("prior_dates_unverified")
    v = json.loads(start["details_json"])["execution_validation"]
    old = {**v["contract"], "result_id": v["result_id"]}
    if (
        old["result_id"] != prior["research"]["paper_result"]
        or old["asset"] != prior["asset"]
        or pool_upgrade._time(start["created_at"]) > pool_upgrade._time(end[0])
    ):
        raise Conflict("prior_confirmation_changed")
    state, tests, measured = _measured(conn, prior, old, pool_upgrade._time(end[0]))
    # Count only home-market, matching, completed paper results known before
    # the original operator admission. Never count later or live outcomes.
    rows = [
        r
        for r in probation._paper_rows(conn, sid, old["asset"])
        if str(r["execution_type"]).lower() == "paper"
        and pool_upgrade._time(r["closed_at"]) <= pool_upgrade._time(end[0])
    ]
    paper = probation._paper_sample(rows, start["created_at"], old)
    profit = paper["return_pct"]
    digest = identity(
        "prior-archive-v1",
        prior["gate_revision"],
        measured,
        tests,
        tuple(start),
        end[0],
        [tuple(r) for r in rows],
    )
    return Archive(
        sid,
        old["asset"],
        start["created_at"],
        end[0],
        old,
        prior["source"],
        prior["gate_revision"],
        prior["tier_pct"],
        prior["research"]["holdout"],
        tests,
        state,
        len(paper["rows"]),
        paper["unresolved"],
        None if profit is None else profit > 0,
        digest,
        prior.get("increase_reviewable") is True,
    )


def _sample(
    conn: sqlite3.Connection, previous: Archive, result: str, settings: dict[str, Any]
) -> dict[str, Any]:
    """Measure the original window using today's pace rule and bound replay.

    An archived pass is retained even if the current count is insufficient.
    Do not consult dashboard pins, another wallet or later live closes.
    """
    from forven import db, policy, probation, probation_rules

    found = conn.execute(
        "SELECT config_json FROM backtest_results WHERE strategy_id=? AND result_id=?",
        (previous.strategy, result),
    ).fetchone()
    if not found:
        raise Conflict("confirmation_unavailable")
    contract = {**json.loads(found[0])["execution_contract"], "result_id": result}
    if identity("accepted-execution-v1", contract) != previous.current or contract.get(
        "paper_only"
    ):
        raise Conflict("confirmation_changed")
    with db.kv_read_scope(connection=conn):
        row = probation._confirmation_reference(previous.strategy, contract)
    start = probation._parse_ts(previous.start)
    end = probation._parse_ts(previous.end)
    if row is None or not start or not end or end < start:
        raise Conflict("confirmation_unavailable")
    pace, _ = policy._backtest_pace(json.loads(row["metrics_json"]))
    slow, trades, minimum_days = probation_rules.confirmation_minimum(settings, pace)
    days = (end - start).days
    return {
        "slow": slow,
        "required_closes": trades,
        "days": days,
        "required_days": minimum_days,
        "sufficient": previous.matched >= trades and days >= minimum_days,
    }


def summary(conn: sqlite3.Connection, prior: list[dict[str, Any]]) -> dict[str, Any]:
    from forven import policy, probation_rules
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION

    try:
        knobs = probation_rules.settings(
            policy._normalize_pipeline_config(
                book.kv(conn, "forven:pipeline_thresholds")
            )
        )
    except _ERRORS:
        knobs = None
    items = []
    for item in prior:
        if not item.get("gate_revision"):
            items.append(
                dict(strategy=item["strategy"], asset=item["asset"], status="review")
            )
            continue
        try:
            previous = archive(conn, item)
            trial = previous.summary()
            if trial["status"] == "recorded_pass" and trial["paper_positive"] is True:
                try:
                    trial["sample"] = (
                        _sample(conn, previous, item["result"], knobs)
                        if knobs
                        else None
                    )
                except _ERRORS:
                    trial["sample"] = None
                try:
                    stale = policy._stale_validation_versions(conn, item["strategy"])
                    # No stale record by itself cannot establish fresh validation.
                    trial["older_validations"] = sorted(set(stale.values())) or None
                except _ERRORS:
                    trial["older_validations"] = None
            items.append(trial)
        except _ERRORS:
            items.append(
                dict(
                    strategy=item["strategy"], asset=item["asset"], status="incomplete"
                )
            )
    return {
        "activation_allowed": False,
        "counts": dict(Counter(x["status"] for x in items)),
        "current_engine": BACKTEST_ENGINE_VERSION,
        "tests": list(TESTS),
        "strategies": items,
    }


def read(
    conn: sqlite3.Connection,
    strategy: str,
    network: str,
    account: str,
    now: int,
) -> Archive:
    """Resolve an explicitly selected old trial inside the trusted scanner snapshot."""
    settings = book.kv(conn, "forven:settings")
    address = str(settings.get("hyperliquid_wallet") or "").strip().lower()
    alias = identity("hl-owner-v1", network, address)[:32]
    if (
        network not in ("testnet", "mainnet")
        or settings.get("hyperliquid_testnet") is not (network == "testnet")
        or settings.get("live_books_enabled", False) is not False
        or settings.get("hyperliquid_named_wallets", {}) != {}
        or Account(network=network, owner=alias).key != account
    ):
        raise Conflict("prior_account_changed")
    inv = pool_upgrade.inventory(
        conn, network, address, now, selected=frozenset((strategy,))
    )
    if len(inv["prior"]) != 1 or inv["prior"][0]["strategy"] != strategy:
        raise Conflict("prior_approval_unverified")
    return archive(conn, inv["prior"][0])


def snapshot() -> dict[str, Any]:
    """A one-off local audit. Only return public strategy identifiers and outcomes."""
    from forven.exchange.pool_live.transport import utc_ms
    from forven.portfolio import pool_account, read_model

    wallet = pool_account._wallet()
    at = utc_ms()
    with read_model.read() as conn:
        prior = pool_upgrade.inventory(conn, wallet.network, wallet.address, at)
        if prior["reason"] != "observed":
            raise Conflict("prior_inventory_missing")
        result = summary(conn, prior["prior"])
    if wallet != pool_account._wallet():
        raise Conflict("wallet_changed")
    return dict(
        result,
        version=1,
        account_tag=wallet.tag,
        network=wallet.network,
        observed_ms=at,
        prior_ms=prior["observed_ms"],
    )
