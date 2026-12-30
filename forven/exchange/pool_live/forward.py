"""Signed prospective shadow campaign, isolated from both the execution and research DBs.

A monitor supplies time-stamped, observed market/arrival records under its
predeclared source identity. The separately sandboxed scanner supplies the
kernel readings. No endpoint accepts a historical tape or a result as proof.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from bisect import bisect_left
from decimal import Decimal
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import StrictBool
from forven.exchange.pool_live import authority as auth, custody, feed, signals
from forven.portfolio import pool_campaign as campaigns, schema, trials
from forven.portfolio.history import Replay, DAY, Arrival, Frame
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Frozen,
    Key,
    Millis,
    encode,
    identity,
    Amount,
    Number,
    Positive,
    PortfolioSnapshot,
    EntryIntent,
    Member,
    Quote,
)
from forven.portfolio.pool_study import CHUNK, SignalFact
from forven.portfolio import pool_path
from forven.portfolio.snapshot import seal, issues
from forven.portfolio.sizing import decimal


def width(timeframe: str) -> int:
    from forven.data import TIMEFRAME_MS

    if timeframe not in TIMEFRAME_MS or timeframe == "1M":
        raise Conflict("unsupported_study_bar")
    return TIMEFRAME_MS[timeframe]


def cutoff(at: int, timeframe: str) -> int:
    # Weekly candles have a Monday 00:00 UTC boundary.
    anchor = 4 * DAY if timeframe == "1w" else 0
    return at - (at - anchor) % width(timeframe)


def _calendar(plan: trials.Plan, m: auth.Mandate) -> None:
    scans = plan.expected_scans
    start, end = plan.standards.evaluation_ms, plan.standards.end_ms
    slots = 0
    for tf, count in Counter(c.tracking.timeframe for c in m.cohort).items():
        step = width(tf)
        first = cutoff(start, tf)
        if first < start:
            first += step
        for t in range(first, end, step):
            slots += count
            idx = bisect_left(scans, t)
            if idx == len(scans) or not 0 < scans[idx] - t < min(
                m.max_scan_age_ms, step
            ):
                raise Conflict("bar_schedule_incomplete")
    if (
        slots < auth.MIN_FORWARD_SIGNALS
        or plan.pool
        and len({c.tracking.family for c in m.cohort}) < plan.pool.min_families
    ):
        raise Conflict("insufficient_study_opportunities")


class Design(Frozen):
    mandate: auth.Mandate
    comparison: trials.Plan
    sources: campaigns.Registration

    def protocol(self) -> auth.Protocol:
        plan = self.comparison
        s = plan.standards
        study = plan.pool
        if not study:
            raise Conflict("pool_plan_required")
        counts = Counter(at // DAY for at in plan.expected_scans)
        return auth.Protocol(
            design=self.mandate.design,
            standards=s,
            schedule=identity(plan.expected_scans),
            expected_by_day=tuple(
                counts[d] for d in range(s.evaluation_ms // DAY, s.end_ms // DAY)
            ),
            campaign=plan.trial_id,
            source=identity(self.sources),
            min_families=study.min_families,
            cash_benchmark=study.cash_comparison,
        )

    def check(self, trust: auth.Trust, build: str) -> None:
        m = self.mandate
        m.check(trust, build)
        p = m.proposal
        plan = self.comparison
        src = self.sources
        study = plan.pool
        s = plan.standards
        init = plan.initial
        if (
            not study
            or plan.mode != "shadow"
            or s.evaluation_ms % DAY
            or s.end_ms % DAY
            or s.end_ms - s.evaluation_ms < DAY * max(auth.MIN_FORWARD_DAYS, s.block_days * s.min_blocks)
            or s.end_ms > p.start_ms
            or s.declared_ms < m.policy.effective_ms
            or plan.policy.model_copy(update={"scope": m.policy.scope}) != m.policy
            or init.start_usd != init.equity_usd
            or init.high_water_usd != init.equity_usd
            or init.daily_floor_usd != init.start_usd * (1 - m.limits.day_loss)
            or init.drawdown_floor_usd != init.start_usd * (1 - m.limits.drawdown)
            or (study.minimum_balance, study.maximum_balance)
            != (p.min_equity, p.max_equity)
            or study.cohort != m.design
            or study.routes != m.routes
            or study.limits != m.limits
            or study.reservation != p.reservation
            or study.protection_ms > 10000
            or plan.fee_bps < m.max_fee_bps
            or not plan.late_ms
            or not 0 < src.capture_lag_ms <= 60000
            or not s.horizon_after_decision_ms
            or not s.markout_after_arrival_ms
            or max(s.horizon_after_decision_ms, s.markout_after_arrival_ms)
            >= src.capture_lag_ms
            or set(src.sources) != campaigns.REQUIRED
            or src.recorder != trust.observer.name
            or src.scope != plan.policy.scope.key
            or src.manifest != study.source_manifest
            or any(
                len(h) != 64 or any(ch not in "0123456789abcdef" for ch in h)
                for h in src.sources.values()
            )
            or plan.roster != tuple(sorted(p.bindings))
            or len(plan.profiles) != len(m.cohort)
        ):
            raise Conflict("study_scope_changed")
        _calendar(plan, m)
        by_id = {x.strategy: x for x in study.templates}
        for c in m.cohort:
            t = by_id.get(c.tracking.strategy)
            if (
                not t
                or t.fingerprint != c.tracking.key
                or c.terms.contract not in plan.profiles
                or t.terms(c.terms.contract, c.terms.reference) != c.terms
                or c.tracking.bound_ms > s.declared_ms
                or t.asset != c.tracking.asset
            ):
                raise Conflict("study_terms_changed")


class Registered(Frozen):
    design: Design
    registration: auth.Seal

    def verify(self, trust: auth.Trust, build: str) -> auth.Protocol:
        self.design.check(trust, build)
        d = self.design.protocol()
        s = d.standards
        self.registration.check(trust, "register", d.key, s.evaluation_ms)
        if not s.declared_ms <= self.registration.issued_ms < s.evaluation_ms:
            raise Conflict("registration_too_late")
        return d


class Observation(Frozen):
    """Independently acquired closed-bar signals and market, outcome and protection clocks."""

    receipt: campaigns.Receipt
    reading: feed.Reading
    market_source: auth.Digest
    account_source: auth.Digest
    arrival_source: auth.Digest
    incumbent_source: auth.Digest
    operating_log: auth.Digest


class BenchmarkSize(Frozen):
    """Observed incumbent sizing, independent of the pool's choice of tier."""

    units: Amount
    reference_usd: Positive
    risk_usd: Amount
    first_quote: Quote


class Measurements(Frozen):
    """Only measured inputs from the preregistered sensor. It cannot specify a pool order."""

    trial_id: auth.Digest
    manifest: auth.Digest
    snapshot: PortfolioSnapshot
    entries: tuple[Arrival, ...]
    incumbent: dict[Key, BenchmarkSize]
    protected_ms: dict[Key, Millis | None]
    regime: Key
    watch: tuple[pool_path.Span, ...]
    flow_usd: Number
    opening_prices: dict[Key, Positive]
    funding_complete: StrictBool
    monitored_since_ms: Millis
    observed_ms: Millis
    continuous: StrictBool
    explained: StrictBool
    unauthorized: Millis
    duplicates: Millis
    missed_stops: Millis
    unresolved: Millis
    market_source: auth.Digest
    account_source: auth.Digest
    arrival_source: auth.Digest
    incumbent_source: auth.Digest
    operating_log: auth.Digest


def _project(
    d: Design,
    c: auth.Candidate,
    r: signals.Indication,
    snap: PortfolioSnapshot,
    legacy: BenchmarkSize,
) -> EntryIntent:
    m = d.mandate
    market = next((x for x in snap.markets if x.asset == r.asset), None)
    first = legacy.first_quote
    if (
        not r.entry
        or not market
        or legacy.units
        and not legacy.risk_usd
        or not first.actionable
        or not r.known_ms - m.max_mark_age_ms
        <= first.at_ms
        <= first.received_ms
        <= r.known_ms
    ):
        raise Conflict("measured_order_incomplete")
    expires = (
        min(r.cutoff_ms, r.known_ms, r.review.checked_ms if r.review else r.known_ms)
        + m.max_scan_age_ms
    )
    i, _ = signals.project_order(
        c,
        market,
        d.comparison.fee_bps,
        snap.as_of_ms,
        r.entry,
        r.reference,
        r.atr,
        r.bar_ms,
        r.cutoff_ms,
        r.known_ms,
        expires,
    )
    return i.model_copy(
        update={
            "scope": snap.scope,
            "gate": r.blocked,
            "first_quote": first,
            "legacy_units": legacy.units,
            "legacy_reference_usd": legacy.reference_usd,
            "legacy_risk_usd": legacy.risk_usd,
        }
    )


def assemble(d: Design, reading: feed.Reading, x: Measurements) -> Observation:
    """Join independent market and kernel observations inside the original capture window."""
    plan = d.comparison
    snap = x.snapshot
    at = snap.as_of_ms
    pos = bisect_left(plan.expected_scans, at)
    if (
        x.trial_id != plan.trial_id
        or x.manifest != d.sources.manifest
        or pos == len(plan.expected_scans)
        or plan.expected_scans[pos] != at
    ):
        raise Conflict("measurement_scope_changed")
    prior = plan.expected_scans[pos - 1] if pos else plan.standards.evaluation_ms - 1
    check_reading(d, reading, at, prior)
    by_id = {c.tracking.strategy: c for c in d.mandate.cohort}
    names = {r.strategy for r in reading.reports if r.entry}
    if (
        set(x.incumbent) != names
        or set(x.protected_ms) != names
        or {q.asset for q in x.entries} != {r.asset for r in reading.reports if r.entry}
    ):
        raise Conflict("observation_sources_incomplete")
    members = []
    facts = []
    intents = []
    sides = []
    for r in sorted(reading.reports, key=lambda v: v.strategy):
        c = by_id[r.strategy]
        members.append(
            Member(
                strategy_id=r.strategy, outcome="candidates" if r.entry else "no_signal"
            )
        )
        sides.extend(
            (r.strategy, r.asset, side)
            for side, stamp in r.exits.items()
            if prior < stamp <= at
        )
        if r.entry:
            i = _project(d, c, r, snap, x.incumbent[r.strategy])
            intents.append(i)
            facts.append(
                SignalFact(
                    intent=i.intent_id,
                    available_ms=r.known_ms,
                    reference=r.reference,
                    fingerprint=r.binding,
                    protected_ms=x.protected_ms[r.strategy],
                )
            )
    b = seal(
        mode="shadow",
        run_id=x.trial_id,
        snapshot=snap,
        policy=plan.policy,
        expected=plan.roster,
        members=members,
        intents=intents,
        deadline_ms=at + min(1000, d.mandate.max_mark_age_ms),
    )
    f = Frame(
        batch=b,
        regime=x.regime,
        entries=x.entries,
        exit_sides=tuple(sorted(sides)),
        watch=x.watch,
        flow_usd=x.flow_usd,
        opening_prices=x.opening_prices,
        funding_complete=x.funding_complete,
        pool_signals=tuple(facts),
    )
    receipt = campaigns.Receipt(
        trial_id=x.trial_id,
        recorder=d.sources.recorder,
        manifest=x.manifest,
        frame=f,
        monitored_since_ms=x.monitored_since_ms,
        observed_ms=x.observed_ms,
        continuous=x.continuous,
        explained=x.explained,
        unauthorized=x.unauthorized,
        duplicates=x.duplicates,
        missed_stops=x.missed_stops,
        unresolved=x.unresolved,
    )
    o = Observation(
        receipt=receipt,
        reading=reading,
        market_source=x.market_source,
        account_source=x.account_source,
        arrival_source=x.arrival_source,
        incumbent_source=x.incumbent_source,
        operating_log=x.operating_log,
    )
    _check_observation(d, o)
    return o


class Health(Frozen):
    campaign: auth.Digest
    since_ms: Millis
    at_ms: Millis
    market: StrictBool
    scanner: StrictBool
    incumbent: StrictBool
    protection: StrictBool
    differences_explained: StrictBool
    incidents: tuple[Key, ...]
    source: auth.Digest


class Report(Frozen):
    declaration: auth.Protocol
    registration: auth.Seal
    study: auth.Results
    observed: auth.Seal


def check_reading(d: Design, reading: feed.Reading, at: int, prior: int) -> None:
    m = d.mandate
    by_id = {c.tracking.strategy: c for c in m.cohort}
    if (
        reading.failed
        or reading.design != m.design
        or len(reading.reports) != len(m.cohort)
        or {r.strategy for r in reading.reports} != set(by_id)
        or not prior < reading.observed_ms <= at
        or at - reading.observed_ms >= m.max_scan_age_ms
    ):
        raise Conflict("unexpected_study_reading")
    for r in reading.reports:
        c = by_id[r.strategy]
        if (
            r.binding != c.tracking.key
            or r.result != c.tracking.result
            or r.asset != c.tracking.asset
            or r.bar_ms != r.cutoff_ms
            or r.cutoff_ms != cutoff(at, c.tracking.timeframe)
            or not r.bar_ms <= r.known_ms <= reading.observed_ms
            or r.known_ms <= prior
            or at - r.known_ms >= m.max_scan_age_ms
            or (r.entry and r.bar_ms <= prior)
        ):
            raise Conflict("unexpected_scanner_bar")


def _exits(d: Design, o: Observation) -> None:
    frame = o.receipt.frame
    at = frame.batch.snapshot.as_of_ms
    schedule = d.comparison.expected_scans
    pos = bisect_left(schedule, at)
    if pos == len(schedule) or schedule[pos] != at:
        raise Conflict("unexpected_scan_time")
    prior = schedule[pos - 1] if pos else d.comparison.standards.evaluation_ms - 1
    check_reading(d, o.reading, at, prior)
    by_id = {c.tracking.strategy: c for c in d.mandate.cohort}
    expected = set()
    for r in o.reading.reports:
        c = by_id[r.strategy]
        tf = c.tracking.timeframe
        directions = c.directions or (c.template.side,)
        if (
            r.cutoff_ms != cutoff(at, tf)
            or r.known_ms <= prior
            or r.exit
            or any(
                side not in directions
                or value != cutoff(value, tf)
                or value > r.cutoff_ms
                for side, value in r.exits.items()
            )
            or (r.cutoff_ms <= prior and r.entry)
        ):
            raise Conflict("unexpected_scanner_bar")
        for side, ms in r.exits.items():
            if prior < ms <= at:
                if ms != r.cutoff_ms:
                    raise Conflict("previous_bar_exit_missing")
                expected.add((r.strategy, r.asset, side))
    # A legacy strategy/asset exit is unambiguous only for a one-way strategy.
    actual = set(frame.exit_sides)
    for strategy, asset in (
        *frame.exit_legs,
        *((s, None) for s in frame.exit_strategies),
    ):
        c = by_id.get(strategy)
        if not c or asset not in (None, c.tracking.asset) or len(c.directions) > 1:
            raise Conflict("ambiguous_observed_exit")
        actual.add(
            (strategy, c.tracking.asset, (c.directions or (c.template.side,))[0])
        )
    if expected != actual:
        raise Conflict("observed_exit_mismatch")


def _check_observation(d: Design, o: Observation) -> tuple[str, ...]:
    """Refuse truncated or substituted signals even if submitted by a trusted sensor."""
    m = d.mandate
    b = o.receipt.frame.batch
    f = o.receipt.frame
    at = b.snapshot.as_of_ms
    roster = {r.strategy: r for r in o.reading.reports}
    inputs = {i.strategy_id: i for i in b.intents}
    facts = {q.intent: q for q in f.pool_signals}
    markets = {v.asset: v for v in b.snapshot.markets}
    if (
        o.reading.design != m.design
        or len(roster) != len(o.reading.reports)
        or set(roster) != set(m.proposal.bindings)
        or not 0 <= at - o.reading.observed_ms <= m.max_scan_age_ms
        or len(inputs) != len(b.intents)
        or len(facts) != len(b.intents)
        or not inputs.keys() <= roster.keys()
        or f.watcher_down
        or f.reconstructed
        or f.regime == "unknown"
        or not f.funding_complete
        or not o.receipt.continuous
        or not o.receipt.explained
        or not markets.keys() == m.proposal.routes.keys()
        or any(v.coin_leverage != m.proposal.leverage[k] for k, v in markets.items())
        or any(
            (
                o.receipt.duplicates,
                o.receipt.unauthorized,
                o.receipt.unresolved,
                o.receipt.missed_stops,
            )
        )
    ):
        raise Conflict("observed_scope_mismatch")
    _exits(d, o)
    index = bisect_left(d.comparison.expected_scans, at)
    if f.funding or not index and (f.watch or f.opening_prices):
        raise Conflict("ambiguous_hourly_settlement")
    if index:
        pool_path.verify(
            f.watch,
            b.snapshot.markets[0],
            d.comparison.expected_scans[index - 1],
            at,
            m.max_mark_age_ms,
            f.opening_prices,
        )
    expected = tuple(
        Member(strategy_id=k, outcome="candidates" if roster[k].entry else "no_signal")
        for k in sorted(roster)
    )
    if (
        b.members != expected
        or b.run_id != d.comparison.trial_id
        or b.policy != d.comparison.policy
        or b.expected != d.comparison.roster
        or b.mode != "shadow"
        or b.deadline_ms != at + m.max_mark_age_ms
        or issues(b)
        or f.retired_minima
        or f.opening_equity_usd is not None
        or {q.asset for q in f.entries} != {i.asset for i in b.intents}
        or not set(dict(f.funding)) <= markets.keys()
        or not set(f.opening_prices) <= markets.keys()
    ):
        raise Conflict("observed_batch_changed")
    for route in m.routes:
        mk = markets[route.asset]
        if (
            not mk.quote
            or not mk.quote.actionable
            or at - mk.at_ms > m.max_mark_age_ms
            or at - mk.quote.at_ms > m.max_mark_age_ms
            or mk.step != Decimal(1).scaleb(-route.size_decimals)
            or mk.tick != Decimal(1).scaleb(route.size_decimals - 6)
            or mk.minimum_usd != 10
            or mk.upper_price != max(mk.mark, mk.quote.ask) * (1 + m.limits.max_ioc)
            or mk.revision != route.revision
        ):
            raise Conflict("observed_market_changed")
    eligible = []
    for c in m.cohort:
        t = c.tracking
        r = roster[t.strategy]
        i = inputs.get(t.strategy)
        if (
            r.binding != t.key
            or r.result != t.result
            or r.asset != t.asset
            or r.bar_ms != r.cutoff_ms
            or not r.bar_ms <= r.known_ms <= o.reading.observed_ms
            or r.exit
            or any(x > r.cutoff_ms for x in r.exits.values())
            or markets[t.asset].revision != c.template.metadata_revision
            or bool(r.entry) != bool(i)
            or r.blocked == "simultaneous_directions"
            or r.blocked == "closed_bar_expired"
            and at - r.cutoff_ms <= m.max_scan_age_ms
        ):
            raise Conflict("observed_signal_missing")
        if not i:
            continue
        fact = facts.get(i.intent_id)
        if (
            not fact
            or fact.ambiguous
            or fact.reference != r.reference
            or fact.fingerprint != t.key
            or fact.available_ms != r.known_ms
            or not 0 <= at - r.bar_ms < m.max_scan_age_ms
            or i.expires_ms <= at
            or i.legacy_units is None
            or not i.legacy_reference_usd
            or i.legacy_risk_usd is None
            or not i.first_quote
            or i
            != _project(
                d,
                c,
                r,
                b.snapshot,
                BenchmarkSize(
                    units=i.legacy_units,
                    reference_usd=i.legacy_reference_usd,
                    risk_usd=i.legacy_risk_usd,
                    first_quote=i.first_quote,
                ),
            )
        ):
            raise Conflict("observed_signal_changed")
        if not i.gate:
            if not r.review:
                raise Conflict("missing_eligibility_proof")
            r.review.check(c, at, m.max_scan_age_ms)
            eligible.append(identity(t.key, i.side, i.bar_ms))
    return tuple(eligible)


def _sign(
    trust: auth.Trust,
    key: Ed25519PrivateKey,
    subject: str,
    purpose: auth.Purpose,
    now: int,
    end: int,
) -> auth.Seal:
    if (
        purpose not in {"capture", "observations"}
        or not now < end
        or key.public_key().public_bytes_raw().hex() != trust.observer.public
    ):
        raise Conflict("recorder_identity_changed")
    return auth.Seal(
        issued_ms=now,
        expires_ms=end,
        signature=key.sign(auth.message(trust, purpose, subject, now, end)).hex(),
    )


class Recorder:
    """One private recorder per registered policy. No trade or account permissions."""

    def __init__(
        self,
        c: sqlite3.Connection,
        trust: auth.Trust,
        registered: Registered,
        build: str,
        key: Ed25519PrivateKey,
    ) -> None:
        self.c, self.trust, self.registration, self.key = c, trust, registered, key
        self.d = registered.design
        self.protocol = registered.verify(trust, build)
        self.s = self.protocol.standards
        self.trial = self.protocol.campaign
        self.end = self.d.mandate.protect_until_ms
        self.genesis = identity(
            "hl-forward-journal-v1",
            trust.key,
            self.protocol.key,
            registered.registration,
        )
        if self.key.public_key().public_bytes_raw().hex() != trust.observer.public:
            raise Conflict("recorder_identity_changed")

    def start(self, now: int) -> None:
        self.registration.registration.check(
            self.trust, "register", self.protocol.key, now
        )
        with custody.write(self.c):
            schema.install(self.c)
            self.c.execute("""CREATE TABLE IF NOT EXISTS observations(
                number INTEGER PRIMARY KEY,kind TEXT NOT NULL,at_ms INTEGER NOT NULL,
                received_ms INTEGER NOT NULL,digest TEXT NOT NULL UNIQUE,
                seal TEXT NOT NULL,payload TEXT NOT NULL,UNIQUE(kind,at_ms))""")
            self.c.execute(
                "CREATE TABLE IF NOT EXISTS report(id INTEGER PRIMARY KEY,result TEXT NOT NULL)"
            )
            first = self.c.execute(
                "SELECT kind,payload FROM observations WHERE number=1"
            ).fetchone()
            if first:
                if first != ("start", self.genesis):
                    raise Conflict("observation_design_changed")
                return
            if (
                now >= self.s.evaluation_ms
                or campaigns.start(self.c, self.d.comparison, self.d.sources, now)
                != self.trial
            ):
                raise Conflict("prospective_start_required")
            self._append("start", now, now, self.genesis)

    def _append(self, kind: str, at: int, now: int, payload: str) -> None:
        last = self.c.execute(
            "SELECT number,digest,received_ms FROM observations ORDER BY number DESC LIMIT 1"
        ).fetchone()
        n, previous, received = last or (0, self.genesis, 0)
        if (
            not self.c.in_transaction
            or now < max(received, at)
            or self.c.execute("SELECT 1 FROM report").fetchone()
        ):
            raise Conflict("observation_clock_changed")
        digest = identity(self.genesis, previous, n + 1, kind, at, now, payload)
        seal = _sign(self.trust, self.key, digest, "capture", now, self.end)
        self.c.execute(
            "INSERT INTO observations VALUES(?,?,?,?,?,?,?)",
            (n + 1, kind, at, now, digest, encode(seal), payload),
        )

    def _health(self, h: Health, prior: int, now: int) -> None:
        if (
            h.campaign != self.trial
            or h.since_ms > prior
            or h.at_ms <= prior
            or not 0 <= now - h.at_ms <= 10000
            or h.at_ms - prior > 60000
            or h.incidents
            or not all(
                (
                    h.market,
                    h.scanner,
                    h.incumbent,
                    h.protection,
                    h.differences_explained,
                )
            )
        ):
            raise Conflict("monitoring_gap")

    def heartbeat(self, h: Health, now: int) -> bool:
        with custody.write(self.c):
            saved = self.c.execute(
                "SELECT at_ms,payload,received_ms FROM observations WHERE kind='health' ORDER BY at_ms DESC LIMIT 1"
            ).fetchone()
            if saved and h.at_ms == saved[0]:
                if saved[1] != encode(h):
                    raise Conflict("health_rewritten")
                return False
            if saved and now - saved[2] > 60000:
                raise Conflict("recorder_gap")
            self._health(h, saved[0] if saved else self.s.evaluation_ms, now)
            self._append("health", h.at_ms, now, encode(h))
        return True

    def capture(self, item: Observation, now: int) -> bool:
        _check_observation(self.d, item)
        at = item.receipt.frame.batch.snapshot.as_of_ms
        with custody.write(self.c):
            prior = self.c.execute(
                "SELECT payload FROM observations WHERE kind='scan' AND at_ms=?", (at,)
            ).fetchone()
            if prior:
                if prior[0] != encode(item):
                    raise Conflict("scan_rewritten")
                return False
            n = self.c.execute(
                "SELECT count(*) FROM observations WHERE kind='scan'"
            ).fetchone()[0]
            scans = self.d.comparison.expected_scans
            if n >= len(scans) or at != scans[n]:
                raise Conflict("missed_registered_scan")
            if item.receipt.trial_id != self.trial or not campaigns.record(
                self.c, item.receipt, now
            ):
                raise Conflict("observation_registration_changed")
            self._append("scan", at, now, encode(item))
        return True

    def status(self) -> dict[str, Any]:
        n = self.c.execute(
            "SELECT count(*) FROM observations WHERE kind='scan'"
        ).fetchone()[0]
        latest = self.c.execute(
            "SELECT max(at_ms) FROM observations WHERE kind='health'"
        ).fetchone()[0]
        return {
            "trial": self.trial,
            "observed": n,
            "expected": len(self.d.comparison.expected_scans),
            "last_monitor_ms": latest,
            "ends_ms": self.s.end_ms,
            "activation_allowed": False,
        }

    def _audit(
        self, now: int
    ) -> tuple[list, tuple[str, ...], str, dict[int, list[str]]]:
        if now < self.s.end_ms:
            raise Conflict("campaign_open")
        cursor = self.c.execute("SELECT * FROM observations ORDER BY number")
        previous = self.genesis
        heartbeat = self.s.evaluation_ms
        last_clock = last_pulse = 0
        ids = set()
        frames = []
        days: dict[int, list[str]] = {}
        seq = 0
        while rows := cursor.fetchmany(CHUNK):
            for n, kind, at, received, digest, signature, payload in rows:
                seq += 1
                if (
                    n != seq
                    or digest
                    != identity(self.genesis, previous, n, kind, at, received, payload)
                    or not max(last_clock, at) <= received <= now
                ):
                    raise Conflict("recorder_chain_changed")
                stamp = auth.Seal.model_validate_json(signature)
                stamp.check(self.trust, "capture", digest, received)
                if stamp.issued_ms != received:
                    raise Conflict("recorder_clock_changed")
                last_clock, previous = received, digest
                if n == 1:
                    if (
                        kind != "start"
                        or payload != self.genesis
                        or not self.s.declared_ms <= at == received < heartbeat
                    ):
                        raise Conflict("recorder_start_changed")
                    continue
                if kind == "health":
                    health = Health.model_validate_json(payload)
                    self._health(health, heartbeat, received)
                    if (
                        health.at_ms != at
                        or received - (last_pulse or self.s.evaluation_ms) > 60000
                    ):
                        raise Conflict("recorder_gap")
                    heartbeat, last_pulse = at, received
                    continue
                if kind != "scan":
                    raise Conflict("unknown_observation")
                o = Observation.model_validate_json(payload)
                item = o.receipt
                campaigns._verify(self.d.comparison, self.d.sources, item, received)
                if (
                    item.trial_id != self.trial
                    or item.frame.batch.snapshot.as_of_ms != at
                    or item.monitored_since_ms
                    > (
                        frames[-1].batch.snapshot.as_of_ms
                        if frames
                        else self.s.evaluation_ms
                    )
                ):
                    raise Conflict("scan_coverage_gap")
                signals_seen = _check_observation(self.d, o)
                if ids.intersection(signals_seen):
                    raise Conflict("repeated_signal")
                ids.update(signals_seen)
                days.setdefault(at // DAY, []).append(digest)
                frames.append(item.frame)
        if (
            heartbeat < self.s.end_ms
            or tuple(f.batch.snapshot.as_of_ms for f in frames)
            != self.d.comparison.expected_scans
            or len(ids) < auth.MIN_FORWARD_SIGNALS
        ):
            raise Conflict("monitoring_incomplete")
        return frames, tuple(sorted(ids)), previous, days

    def finish(self, now: int) -> Report:
        """Recompute all four paths from signed records, never from a supplied score."""
        from forven.portfolio.replay import simulate

        plan = self.d.comparison
        with self.c:
            self.c.execute("BEGIN")
            frames, ids, archive, days = self._audit(now)
            prior = self.c.execute("SELECT result FROM report WHERE id=1").fetchone()
        tape = Replay.model_validate(
            {
                **plan.model_dump(exclude={"initial", "policy"}),
                "provenance": "prospective",
                "frames": tuple(frames),
            }
        )
        if trials.protocol(tape) != plan:
            raise Conflict("trial_changed")
        with custody.write(self.c):
            reg = trials.assignment(
                self.c, tape, trials.prepare(plan), tape.run_id, now, recorded=True
            )
        if reg.get("reason"):
            raise Conflict("prospective_assignment_failed")
        result = simulate(
            tape,
            registration={**reg, "source_verified": True, "source_digest": archive},
        )
        comparison = result.summary["comparison"]
        if comparison["reasons"] or comparison["result"] != "research_threshold_met":
            raise Conflict(
                "study_failed_" + next(iter(comparison["reasons"]), "threshold")
            )
        baseline, normal = (r.report for r in result.paths)
        stress_base, stress = (r.report for r in result.stressed)
        if [x["arm"] for x in (baseline, normal, stress_base, stress)] != [
            "strict",
            "pool",
            "strict",
            "pool",
        ]:
            raise Conflict("replay_arms_changed")

        def day(r: dict, d: int) -> Decimal:
            if str(d) not in r["daily_usd"]:
                raise Conflict("daily_mark_missing")
            return decimal(r["daily_usd"][str(d)])

        regimes = {}
        for f in frames:
            regimes.setdefault(f.batch.snapshot.as_of_ms // DAY, f.regime)
        daily = tuple(
            auth.SessionDay(
                day=d,
                candidate=day(normal, d),
                incumbent=day(baseline, d),
                adverse_candidate=day(stress, d),
                adverse_incumbent=day(stress_base, d),
                cash=0,
                expected=self.protocol.expected_by_day[d - self.s.evaluation_ms // DAY],
                observed=len(rows),
                regime=regimes[d],
                source=identity(self.protocol.key, d, rows),
            )
            for d, rows in sorted(days.items())
        )
        paths = normal, stress
        stop_times = [
            x.protected_ms - f.batch.snapshot.as_of_ms
            for f in frames
            for x in f.pool_signals
            if x.protected_ms is not None
        ]
        if not stop_times or min(stop_times) < 0:
            raise Conflict("protection_clock_missing")
        study = auth.Results(
            protocol=self.protocol.key,
            source="prospective_hl",
            archive=archive,
            trace=identity(
                "hl-paired-trace-v1",
                result.run_id,
                comparison,
                normal,
                baseline,
                stress,
                stress_base,
            ),
            signals=ids,
            days=daily,
            peak_holding_ms=max(
                r["longest_holding_ms"] for r in (*paths, baseline, stress_base)
            ),
            families={
                x["family"]: x["excluding_family_usd"]
                for x in comparison["family_sensitivity"]
            },
            fills=normal["fills"],
            benchmark_fills=baseline["fills"],
            adverse_benchmark_fills=stress_base["fills"],
            adverse_fills=stress["fills"],
            settled=normal["closes"],
            participation=min(decimal(r["participation"]) for r in paths),
            worst_drawdown=max(decimal(r["max_drawdown"]) for r in paths),
            tail_loss_usd=max(decimal(r["tail_loss_usd"]) for r in paths),
            p95_latency_ms=max(r["p95_latency_ms"] for r in paths),
            shortfall_bps=max(decimal(r["shortfall_bps"]) for r in paths),
            max_stop_ms=max(stop_times),
            faults=(),
        )
        study.assess(self.protocol)
        if prior:
            prev = Report.model_validate_json(prior[0])
            prev.observed.check(self.trust, "observations", study.key, now)
            if (
                prev.study != study
                or prev.declaration != self.protocol
                or prev.registration != self.registration.registration
            ):
                raise Conflict("observation_result_changed")
            return prev
        summary = Report(
            declaration=self.protocol,
            registration=self.registration.registration,
            study=study,
            observed=_sign(
                self.trust, self.key, study.key, "observations", now, self.end
            ),
        )
        with custody.write(self.c):
            if self.c.execute(
                "SELECT digest FROM observations ORDER BY number DESC LIMIT 1"
            ).fetchone() != (archive,):
                raise Conflict("observation_archive_advanced")
            self.c.execute("INSERT INTO report VALUES(1,?)", (encode(summary),))
        return summary
