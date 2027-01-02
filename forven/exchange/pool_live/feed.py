"""Credential-free process reading the approved research and shared kernel.

The observer never substitutes a last paper fill or a cached promotion label for a
closed-bar signal. Failed evidence with a valid exit still permits the exit.
"""

from __future__ import annotations

from typing import Any, TYPE_CHECKING
import os
from pathlib import Path

from forven.exchange.pool_live import signals
from forven.exchange.pool_live.authority import Candidate, Digest, Mandate
from forven.exchange.pool_live.transport import Clock, utc_ms
from forven.portfolio import pool_eligibility as eligibility
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Millis, Key, identity
from forven.portfolio.sizing import decimal

if TYPE_CHECKING:
    import pandas as pd
    from forven.strategies.execution_kernel import KernelResult


class Reading(Frozen):
    """One atomic evaluation. It has no authority outside the registered observer."""

    design: Digest
    observed_ms: Millis
    reports: tuple[signals.Indication, ...]
    failed: tuple[Key, ...] = ()


def inspect_evidence(sid: str, clock: Clock) -> tuple[signals.Review, dict[str, Any]]:
    """Capture the existing research verdict without starting a test or granting access."""
    from forven import probation
    from forven.robustness import engine

    start = clock()
    report = probation.entry_check(
        sid, submit_holdout=False, submit_holdout_when_clear=False
    )
    if (
        not report.get("pool_evidence_version")
        or report.get("eligible") is not False
        or not report.get("pool_basis")
        or report.get("strategy_id") != sid
    ):
        raise Conflict("promotion_held")
    basis = eligibility.Basis.model_validate(report["pool_basis"])
    row = probation._strategy_row(sid)
    if row is None:
        raise Conflict("binding_missing")
    raw, error = probation._binding(row)
    if (
        error
        or basis.strategy != sid
        or identity("accepted-execution-v1", raw) != basis.source
    ):
        raise Conflict("binding_changed")
    held = engine.holdout_state(sid, check_budget=False)
    if held.get("state") != "pass" or not held.get("result_id"):
        raise Conflict("held_result_missing")
    # Check the paper rows, policy and binding again after reading the seal.
    if probation.admission_version(row) != report["pool_evidence_version"]:
        raise Conflict("admission_changed")
    settings = probation.config().get("robustness_thresholds") or {}
    review = signals.Review(
        basis=basis,
        version=report["pool_evidence_version"],
        held_result=held["result_id"],
        checked_ms=start,
        dsr_required=settings.get("deflated_sharpe_gate_enabled", True),
    )
    review.evidence()
    return review, raw


def inspect_existing(
    sid: str,
    network: str,
    account: str,
    clock: Clock,
    *,
    candidate: Candidate | None = None,
) -> tuple[signals.Review, dict[str, Any], str]:
    """Review the original admission without relabelling an existing strategy as paper."""
    from forven import db, probation, policy
    from forven.portfolio import book, pool_continuity, read_model

    genuine()
    start = clock()
    with read_model.read() as conn, db.kv_read_scope(connection=conn):
        prior = pool_continuity.read(conn, sid, network, account, start)
        prior.require_clean()
        if candidate is not None:
            prior.verify_candidate(candidate)
        config = policy._normalize_pipeline_config(
            book.kv(conn, "forven:pipeline_thresholds")
        )
        report = probation._entry_report(sid, config, prior=prior)
        if (
            not report.get("pool_evidence_version")
            or report.get("eligible") is not False
            or not report.get("pool_basis")
            or report.get("strategy_id") != sid
            or report.get("holdout_submitted") is not False
        ):
            refusals = [
                r.get("key")
                for r in report.get("failing", ())
                if r.get("key") != "execution_owner"
            ]
            raise Conflict(
                "prior_current_" + (refusals[0] if refusals else "checks_pending")
            )
        basis = eligibility.Basis.model_validate(report["pool_basis"])
        row = probation._strategy_row(sid)
        if row is None:
            raise Conflict("binding_missing")
        raw, error = probation._binding(row)
        if (
            error
            or basis.strategy != sid
            or basis.source != prior.current
            or identity("accepted-execution-v1", raw) != prior.current
            or basis.checks.get("prior_research") != "pass"
        ):
            raise Conflict("binding_changed")
        review = signals.Review(
            basis=basis,
            version=prior.version(report["pool_evidence_version"]),
            held_result=prior.holdout,
            checked_ms=start,
            dsr_required=(config.get("robustness_thresholds") or {}).get(
                "deflated_sharpe_gate_enabled", True
            ),
        )
        review.evidence()
    # Re-read the actual scanner database after grading. Catch a pause,
    # corrected loss, changed test, settings edit or admission race.
    with read_model.read() as fresh, db.kv_read_scope(connection=fresh):
        if (
            pool_continuity.read(fresh, sid, network, account, clock()) != prior
            or probation.admission_version(row, conn=fresh)
            != report["pool_evidence_version"]
        ):
            raise Conflict("admission_changed")
    return review, raw, prior.gate


def research(
    c: Candidate, clock: Clock, age_ms: int, *, initial: bool = False
) -> signals.Review:
    if c.access.gate_revision.startswith("prior-v1."):
        r, raw, _ = inspect_existing(
            c.tracking.strategy,
            c.template.scope.network,
            c.access.scope,
            clock,
            candidate=c,
        )
    else:
        r, raw = inspect_evidence(c.tracking.strategy, clock)
    basis = r.basis
    eligibility.validate_profile(basis, raw, c.terms)
    eligibility.validate_signal(raw, c.terms, c.template)
    dirs = {
        "long_only": {"long"},
        "short_only": {"short"},
        "both": {"long", "short"},
    }.get(raw.get("trade_mode"))
    if (
        set(c.directions or (c.template.side,)) != dirs
        or c.template.leverage != decimal(raw.get("leverage"))
        or c.template.timeframe != basis.timeframe
        or c.template.result_revision != basis.result
    ):
        raise Conflict("execution_profile_changed")
    r.check(c, clock(), age_ms, initial=initial)
    return r


def project(
    c: Candidate,
    raw: dict[str, Any],
    df: pd.DataFrame,
    walk: KernelResult,
    now: int,
    age_ms: int,
) -> signals.Indication:
    from forven.scanner import _TIMEFRAME_SECONDS

    spec = c.tracking
    width = _TIMEFRAME_SECONDS.get(spec.timeframe, 0) * 1000
    controls = eligibility.contract_controls(raw)
    if (
        not width
        or not controls
        or controls != walk.ec
        or not isinstance(walk.entry_signals, dict)
        or set(walk.exit_signals) != set(c.directions or (c.template.side,))
        or not set(walk.entry_signals) <= set(walk.exit_signals)
        or not df.index.is_monotonic_increasing
        or not df.index.is_unique
        or len(df) < max(20, int(raw.get("warmup", 0)) + 2)
        or identity("accepted-execution-v1", raw) != spec.source
    ):
        raise Conflict("kernel_parity_unknown")
    # Scanner time indices are UTC. Never infer seconds from an untyped integer.
    times = df.index
    if times.tz is None:
        times = times.tz_localize("UTC")
    bars = [int(t.value) // 1_000_000 + width for t in times]
    cutoff = bars[-1]
    if not 0 <= now - cutoff < width or any(
        b - a != width for a, b in zip(bars, bars[1:])
    ):
        raise Conflict("candle_sequence_incomplete")
    if any(int(t.value) % 1_000_000 for t in times):
        raise Conflict("invalid_bar_time")
    by_stamp = {str(k): v for k, v in zip(df.index, bars, strict=True)}
    exits = {}
    for side, stamps in walk.exit_signals.items():
        if stamps:
            if any(stamp not in by_stamp for stamp in stamps):
                raise Conflict("unbound_exit_signal")
            exits[side] = max(by_stamp[t] for t in stamps)
    candidates = walk.entry_signals
    blocked = None
    side = None
    atr = None
    if len(candidates) > 1:
        blocked = "simultaneous_directions"
    elif candidates and now - cutoff <= age_ms:
        side, signal = next(iter(candidates.items()))
        if signal.get("direction") != side or signal.get("signal_time") != str(
            df.index[-1]
        ):
            raise Conflict("entry_timestamp_changed")
        if signal.get("atr_value") is not None:
            atr = decimal(str(signal["atr_value"]))
    elif candidates:
        blocked = "closed_bar_expired"
    ref = decimal(str(df["close"].iloc[-1]))
    r = signals.Indication(
        strategy=spec.strategy,
        result=spec.result,
        asset=spec.asset,
        binding=spec.key,
        bar_ms=cutoff,
        known_ms=now,
        cutoff_ms=cutoff,
        entry=side,
        exit=False,
        exits=exits,
        reference=ref,
        atr=atr,
        blocked=blocked,
        evaluation=identity(
            "closed-bar", spec.key, cutoff, ref, atr, sorted(candidates), exits
        ),
    )
    if side:
        terms, stop, target = signals.price_terms(c, r)
        i = c.template.model_copy(
            update={
                "side": side,
                "stop": stop,
                "target": target,
                "atr": atr,
                "atr_ms": cutoff if atr else None,
                "cutoff_ms": cutoff,
            }
        )
        eligibility.validate_signal(raw, terms, i)
    return r


def walk_one(
    c: Candidate,
    strat: dict[str, Any],
    age_ms: int,
    clock: Clock,
    *,
    review_all: bool = False,
) -> signals.Indication:
    from forven import scanner

    sid = c.tracking.strategy
    raw = strat.get("execution_contract")
    continued = c.access.gate_revision.startswith("prior-v1.")
    stages = (
        ("live", "live_graduated", "deployed")
        if continued
        else ("paper", "paper_trading")
    )
    if (
        not raw
        or strat.get("execution_identity_error")
        or strat.get("paper_test_simulation")
        or strat.get("manage_live_exits_only")
        or strat.get("paper_certified") is not True
        or strat.get("stage") not in stages
        or continued != c.report_version.startswith("continued-v1.")
        or strat.get("from_db") is not True
        or raw.get("paper_only")
        or strat.get("timeframe") != c.tracking.timeframe
        or strat.get("asset") != c.tracking.asset
        or identity("accepted-execution-v1", raw) != c.tracking.source
    ):
        raise Conflict("scanner_binding_unavailable")
    out = []

    def accept(df: pd.DataFrame, walk: KernelResult) -> None:
        out.append(project(c, raw, df, walk, clock(), age_ms))

    scanner.manage_positions_via_kernel(
        sid, strat, execution_type="paper", observe_only=accept
    )
    if len(out) != 1:
        raise Conflict("shared_kernel_required")
    item = out[0]
    if item.entry or review_all:
        try:
            gate = research(c, clock, age_ms)
        except Exception:
            # Independent direction-specific exits on a confirmed bar remain usable.
            return item.model_copy(update={"blocked": "promotion_review_held"})
        return item.model_copy(update={"review": gate})
    return item


def paper_profile(path: Path) -> None:
    """The research scanner must always use an explicit credential-free paper profile."""
    if (
        not path.is_absolute()
        or not path.is_file()
        or path.resolve() != path
        or not os.getenv("FORVEN_HOME")
        or os.getenv("FORVEN_EXECUTION_MODE", "paper") != "paper"
        or os.getenv("FORVEN_ALLOW_MAINNET") == "1"
        or any(
            os.getenv(k)
            for k in (
                "HL_API_SECRET",
                "HL_API_KEY",
                "FORVEN_HL_API_SECRET",
                "FORVEN_HL_API_KEY",
                "FORVEN_HL_CREDS_PATH",
            )
        )
    ):
        raise Conflict("paper_profile_required")
    from forven import db

    if Path(db.FORVEN_DB).resolve() != path:
        raise Conflict("paper_profile_mismatch")
    genuine()


def genuine() -> None:
    from forven import scanner
    from forven.portfolio.ownership import configured
    from forven.sim.clock import is_sim_active

    if configured() != "pool" or is_sim_active() or scanner._paper_test_mode_enabled():
        raise Conflict("genuine_observer_required")


def sample(m: Mandate, clock: Clock = utc_ms, *, review_all: bool = False) -> Reading:
    from forven import scanner

    genuine()
    rows = scanner._load_deployed_strategies()
    readings = []
    failed = []
    for c in m.cohort:
        try:
            readings.append(
                walk_one(
                    c,
                    rows.get(c.tracking.strategy, {}),
                    m.max_scan_age_ms,
                    clock,
                    review_all=review_all,
                )
            )
        except Exception:
            # Never invent a bar, price or exit when this kernel failed.
            # The other members may still have valid risk-reducing exits.
            failed.append(c.tracking.strategy)
    now = clock()
    result = []
    for r in readings:
        if not 0 <= now - r.known_ms < m.max_scan_age_ms:
            failed.append(r.strategy)
        else:
            result.append(r)
    return Reading(
        design=m.design,
        observed_ms=now,
        reports=tuple(result),
        failed=tuple(sorted(failed)),
    )
