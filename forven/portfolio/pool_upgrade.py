"""Match existing Forven admissions to an immutable pre-upgrade wallet census.

No writes, promotion, strategy evaluation, held-back tests or order authority.
The import is evidence for review. Current controls and execution checks still
apply. Do not use the operator's current settings to invent historical rights.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from forven import position_caps
from forven.portfolio import book
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.portfolio.sizing import decimal, fmt, positive
from forven.portfolio.pool_trial import LADDER, proposed, respects_trial
from forven.strategies.execution_contract import execution_binding
from forven.strategies.live_revalidation import accepted_live_baseline

MIGRATION = "2026_12_execution_pool_r8"
_LIVE = ("live_graduated", "deployed", "live")
_OPERATORS = ("api", "ui", "manual", "user")
_MAX_AGE = 86_400_000


@dataclass(frozen=True)
class Census:
    scope: str
    key: str
    observed_ms: int
    cutoff_ms: int
    members: dict[str, str]


def _time(value: Any) -> int:
    if not isinstance(value, str):
        raise Conflict("date_missing")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.utcoffset() is None:
        raise Conflict("timezone_missing")
    return int(instant.timestamp() * 1000)


def wallet_scope(network: str, address: str) -> dict[str, str]:
    """Mirror daemon.account_scope only for an unambiguous single master."""
    if (
        network not in ("testnet", "mainnet")
        or not re.fullmatch("0x[0-9a-f]{40}", address)
        or not int(address, 16)
    ):
        raise Conflict("invalid_wallet_scope")
    routing = [network == "testnet", address, False, False, [["main", address]]]
    digest = hashlib.sha256(
        json.dumps(routing, separators=(",", ":")).encode()
    ).hexdigest()
    return book.scope_view(network, digest)


def census(
    conn: sqlite3.Connection,
    network: str,
    address: str,
    now: int,
    *,
    preview: bool = False,
) -> Census:
    """Read the last incumbent cut, never a post-upgrade scan or a different wallet."""
    row = conn.execute(
        "SELECT applied_at FROM schema_migrations WHERE name=?", (MIGRATION,)
    ).fetchone()
    if row is None and not preview:
        raise Conflict("upgrade_boundary_unknown")
    cutoff = _time(row[0]) if row else now
    if not 0 < cutoff <= now:
        raise Conflict("upgrade_boundary_unknown")
    scope = wallet_scope(network, address)
    key = identity(scope)
    # Do not skip damaged, incomplete, or foreign scans to find a friendlier one.
    scan = conn.execute(
        """SELECT b.*, i.payload, i.digest FROM portfolio_batches b
           LEFT JOIN portfolio_inputs i USING(batch_id)
           WHERE b.mode='observe' AND b.run_id='scanner' AND b.as_of_ms<?
           ORDER BY b.as_of_ms DESC, b.rowid DESC LIMIT 1""",
        (cutoff,),
    ).fetchone()
    if not scan or scan["scope"] != key:
        raise Conflict("no_prior_wallet")
    at = scan["as_of_ms"]
    raw = scan["payload"]
    if (
        not scan["complete"]
        or not 0 < cutoff - at <= _MAX_AGE
        or not isinstance(raw, str)
        or identity(raw) != scan["digest"]
    ):
        raise Conflict("unverified_scan")
    data = json.loads(raw)
    roster = data["expected"]
    snapshot = data["snapshot"]
    if (
        not isinstance(roster, list)
        or not roster
        or sorted(set(roster)) != roster
        or set(data["members"]) != set(roster)
        or set(data["signals"]) != set(roster)
        or len(roster) != scan["expected"]
        or len(roster) != scan["received"]
        or snapshot["scope"] != scope
        or snapshot["snapshot_id"] != scan["snapshot_id"]
        or snapshot["as_of_ms"] != at
        or identity("scan", key, at, roster, scan["snapshot_id"]) != scan["batch_id"]
    ):
        raise Conflict("unverified_scan")
    members = {sid: data["signals"][sid]["asset"] for sid in roster}
    return Census(
        key,
        identity(MIGRATION, cutoff, scan["batch_id"], scan["digest"]),
        at,
        cutoff,
        members,
    )


def _admission(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    before: Census,
    cap: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    sid = row["id"]
    asset = row["symbol"].split("/")[0].upper()
    if sid not in before.members:
        raise Conflict("new_strategy")
    if (
        before.members[sid] != asset
        or row["stage"] not in _LIVE
        or row["status"] not in _LIVE
    ):
        raise Conflict("strategy_changed")
    event = conn.execute(
        """SELECT * FROM strategy_events WHERE strategy_id=? AND from_state IS NOT to_state
           ORDER BY id DESC LIMIT 1""",
        (sid,),
    ).fetchone()
    p = conn.execute(
        "SELECT * FROM strategy_probation WHERE strategy_id=?", (sid,)
    ).fetchone()
    if (
        not event
        or not p
        or event["from_state"] != "paper"
        or event["to_state"] != row["stage"]
        or event["actor"] not in _OPERATORS
        or p["entered_by"] not in _OPERATORS
        or _time(event["created_at"]) != _time(row["stage_changed_at"])
        or not _time(event["created_at"])
        <= _time(p["entered_at"])
        <= before.observed_ms
        or json.loads(event["details_json"]).get("force") is not False
        or json.loads(p["bypassed_json"]) != []
    ):
        raise Conflict("admission_unverified")
    history = json.loads(p["history_json"])
    if not isinstance(history, list) or not history:
        raise Conflict("tier_unverified")
    tier = positive(p["size_pct"])
    normal = p["state"] == "graduated" and tier == 100
    last = history[-1]
    if (
        not normal
        and not (p["state"] == "active" and tier in (25, 50, 75))
        or last["event"]
        not in (("graduated", "full_size_authorized") if normal else ("started",))
        or last.get("actor") not in _OPERATORS
        or last.get("bypassed", []) != []
        or positive(last["size_pct"]) != tier
        or not _time(p["entered_at"]) <= _time(last["at"]) <= before.observed_ms
    ):
        raise Conflict("tier_unverified")
    proof = accepted_live_baseline(conn, row)
    baseline = conn.execute(
        """SELECT id,created_at FROM strategy_events WHERE strategy_id=? AND id>?
           AND from_state=to_state AND to_state IN ('live_graduated','deployed','live')
           AND CASE WHEN json_valid(details_json) THEN json_extract(details_json,'$.event') END='live_execution_baseline'
           ORDER BY id DESC LIMIT 1""",
        (sid, event["id"]),
    ).fetchone()
    if (
        not baseline
        or not _time(p["entered_at"])
        <= _time(baseline["created_at"])
        <= before.observed_ms
        or proof.get("verified") is not True
        or proof.get("scope") != "existing_live_execution"
    ):
        raise Conflict("baseline_unverified")
    binding, error = execution_binding(row, read_conn=conn)
    if (
        error
        or binding.get("paper_only")
        or binding.get("result_id") != proof.get("result_id")
        or binding.get("asset") != asset
        or binding.get("timeframe") != row["timeframe"]
        or binding != {**proof["contract"], "result_id": proof["result_id"]}
    ):
        raise Conflict("contract_changed")
    if cap and cap.get("asset") not in (None, asset):
        raise Conflict("cap_changed")
    ceiling = fmt(positive(cap["ceiling_usd"])) if cap else None
    # The tier remains a maximum. It cannot authorize a size bump, reset loss
    # history or grant a live execution credit, even after a successful match.
    return {
        "strategy": sid,
        "asset": asset,
        "status": "matched",
        "tier_pct": fmt(tier),
        "_unlocked": p["size_locked"] == 0 and p["demotion_count"] == 0,
        "cap_usd": ceiling,
        "admission_id": event["id"],
        "baseline_id": baseline["id"],
        "result": binding["result_id"],
        "binding": identity(
            "prior-live-v1",
            before.key,
            sid,
            event["id"],
            baseline["id"],
            proof,
            history,
            p["size_locked"],
            p["demotion_count"],
            cap,
        ),
    }, binding


def _research(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    admission_id: int,
    binding: dict[str, Any],
) -> dict[str, Any]:
    """Attach the existing paper and holdout receipts without rewriting their versions.

    These are records of the old decision. They can never establish fresh
    execution evidence, reset the family budget or authorize a new draw.
    """
    from forven.research_contract import research_holdout_settings
    from forven.research_holdout import HoldoutConfigurationError, protected_cutoff, utc, verdict
    from forven.util import params_fingerprint

    sid = row["id"]
    g = conn.execute(
        """SELECT * FROM strategy_events WHERE strategy_id=? AND id<?
           AND from_state IS NOT to_state ORDER BY id DESC LIMIT 1""",
        (sid, admission_id),
    ).fetchone()
    if not g or g["from_state"] != "gauntlet" or g["to_state"] != "paper":
        return {"status": "paper_history_unverified"}
    details = json.loads(g["details_json"])
    v = details["execution_validation"]
    old = v["contract"]
    if (
        details.get("force") is not False
        or v.get("verified") is not True
        or not v.get("result_id")
        or old.get("execution_model") != "shared_kernel"
        or not old.get("execution_identity")
        or type(old.get("engine_version")) is not int
    ):
        return {"status": "paper_history_unverified"}
    # Engine changes have a separately verified record. Never grandfather a
    # parameter, source, fee, stop, leverage, market or direction change.
    comparison = {
        k: v for k, v in binding.items() if k not in ("engine_version", "result_id")
    }
    previous = {k: v for k, v in old.items() if k != "engine_version"}
    if identity(comparison) != identity(previous):
        return {"status": "prior_contract_changed"}
    draws = []
    for record in conn.execute(
        """SELECT result_id,created_at,symbol,timeframe,config_json,metrics_json,deleted_at
           FROM backtest_results WHERE strategy_id=? AND result_type='holdout'""",
        (sid,),
    ):
        cfg = json.loads(record["config_json"])
        if cfg.get("params_hash") != params_fingerprint(old["params"]):
            return {"status": "holdout_scope_changed"}
        if (
            cfg.get("status") == "failed"
            and not cfg.get("holdout_spent")
            and str(cfg.get("error") or "").startswith("robustness executor")
        ):
            continue
        draws.append((record, cfg))
    if len(draws) != 1:
        return {"status": "holdout_review"}
    record, cfg = draws[0]
    m = json.loads(record["metrics_json"])
    settings = research_holdout_settings(book.kv(conn, "forven:settings"))
    try:
        protected_cutoff(settings)
    except HoldoutConfigurationError:
        return {"status": "holdout_configuration"}
    threshold = settings["min_trades"]
    if (
        record["deleted_at"]
        or record["symbol"] != row["symbol"]
        or record["timeframe"] != row["timeframe"]
        or cfg.get("status") != "succeeded"
        or cfg.get("holdout_spent")
        or cfg.get("error")
        or cfg.get("request", {}).get("strategy_id") != sid
        or cfg["execution_identity"] != old["execution_identity"]
        or cfg["engine_version"] != old["engine_version"]
        or not _time(g["created_at"])
        <= _time(record["created_at"])
        <= _time(row["stage_changed_at"])
        or _time(cfg["completed_at"]) > _time(row["stage_changed_at"])
        or utc(m.get("cutoff")) is None
        or utc(m["cutoff"]) != utc(cfg["request"].get("cutoff"))
        or m.get("error")
        or m.get("verdict") != "PASS"
        or verdict(m, m.get("baseline_hurdle") or {}, threshold)[0] != "PASS"
    ):
        return {"status": "holdout_review"}
    return {
        "status": "prior_evidence_matched",
        "paper_result": v["result_id"],
        "holdout": record["result_id"],
        "original_engine": old["engine_version"],
        "reviewed_engine": binding["engine_version"],
        "digest": identity(g["id"], v, tuple(record), threshold),
    }


def _history(
    conn: sqlite3.Connection,
    before: Census,
    sid: str,
    baseline_id: int,
    result: str,
    wallet: str,
) -> dict[str, Any]:
    """Never convert old closes into pool fills or reset their loss history."""
    baseline = conn.execute(
        "SELECT created_at FROM strategy_events WHERE id=?", (baseline_id,)
    ).fetchone()
    since = _time(baseline["created_at"])
    rows = conn.execute(
        """SELECT id, opened_at, closed_at, pnl_usd, status, signal_data FROM trades
           WHERE strategy_id=? AND execution_type='live' AND upper(status)='CLOSED'
           ORDER BY closed_at, id""",
        (sid,),
    )
    closes, bound, ledger = 0, 0, []
    for r in rows:
        end = _time(r["closed_at"])
        if end >= before.cutoff_ms:
            continue
        closes += 1
        ledger.append(tuple(r))
        sd = json.loads(r["signal_data"] or "{}")
        if (
            isinstance(sd, dict)
            and sd.get("validation_result_id") == result
            and sd.get("netting_account") == wallet
            and since <= _time(r["opened_at"]) <= end
        ):
            bound += 1
    return {"closed": closes, "result_wallet_closes": bound, "ledger": identity(ledger)}


def _screen(
    conn: sqlite3.Connection,
    before: Census,
    prior: dict[str, Any],
    binding: dict[str, Any],
    controls: dict[str, Any],
    basis: Decimal | None,
) -> dict[str, Any] | None:
    """One historical minimum check. Never authorize, enlarge, or resubmit a signal."""
    from decimal import localcontext
    from fractions import Fraction

    from forven.live_pool import collar, risk_notional, tier_units
    from forven.portfolio.pool_models import Limits
    from forven.portfolio.pool_risk import price_grid

    sid = prior["strategy"]
    row = conn.execute(
        """SELECT d.*,b.summary,b.complete FROM portfolio_decisions d
           JOIN portfolio_batches b USING(batch_id)
           WHERE d.strategy_id=? AND d.reason IN ('below_minimum','zero_after_rounding')
             AND d.as_of_ms BETWEEN ? AND ? AND b.scope=? AND b.mode='observe' AND b.run_id='scanner'
           ORDER BY d.as_of_ms DESC,d.rowid DESC LIMIT 1""",
        (sid, before.observed_ms - 7 * _MAX_AGE, before.observed_ms, before.scope),
    ).fetchone()
    if row is None:
        return None
    result = {
        "strategy": sid,
        "asset": prior["asset"],
        "at_ms": row["as_of_ms"],
        "status": "unknown",
    }
    if basis is None:
        return result
    try:
        d = json.loads(row["payload"])
        batch = [
            json.loads(r[0])
            for r in conn.execute(
                "SELECT payload FROM portfolio_decisions WHERE batch_id=? ORDER BY rowid",
                (row["batch_id"],),
            )
        ]
        mode = controls["sizing_mode"]
        if (
            not row["complete"]
            or identity(batch) != json.loads(row["summary"])["decision_digest"]
            or d["decision_id"] != row["decision_id"]
            or d["strategy_id"] != sid
            or d["result_revision"] != binding["result_id"]
            or d["asset"] != prior["asset"]
            or d["source"] != "scanner"
            or d["outcome"] != "skipped"
            or d["mode"] != "observe"
            or d["side"] not in ("long", "short")
            or d["timeframe"] != binding["timeframe"]
            or d["stage_pct"] != prior["tier_pct"]
            or d["reasons"][0] != row["reason"]
            or mode not in ("fraction", "atr")
            or d["sizing_mode"] != mode
            and not (
                d["sizing_mode"] == "unknown" and controls.get("is_default") is True
            )
            or decimal(d["leverage"]) != decimal(binding["leverage"])
        ):
            return result
        with localcontext() as ctx:
            ctx.prec = 96
            limits = Limits(revision="historical-entry-screen")
            ref = positive(d["reference_price"])
            sign = 1 if d["side"] == "long" else -1
            distance = (
                ref * positive(controls["stop_loss_pct"]) / 100
                if mode == "fraction"
                else positive(sign * (ref - positive(d["original_stop"])))
            )
            requested = risk_notional(
                basis,
                positive(binding["leverage"]),
                ref,
                distance,
                positive(controls["risk_per_trade"]),
            ) / Fraction(ref)
            step = positive(d["step"])
            places = -step.normalize().as_tuple().exponent
            if not 0 <= places <= 6 or step != Decimal(1).scaleb(-places):
                return result
            limit = price_grid(
                ref * (1 + sign * min(limits.max_ioc, collar(distance / ref))),
                places,
                up=sign < 0,
            )
            low = min(ref, limit)
            minimum = positive(d["minimum_units"])
            tier = positive(prior["tier_pct"]) / 100
            units = tier_units(requested, tier, step)
            tests = [
                (t, tier_units(requested, t, step))
                for t in (*LADDER, Decimal(1))
                if t >= tier
            ]

            def fits(q: Decimal) -> bool:
                return q >= minimum and q * low >= limits.entry_min

            ladder = [
                {
                    "pct": fmt(t * 100),
                    "units": fmt(q),
                    "entry_usd": fmt(q * low),
                    "meets_floor": fits(q),
                    "within_cap": prior["cap_usd"] is None
                    or q * max(limit, ref) <= positive(prior["cap_usd"]),
                }
                for t, q in tests
            ]
            first = next(
                (r["pct"] for r in ladder if r["meets_floor"] and r["within_cap"]), None
            )
            return {
                **result,
                "levels": ladder,
                "first_pct": first,
                "units": fmt(units),
                "entry_usd": fmt(units * low),
                "reference": fmt(ref),
                "old_basis_usd": fmt(positive(d["reference_usd"])),
                "status": "meets_floor"
                if first == prior["tier_pct"]
                else "normal_only"
                if first == "100"
                else "higher_trial"
                if first
                else "cap_exceeded"
                if any(x["meets_floor"] for x in ladder)
                else "below_floor",
            }
    except (
        TypeError,
        KeyError,
        ValueError,
        ArithmeticError,
        IndexError,
        AttributeError,
    ):
        return result


def inventory(
    conn: sqlite3.Connection,
    network: str,
    address: str,
    now: int,
    *,
    basis: Decimal | None = None,
    preview: bool = False,
    selected: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Only exact, unforced, pre-cutover admissions retain a prior trial ceiling."""
    from forven.portfolio.pool_eligibility import contract_controls

    opts = "SELECT * FROM strategies WHERE stage IN ('live_graduated','deployed','live') ORDER BY id"
    roster = [
        dict(s) for s in conn.execute(opts) if selected is None or s["id"] in selected
    ]
    assets = sorted(
        {s["symbol"].split("/")[0].upper() for s in roster if s.get("symbol")}
    )
    report: dict[str, Any] = {
        "version": 1,
        "activation_allowed": False,
        "total": len(roster),
        "markets": assets,
        "matched": 0,
        "prior": [],
        "reviews": [],
        "minimums": [],
        "preview": preview,
    }
    try:
        before = census(conn, network, address, now, preview=preview)
        caps = position_caps.read_caps(conn)
    except Conflict as e:
        return {**report, "reason": str(e)}
    except (
        TypeError,
        KeyError,
        ValueError,
        ArithmeticError,
        sqlite3.Error,
        AttributeError,
        position_caps.PositionCapsUnavailable,
    ):
        return {**report, "reason": "unverified_scan"}
    wallet = hashlib.sha256(f"{network == 'testnet'}:{address}".encode()).hexdigest()
    report.update(
        reason="observed",
        cutoff_ms=before.cutoff_ms,
        observed_ms=before.observed_ms,
        census_id=before.key,
        previous=len(before.members),
    )
    for row in roster:
        sid = row["id"]
        try:
            prior, binding = _admission(conn, row, before, caps.get(sid, {}))
            controls = contract_controls(binding)
            prior["profile"] = (
                "default"
                if controls.get("is_default")
                else "explicit"
                if binding.get("execution_controls")
                else "nested"
            )
            prior["source"] = identity("accepted-execution-v1", binding)
            prior["control_id"] = identity(controls)
            prior["sizing"] = controls["sizing_mode"]
            prior["history"] = _history(
                conn, before, sid, prior["baseline_id"], prior["result"], wallet
            )
            prior["exit_review"] = bool(
                controls["time_stop_bars"] or controls["trailing_stop_pct"]
            )
            try:
                prior["research"] = _research(conn, row, prior["admission_id"], binding)
            except (
                AttributeError,
                TypeError,
                ValueError,
                KeyError,
                ArithmeticError,
                sqlite3.Error,
            ):
                prior["research"] = {"status": "history_unknown"}
            # Both values already participate in prior["binding"]. Keep old receipts stable.
            unlocked = prior.pop("_unlocked")
            prior["receipt"] = identity("forven-admission-carry-v1", before.key, prior)
            if (
                not preview
                and before.cutoff_ms <= now
                and prior["tier_pct"] != "100"
                and not prior["exit_review"]
                and prior["research"]["status"] == "prior_evidence_matched"
            ):
                prior["gate_revision"] = "prior-v1." + prior["receipt"]
                prior["increase_reviewable"] = (
                    unlocked and positive(prior["tier_pct"]) < 75
                )
            if selected is None and (
                screen := _screen(conn, before, prior, binding, controls, basis)
            ):
                report["minimums"].append(screen)
            report["prior"].append(prior)
        except Conflict as e:
            report["reviews"].append({"strategy": sid, "reason": str(e)})
        except (
            TypeError,
            KeyError,
            ValueError,
            ArithmeticError,
            IndexError,
            AttributeError,
        ):
            report["reviews"].append({"strategy": sid, "reason": "unverified_record"})
    report["matched"] = len(report["prior"])
    report["roster_id"] = identity(
        "forven-prior-roster-v1", before.key, report["prior"], report["reviews"]
    )
    return report


def check_continuity(
    conn: sqlite3.Connection,
    settings: dict[str, Any],
    network: str,
    account: str,
    cohort: tuple[Any, ...],
    now: int,
) -> dict[str, dict[str, Any]]:
    """Veto a signed proposal that would silently discard a previous trial limit.

    A prior proof is only an additional restriction on an independently reviewed
    mandate. It confers no trading rights. Check it again on each observer read.
    """
    from forven.portfolio.ownership import Account

    has_strategies = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='strategies'"
    ).fetchone()
    required = {}
    for candidate in cohort:
        sid = candidate.tracking.strategy
        carries = candidate.access.gate_revision.startswith("prior-v1.")
        saved = (
            conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()
            if has_strategies
            else None
        )
        if carries or saved and saved[0] in _LIVE:
            required[sid] = candidate
    if not required:
        return {}
    address = str(settings.get("hyperliquid_wallet") or "").strip().lower()
    alias = identity("hl-owner-v1", network, address)[:32]
    if (
        network not in ("mainnet", "testnet")
        or settings.get("hyperliquid_testnet") is not (network == "testnet")
        or settings.get("live_books_enabled", False) is not False
        or settings.get("hyperliquid_named_wallets", {}) != {}
        or Account(network=network, owner=alias).key != account
    ):
        raise Conflict("prior_account_changed")
    data = inventory(conn, network, address, now, selected=frozenset(required))
    verified = {p["strategy"]: p for p in data["prior"]}
    if set(verified) != set(required):
        raise Conflict("prior_approval_unverified")
    for sid, candidate in required.items():
        item = verified[sid]
        a, t = candidate.access, candidate.tracking
        tier = positive(item["tier_pct"]) / 100
        if (
            not item.get("gate_revision")
            or a.gate_revision != item["gate_revision"]
            or t.source != item["source"]
            or t.result != item["result"]
            or t.asset != item["asset"]
            or candidate.holdout != item["research"].get("holdout")
            or candidate.template.sizing_mode != item["sizing"]
            or not respects_trial(
                candidate, tier, allowed=item.get("increase_reviewable") is True
            )
            or (
                getattr(candidate, "trial_review", None) is not None
                and candidate.trial_review
                != proposed(
                    item,
                    account,
                    candidate.terms.tiers[-1],
                    verified_graduation=a.graduation_allowed,
                )
            )
            or (
                item["cap_usd"] is not None
                and candidate.template.strategy_cap_usd > positive(item["cap_usd"])
            )
        ):
            raise Conflict("prior_approval_changed")
    return verified


def assessment(
    conn: sqlite3.Connection,
    network: str,
    address: str,
    now: int,
    account: dict[str, Any],
    *,
    preview: bool = False,
    details: bool = False,
) -> dict[str, Any]:
    """Report strategy continuity and sender restrictions as separate facts."""
    from collections import Counter

    from forven.exchange.pool_live import authority
    from forven.live_pool import sizing_amount
    from forven.portfolio.pool_rollout import EXPANSION_CYCLES
    from forven.portfolio.pool_models import Limits

    if (
        account.get("network") != network
        or account.get("account_tag")
        != identity("pool-account-view", network, address)[:12]
    ):
        raise Conflict("account_changed")
    mode = account.get("account_mode", "unknown")
    reasons: list[str] = []
    if mode == "unified":
        reasons.append("unified_proof_required")
    elif mode != "standard":
        reasons.append(
            "account_mode_unknown" if mode == "unknown" else "account_mode_unsupported"
        )
    idle = (
        account.get("positions") == []
        and account.get("orders") == []
        and account.get("margin") == "0"
    )
    if not idle:
        reasons.append("exposure_unresolved")
    amount = account.get("screen_equity") if idle else None
    basis = (
        sizing_amount(positive(amount), Limits(revision="historical-entry-screen"))
        if amount
        else None
    )
    a = inventory(conn, network, address, now, basis=basis, preview=preview)
    if len(a["markets"]) > authority.PILOT_MARKETS:
        reasons.append("select_pilot_market")
    if a["matched"] < a["total"] or a["reason"] != "observed":
        reasons.append("prior_admission_review")
    prior = a["prior"]
    exits = [r["strategy"] for r in prior if r["exit_review"]]
    needs_review = [
        {"strategy": r["strategy"], "reason": r["research"]["status"]}
        for r in prior
        if r["research"]["status"] != "prior_evidence_matched"
    ]
    if needs_review:
        reasons.append("prior_research_review")
    if exits:
        reasons.append("exit_rules")
    report = {
        "version": 1,
        "activation_allowed": False,
        "preview": preview,
        "reason": a["reason"],
        "strategy_count": a["total"],
        "market_count": len(a["markets"]),
        "matched": len(prior),
        "prior_ms": a.get("observed_ms"),
        "tier_counts": dict(Counter(r["tier_pct"] for r in prior)),
        "trial_review": [
            {
                "strategy": r["strategy"],
                "asset": r["asset"],
                "prior_pct": r["tier_pct"],
                "cap_usd": r["cap_usd"],
                "reviewable": r.get("increase_reviewable") is True,
            }
            for r in prior
        ],
        "closed": sum(r["history"]["closed"] for r in prior),
        "wallet_result_closes": sum(
            r["history"]["result_wallet_closes"] for r in prior
        ),
        "exit_reviews": exits,
        "research_matched": len(prior) - len(needs_review),
        "research_reviews": needs_review,
        "reviews": a["reviews"],
        "basis_usd": fmt(basis) if basis is not None else None,
        "minimums": a["minimums"],
        "market_limit": authority.PILOT_MARKETS,
        "expansion_cycles": EXPANSION_CYCLES,
        "minimum_days": authority.MIN_FORWARD_DAYS,
        "minimum_signals": authority.MIN_FORWARD_SIGNALS,
        "blockers": reasons + ["signed_handoff_required"],
    }
    if details:
        report["inventory"] = a
        if not preview:
            from forven.portfolio.pool_continuity import summary

            from forven.portfolio.ownership import Account

            past = summary(conn, prior)
            report["historical_tests"] = past
            key = Account(
                network=network, owner=identity("hl-owner-v1", network, address)[:32]
            ).key
            verified = {
                x["strategy"]
                for x in past["strategies"]
                if x["status"] == "recorded_pass"
                and x.get("paper_closes")
                and x.get("paper_unresolved") == 0
                and x.get("paper_positive") is True
                and (x.get("sample") or {}).get("sufficient") is True
            }
            report["proposed_trial_reviews"] = [
                change.model_dump(mode="json")
                for item in prior
                if item["strategy"] in verified
                and (change := proposed(item, key)) is not None
            ]
    return report


def main() -> int:
    """Read a local profile explicitly. No migration, restart, exchange signing or DB writes."""
    import argparse
    from contextlib import closing
    from pathlib import Path
    from time import time_ns

    from forven.portfolio import pool_account as view

    parser = argparse.ArgumentParser(
        description="Inspect an existing account before a shared-capital upgrade."
    )
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--network", required=True, choices=("testnet", "mainnet"))
    parser.add_argument(
        "--observe",
        action="store_true",
        help="Read the configured public wallet at Hyperliquid",
    )
    parser.add_argument(
        "--details",
        action="store_true",
        help="Include private strategy receipts in local output",
    )
    parser.add_argument(
        "--existing",
        action="store_true",
        help="Require an installed migration and emit prior review identifiers",
    )
    parser.add_argument(
        "--markets",
        action="store_true",
        help="Also inspect public leverage settings for the current roster",
    )
    args = parser.parse_args()
    if args.markets and not args.observe:
        parser.error("--markets requires --observe")
    try:
        database = args.database.absolute()
        if database.resolve(strict=True) != database or not database.is_file():
            raise Conflict("invalid_profile")
        with closing(
            sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            settings = book.kv(conn, "forven:settings")
            address = str(settings.get("hyperliquid_wallet") or "").strip().lower()
            wallet_scope(args.network, address)
            if (
                settings.get("hyperliquid_testnet") is not (args.network == "testnet")
                or settings.get("live_books_enabled", False) is not False
                or settings.get("hyperliquid_named_wallets", {}) != {}
                or address
                == str(settings.get("hyperliquid_api_address") or "").strip().lower()
            ):
                raise Conflict("account_scope_unverified")
            w = view.Wallet(args.network, address)
            now = time_ns() // 1_000_000
            account = (
                view.observe(w, now)
                if args.observe
                else {
                    "network": w.network,
                    "account_tag": w.tag,
                    "account_mode": "unknown",
                }
            )
            if time_ns() // 1_000_000 - now >= view.MAX_AGE:
                raise Conflict("account_read_expired")
            if (
                args.existing
                and not conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE name=?", (MIGRATION,)
                ).fetchone()
            ):
                raise Conflict("upgrade_boundary_unknown")
            out = assessment(
                conn,
                w.network,
                address,
                now,
                account,
                preview=not args.existing,
                details=args.details,
            )
            if args.markets:
                from forven.portfolio import pool_markets

                market_data = pool_markets.inspect(w, pool_markets.targets(conn))
                out["market_settings"] = market_data["rows"]
                if any(r["issues"] for r in market_data["rows"]):
                    out["blockers"].append("market_settings_review")
            if time_ns() // 1_000_000 - now >= view.MAX_AGE:
                raise Conflict("account_read_expired")
            out.update(
                account_mode=account["account_mode"],
                observed=bool(args.observe),
                keep_current_owner=True,
                network=w.network,
            )
    except (
        ValueError,
        KeyError,
        TypeError,
        sqlite3.Error,
        OSError,
        ArithmeticError,
        AttributeError,
    ):
        out = {
            "activation_allowed": False,
            "keep_current_owner": True,
            "reason": "inspection_unavailable",
        }
    print(json.dumps(out, sort_keys=True, allow_nan=False))
    return 2 if "blockers" in out else 1


if __name__ == "__main__":
    raise SystemExit(main())
