"""Explicit service commands. With no arguments only a disconnected readiness check runs."""

from __future__ import annotations

import argparse
from bisect import bisect_left
import os
import sqlite3
import sys
import time
from contextlib import closing, ExitStack
from pathlib import Path
from typing import Callable, Any, get_args

from forven.exchange.pool_live import (
    authority as auth,
    artifacts,
    capacity,
    blueprint,
    facts,
    controls,
    custody,
    display,
    feed,
    forward,
    review,
    journal,
    operator,
    readiness,
    relay,
    supervisor,
    settlement,
    watchdog,
)
from forven.exchange.pool_live.account_stream import AccountStream
from forven.exchange.pool_live.transport import Info, Budget, Window, tls_client, utc_ms
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode, identity


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="python -m forven.exchange.pool_live",
        description=__doc__,
        allow_abbrev=False,
    )
    cmd = root.add_subparsers(dest="task")

    def sub(name: str, help_: str) -> argparse.ArgumentParser:
        return cmd.add_parser(name, help=help_, allow_abbrev=False)

    check = sub("check", "Read only the supplied public receipts and installed build")
    for field in ("trust", "approval", "public", "alert"):
        check.add_argument("--" + field, type=Path)
    sub("build-id", "Hash this exact Python execution build")
    sub("schemas", "Export JSON schemas without loading a profile")
    p = sub(
        "capacity", "Recompute a retained size survey without connecting to an account"
    )
    for field in ("trust", "mandate", "records"):
        p.add_argument("--" + field, type=Path, required=True)
    p = sub(
        "screen",
        "Inspect selected paper verdicts for drafting, without submitting any tests",
    )
    for field in ("trust", "root", "profile-db"):
        p.add_argument("--" + field, type=Path, required=True)
    p.add_argument("--strategy", action="append", required=True)
    p.add_argument(
        "--existing",
        action="store_true",
        help="Check selected existing trials against this account's migration history",
    )
    p = sub(
        "scope",
        "Calculate public deployment identities and optional offline instrument revision",
    )
    p.add_argument("--trust", required=True, type=Path)
    p.add_argument("--metadata", type=Path)
    p.add_argument("--coin")
    p = sub(
        "draft",
        "Derive an unsigned comparison and mandate from explicit policy choices",
    )
    for field in ("trust", "root", "blueprint"):
        p.add_argument("--" + field, required=True, type=Path)
    p = sub("prepare", "Check offline reports and prepare an unsigned handoff")
    for field in ("trust", "mandate", "report", "records", "root"):
        p.add_argument("--" + field, type=Path, required=True)
    for name in ("examine", "sign"):
        p = sub(
            name,
            "Inspect a typed offline review"
            if name == "examine"
            else "Sign an explicitly reviewed document",
        )
        p.add_argument("purpose", choices=get_args(review.Purpose))
        p.add_argument("--trust", type=Path, required=True)
        p.add_argument("--document", type=Path, required=True)
        p.add_argument("--records", type=Path, help="Required for review and mandate")
        if name == "sign":
            p.add_argument("--root", type=Path, required=True)
            p.add_argument("--account", required=True)
            p.add_argument("--confirm-document", required=True)
    for task, title in (
        (
            "record",
            "Record a registered forward comparison with no exchange credentials",
        ),
        ("score", "Verify and score a completed prospective observation log"),
        ("init", "Prepare a new, empty private service directory"),
        ("guardian", "Grant short exclusive signer leases from the independent fence"),
        ("revoke", "Permanently fence the current guardian epoch"),
        ("observer", "Read an explicit app database and publish control witnesses"),
        ("watchdog", "Watch a signed public receipt from a separate host"),
        ("scanner", "Read the approved paper cohort through the shared kernel"),
        (
            "command",
            "Issue a single command to a local outbox for independent delivery",
        ),
        ("supervise", "Open live network connections in a paused signer process"),
        ("inspect", "Fetch a read-only account census without a signing key"),
    ):
        p = sub(task, title)
        p.add_argument("--trust", required=True, type=Path)
        if task != "inspect":
            p.add_argument("--root", required=True, type=Path)
        if task in ("record", "score"):
            p.add_argument("--study", required=True, type=Path)
        elif task == "scanner":
            source = p.add_mutually_exclusive_group(required=True)
            source.add_argument("--approval", type=Path)
            source.add_argument("--study", type=Path)
        elif task not in ("init", "revoke", "inspect"):
            p.add_argument("--approval", required=True, type=Path)
        if task in ("init", "supervise"):
            p.add_argument("--anchor", type=Path, required=task == "supervise")
        if task == "init":
            p.add_argument(
                "--role",
                required=True,
                choices=(
                    "signer",
                    "guardian",
                    "observer",
                    "watchdog",
                    "scanner",
                    "operator",
                    "reviewer",
                    "recorder",
                ),
            )
        if task in ("guardian", "observer", "watchdog", "scanner", "record"):
            p.add_argument("--once", action="store_true")
        if task in ("observer", "scanner"):
            p.add_argument("--profile-db", required=True, type=Path)
        if task in ("supervise", "revoke", "inspect", "command"):
            p.add_argument("--account", required=True)
        if task in ("inspect", "supervise"):
            p.add_argument("--network", choices=("testnet", "mainnet"), required=True)
        if task == "inspect":
            p.add_argument("--mandate", type=Path, required=True)
            p.add_argument("--read-only", required=True, action="store_true")
            p.add_argument(
                "--records",
                type=Path,
                help="Save redacted account and initial size observations in an empty private directory",
            )
        if task == "supervise":
            p.add_argument("--accept-packet", required=True)
        if task == "revoke":
            p.add_argument("--epoch", type=int, required=True)
        if task == "command":
            p.add_argument("action", choices=get_args(controls.Control))
            p.add_argument("--confirm", required=True)
            p.add_argument("--reason", required=True)
            p.add_argument("--subject")
            p.add_argument("--resolution")
            p.add_argument(
                "--review", help="Exact reviewed risk or emergency pair digest"
            )
            p.add_argument("--exception-ms", type=int)
    return root


def _role(box: relay.Spool, role: str, trust: auth.Trust) -> None:
    spec = custody.load_json(box.root / "service.json")
    if spec != {"role": role, "trust": trust.key}:
        raise Conflict("wrong_service_directory")


def initialize(
    path: Path, trust: auth.Trust, role: str, anchor: Path | None = None
) -> None:
    if role not in {
        "guardian",
        "observer",
        "watchdog",
        "scanner",
        "operator",
        "signer",
        "reviewer",
        "recorder",
    } or (role == "signer") != (anchor is not None):
        raise Conflict("inconsistent_role")
    for p in (path, anchor):
        if p is not None and (
            not p.is_absolute()
            or p.resolve() != p
            or p.exists()
            or not p.parent.is_dir()
        ):
            raise Conflict("new_absolute_path_required")
    if anchor and (path == anchor or path in anchor.parents or anchor in path.parents):
        raise Conflict("independent_anchor_required")
    path.mkdir(mode=0o700)
    for name in ("in", "out"):
        (path / name).mkdir(mode=0o700)
    box = relay.Spool(path)
    if role == "guardian":
        with closing(custody.database(path / "guardian.sqlite", create=True)) as guard:
            custody.guardian_schema(guard)
    elif role == "recorder":
        with closing(custody.database(path / "campaign.sqlite", create=True)):
            pass
    elif role == "signer" and anchor:
        anchor.mkdir(mode=0o700)
        with (
            closing(custody.database(path / "ledger.sqlite", create=True)) as db,
            closing(custody.database(anchor / "fence.sqlite", create=True)) as fence,
        ):
            journal.install(db, fence, trust)
        custody.publish(anchor / "requests.json", Window())
    custody.publish(box.root / "service.json", {"role": role, "trust": trust.key})


def _load(args: argparse.Namespace, trust: auth.Trust) -> tuple[auth.Approved, str]:
    a = relay.document(args.approval, auth.Approved)
    m = a.packet.mandate
    build = auth.build_id()
    now = utc_ms()
    a.check(trust, build, min(now, m.proposal.expires_ms - 1))
    if now >= m.protect_until_ms:
        raise Conflict("custody_expired")
    return a, build


def _schedule(step: Callable[[], Any], delay: float, once: bool) -> None:
    previous = None
    while True:
        try:
            step()
            current = "ok"
        except (ValueError, ArithmeticError, OSError, sqlite3.DatabaseError) as exc:
            if once:
                raise
            current = supervisor.reason(exc)
        if current != previous:
            print(encode({"at_ms": utc_ms(), "status": current}), flush=True)
            previous = current
        if once:
            return
        time.sleep(delay)


def _accounts(info: Info, m: auth.Mandate, stack: ExitStack) -> AccountStream | None:
    if info.target.account_mode == "standard" and len(m.routes) == 1:
        return None
    return stack.enter_context(AccountStream(info, tuple(r.asset for r in m.routes)))


def _inspect(args: argparse.Namespace, trust: auth.Trust) -> None:
    from forven.exchange.pool_live.collect import Collector

    m = relay.document(args.mandate, auth.Mandate)
    m.check(trust, auth.build_id())
    with tls_client() as client, ExitStack() as stack:
        info = Info(trust.target, client, Budget(utc_ms))
        info.roles()
        independent = _accounts(info, m, stack)
        cut = Collector(info, m.routes, m.limits, utc_ms, stream=independent).observe(
            {}, (), utc_ms() - 65000, age=m.max_mark_age_ms
        )
        v = cut.view
        fit = capacity.survey(m, v)
        if args.records:
            custody.directory(args.records)
            with custody.exclusive(args.records):
                if any(args.records.iterdir()):
                    raise Conflict("empty_evidence_directory_required")
                custody.publish(args.records / "account.json", v)
                custody.publish(args.records / "capacity.json", fit)
        print(
            encode(
                {
                    "at_ms": v.at_ms,
                    "account": v.account,
                    "network": trust.target.network,
                    "available": v.collateral.available,
                    "equity": v.collateral.equity,
                    "positions": v.positions,
                    "leverage": v.leverage,
                    "open_orders": len(v.orders) + len(v.working),
                    "activity": len(cut.trades) + len(cut.funding) + len(cut.flows),
                    "capacity": fit,
                    "activation_allowed": False,
                }
            )
        )


def _supervise(
    path: Path,
    anchor: Path,
    trust: auth.Trust,
    a: auth.Approved,
    build: str,
    box: relay.Spool,
) -> None:
    from forven.exchange.pool_live.collect import Collector
    from forven.exchange.pool_live.coordinator import Coordinator
    from forven.exchange.pool_live.gateway import Gateway, wallet
    from forven.exchange.pool_live.session import Session
    from forven.exchange.pool_live.stream import Stream

    with (
        custody.exclusive(anchor),
        closing(custody.database(path / "ledger.sqlite")) as db,
        closing(custody.database(anchor / "fence.sqlite")) as fence,
    ):
        s = Session(
            db,
            fence,
            trust,
            a,
            build,
            lambda: supervisor.witness(box),
            lambda: supervisor.interlock(path),
            lambda: box.read("alert", watchdog.Alert),
            lambda hour: box.read("funding-" + str(hour), settlement.Proof),
        )
        # Validate all static identities before creating a socket.
        key = wallet(path / "agent.key", s)
        budget = Budget.reopen(anchor, utc_ms)
        with (
            tls_client() as client,
            ExitStack() as stack,
            Stream(
                trust.target, tuple(s.p.routes), s.m.max_mark_age_ms, budget=budget
            ) as stream,
        ):
            info = Info(trust.target, client, budget)
            collector = Collector(
                info,
                s.m.routes,
                s.m.limits,
                stream=_accounts(info, s.m, stack),
                boundary=_accounts(info, s.m, stack),
            )
            runner = Coordinator(s, collector, Gateway(s, collector, key))
            pilot = supervisor.Supervisor(runner, box, stream)
            last = None
            while True:
                pilot.tick()
                current = pilot.error or (
                    "supervising" if pilot.opened else "lease_required"
                )
                if current != last:
                    print(encode({"at_ms": utc_ms(), "status": current}), flush=True)
                    last = current
                stream.wake.wait(0.10)
                stream.wake.clear()


def _scan(m: auth.Mandate, box: relay.Spool, once: bool) -> None:
    from forven.scanner import _TIMEFRAME_SECONDS

    next_read = 0
    by_id = {c.tracking.strategy: c for c in m.cohort}

    def evaluate() -> None:
        nonlocal next_read
        now = utc_ms()
        if now < next_read:
            return
        next_read = now + 1500
        item = feed.sample(m, review_all=True)
        box.emit("reading", item)
        # Refresh qualification independently of the bar interval. The observer
        # sends each decision once and can still process an updated paper tape.
        next_read = min(
            item.observed_ms + max(1000, m.max_scan_age_ms // 2),
            min(
                (
                    r.cutoff_ms
                    + _TIMEFRAME_SECONDS[by_id[r.strategy].tracking.timeframe] * 1000
                    for r in item.reports
                ),
                default=now + 1700,
            )
            + 300,
            now + 2000 if item.failed else now + 60000,
        )

    _schedule(evaluate, 0.2, once)


def _study_scanner(d: forward.Design, box: relay.Spool, once: bool) -> None:
    # Each slot has its own write-once filename. A missed cutoff remains
    # missing, even if the scanner restarts later with the same candles.
    scans = d.comparison.expected_scans
    m = d.mandate
    idx = bisect_left(scans, utc_ms())
    while idx < len(scans):
        at = scans[idx]
        prior = scans[idx - 1] if idx else d.comparison.standards.evaluation_ms - 1
        start = max(
            prior + 1,
            at - m.max_scan_age_ms + 1,
            max(forward.cutoff(at, c.tracking.timeframe) for c in m.cohort),
        )
        name = "reading-" + str(at)
        path = box.out / (name + ".json")
        if path.exists():
            item = relay.document(path, feed.Reading)
            forward.check_reading(d, item, at, prior)
        elif utc_ms() > at:
            raise Conflict("missed_scanner_window")
        elif utc_ms() < start:
            if once:
                print(encode({"waiting": start, "scheduled": at}))
                return
            time.sleep(min(1, max(0.01, (start - utc_ms()) / 1000)))
            continue
        else:
            try:
                item = feed.sample(m, review_all=True)
                forward.check_reading(d, item, at, prior)
            except (ValueError, ArithmeticError, OSError, sqlite3.DatabaseError):
                if once or utc_ms() >= at:
                    raise
                time.sleep(0.1)
                continue
            if utc_ms() > at:
                raise Conflict("missed_scanner_window")
            box.emit(name, item)
        print(encode({"reading": at, "observed_ms": item.observed_ms}), flush=True)
        if once:
            return
        idx += 1


def _study(args: argparse.Namespace, box: relay.Spool, trust: auth.Trust) -> int:
    registered = relay.document(args.study, forward.Registered)
    key = relay.private(args.root / "observer.key", trust.observer)
    with (
        custody.exclusive(args.root),
        closing(custody.database(args.root / "campaign.sqlite")) as db,
    ):
        r = forward.Recorder(db, trust, registered, auth.build_id(), key)
        if args.task == "score":
            report = r.finish(utc_ms())
            box.emit("report", report)
            print(
                encode(
                    {**r.status(), "review_required": True, "report": report.study.key}
                )
            )
            return 0
        r.start(utc_ms())
        scans = r.d.comparison.expected_scans
        n = r.status()["observed"]

        def capture() -> bool:
            nonlocal n
            now = utc_ms()
            health = box.read("health", forward.Health)
            if health and now > r.s.evaluation_ms and health.at_ms > r.s.evaluation_ms:
                r.heartbeat(health, now)
            if n < len(scans) and scans[n] <= now:
                at = scans[n]
                if now > at + r.d.sources.capture_lag_ms:
                    raise Conflict("missed_registered_scan")
                measurements = box.read("scan-" + str(at), forward.Measurements)
                if measurements:
                    if measurements.snapshot.as_of_ms != at:
                        raise Conflict("scan_time_mismatch")
                    kernel = box.read("reading-" + str(at), feed.Reading)
                    # The sensor cannot supply its own signal, sizing or policy.
                    # Independent channels may arrive in either order.
                    if kernel is not None:
                        observation = forward.assemble(r.d, kernel, measurements)
                        if r.capture(observation, utc_ms()):
                            n += 1
            status = r.status()
            if now > r.s.evaluation_ms + 60000 and (
                status["last_monitor_ms"] or 0
            ) < min(r.s.end_ms, now - 60000):
                raise Conflict("monitoring_gap")
            done = bool(
                now >= r.s.end_ms
                and (status["last_monitor_ms"] or 0) >= r.s.end_ms
                and n == len(scans)
            )
            if args.once or done:
                print(encode({**status, "complete": done}), flush=True)
            return done

        while True:
            # Never silently log a coverage gap and continue scoring.
            if capture() or args.once:
                break
            time.sleep(0.25)
    return 0


def _run(args: argparse.Namespace) -> int:
    task = args.task
    if task in (None, "check"):
        report = readiness.preflight(
            getattr(args, "trust", None),
            getattr(args, "approval", None),
            getattr(args, "public", None),
            getattr(args, "alert", None),
        )
        print(encode(report))
        return 0 if report["status"] == "monitored" else 2
    if task == "build-id":
        print(auth.build_id())
        return 0
    if task == "schemas":
        models = [
            auth.Trust,
            auth.Mandate,
            auth.Protocol,
            auth.Results,
            auth.Reviewed,
            review.PaperReview,
            review.Handoff,
            artifacts.Dossier,
            facts.AccountView,
            capacity.Survey,
            blueprint.Blueprint,
            forward.Registered,
            forward.Design,
            forward.Measurements,
            forward.Observation,
            forward.Health,
            forward.Report,
            auth.Certification,
            auth.Packet,
            auth.Approved,
            auth.Seal,
            controls.Signed,
            feed.Reading,
            relay.PaperPrefix,
            relay.ContinuingPaper,
            display.Published,
            watchdog.Alert,
            settlement.Point,
            settlement.Proof,
        ]
        print(encode({k.__name__: k.model_json_schema() for k in models}))
        return 0
    trust = relay.document(args.trust, auth.Trust)
    if (
        getattr(args, "account", trust.target.account.key) != trust.target.account.key
        or getattr(args, "network", trust.target.network) != trust.target.network
    ):
        raise Conflict("wrong_target")
    if os.name != "posix" or os.getenv("FORVEN_ENV", "").strip().lower() == "beta":
        raise Conflict("unsupported_service_host")
    if task == "screen":
        from pydantic import TypeAdapter
        from forven.portfolio.models import Key

        chosen = TypeAdapter(tuple[Key, ...]).validate_python(args.strategy)
        if len(chosen) > 500 or len(chosen) != len(set(chosen)):
            raise Conflict("invalid_cohort_selection")
        box = relay.Spool(args.root)
        _role(box, "scanner", trust)
        reviews = {}
        held = {}
        revisions = {}
        with custody.exclusive(args.root):
            feed.paper_profile(args.profile_db)
            for strategy in chosen:
                try:
                    if args.existing:
                        review_row, _, revision = feed.inspect_existing(
                            strategy,
                            trust.target.network,
                            trust.target.account.key,
                            utc_ms,
                        )
                        reviews[strategy] = review_row
                        revisions[strategy] = revision
                    else:
                        reviews[strategy] = feed.inspect_evidence(strategy, utc_ms)[0]
                except Exception as exc:
                    held[strategy] = supervisor.reason(exc)
            box.emit(
                "research",
                {
                    "trust": trust.key,
                    "build": auth.build_id(),
                    "at_ms": utc_ms(),
                    "reviews": reviews,
                    **({"existing_revisions": revisions} if args.existing else {}),
                    "held": held,
                    "activation_allowed": False,
                },
            )
        print(
            encode(
                {"reviewed": sorted(reviews), "held": held, "activation_allowed": False}
            )
        )
        return 2 if held else 0
    if task == "scope":
        if bool(args.metadata) != bool(args.coin):
            raise Conflict("instrument_metadata_required")
        report = {
            "account": trust.target.account.key,
            "network": trust.target.network,
            "scope": trust.target.scope,
            "agent": trust.target.signer,
            "trust": trust.key,
            "deployment": trust.deployment,
            "build": auth.build_id(),
            "activation_allowed": False,
        }
        if args.metadata:
            report["instrument"] = facts.instrument(
                custody.load_json(args.metadata), args.coin
            )
        print(encode(report))
        return 0
    if task == "draft":
        box = relay.Spool(args.root)
        _role(box, "reviewer", trust)
        with custody.exclusive(args.root):
            spec = relay.document(args.blueprint, blueprint.Blueprint)
            design = blueprint.compile_design(spec, trust, auth.build_id(), utc_ms())
            if len(encode(design).encode()) > 4_194_304:
                raise Conflict("study_input_too_large")
            box.emit("design", design)
            box.emit("mandate", design.mandate)
            print(
                encode(
                    {
                        "release": design.mandate.proposal.key,
                        "design": design.mandate.design,
                        "comparison": design.protocol().key,
                        "days": len(design.protocol().expected_by_day),
                        "expected_scans": len(design.comparison.expected_scans),
                        "activation_allowed": False,
                    }
                )
            )
        return 0
    if task == "capacity":
        m = relay.document(args.mandate, auth.Mandate)
        m.check(trust, auth.build_id())
        custody.directory(args.records)
        v = facts.AccountView.model_validate(
            custody.decode(
                custody.read_file(args.records / "account.json", secret=True)
            )
        )
        table = capacity.survey(m, v)
        print(encode(table))
        return 2 if table.holds or any(d.holds for d in table.directions) else 0
    if task == "prepare":
        box = relay.Spool(args.root)
        _role(box, "reviewer", trust)
        with custody.exclusive(args.root):
            m = relay.document(args.mandate, auth.Mandate)
            report = relay.document(args.report, forward.Report)
            packet = artifacts.assemble(
                args.records, trust, m, report, auth.build_id(), utc_ms()
            )
            doc = review.Handoff(
                mandate=m,
                report=report,
                evidence=packet.evidence,
                certification=packet.certification,
            )
            box.emit("handoff", doc)
            print(
                encode(
                    {
                        "document": identity(doc),
                        "packet": packet.key,
                        "activation_allowed": False,
                    }
                )
            )
        return 0
    if task in ("sign", "examine"):
        doc = review.load(args.purpose, args.document)
        build = auth.build_id()
        if task == "examine":
            print(
                encode(
                    review.inspect(
                        args.purpose, doc, trust, build, utc_ms(), records=args.records
                    )
                )
            )
        else:
            box = relay.Spool(args.root)
            _role(box, auth.ROLE[args.purpose], trust)
            with custody.exclusive(args.root):
                signed = review.sign(
                    box,
                    trust,
                    build,
                    args.purpose,
                    doc,
                    utc_ms(),
                    confirm=args.confirm_document,
                    records=args.records,
                    account=args.account,
                )
                name = {
                    "register": "study",
                    "paper": "paper-" + signed.prefix.binding
                    if args.purpose == "paper"
                    else "paper",
                    "review": "reviewed",
                    "mandate": "approval",
                }[args.purpose]
                box.emit(name, signed)
                print(
                    encode(
                        {
                            "signed": name,
                            "activation_allowed": False,
                            "delivered": False,
                        }
                    )
                )
        return 0
    if task == "inspect":
        _inspect(args, trust)
        return 0
    if task == "init":
        initialize(args.root, trust, args.role, args.anchor)
        print(
            encode(
                {
                    "initialized": args.role,
                    "account": trust.target.account.key,
                    "activation_allowed": False,
                }
            )
        )
        return 0
    box = relay.Spool(args.root)
    role = {"supervise": "signer", "revoke": "guardian", "command": "operator"}.get(
        task, task
    )
    _role(box, "recorder" if task in ("record", "score") else role, trust)
    if task in ("record", "score"):
        return _study(args, box, trust)
    if task == "scanner":
        feed.paper_profile(args.profile_db)
        if args.study:
            registered = relay.document(args.study, forward.Registered)
            registered.verify(trust, auth.build_id())
            with custody.exclusive(args.root):
                _study_scanner(registered.design, box, args.once)
            return 0
        a, _ = _load(args, trust)
        m = a.packet.mandate
        with custody.exclusive(args.root):
            _scan(m, box, args.once)
        return 0
    if task == "revoke":
        with closing(custody.database(args.root / "guardian.sqlite")) as c:
            with custody.write(c):
                if not c.execute(
                    "UPDATE guard SET revoked=1 WHERE account=? AND epoch=?",
                    (args.account, args.epoch),
                ).rowcount:
                    raise Conflict("unexpected_epoch")
            print(
                encode(
                    {
                        "revoked": args.epoch,
                        "last_lease_expiry_ms": c.execute(
                            "SELECT through_ms FROM guard WHERE account=?",
                            (args.account,),
                        ).fetchone()[0],
                    }
                )
            )
        return 0
    a, build = _load(args, trust)
    with custody.exclusive(args.root):
        if task == "supervise":
            if args.accept_packet != a.packet.key:
                raise Conflict("packet_acceptance_required")
            _supervise(args.root, args.anchor, trust, a, build, box)
        elif task == "guardian":
            key = relay.private(args.root / "guardian.key", trust.guardian)
            with closing(custody.database(args.root / "guardian.sqlite")) as c:
                gate = relay.Guardian(box, c, trust, a, key)
                _schedule(gate.step, 0.15, args.once)
        elif task == "watchdog":
            key = relay.private(args.root / "watchdog.key", trust.watchdog)
            monitor = watchdog.Watchdog(box, trust, a, key, utc_ms)
            previous = None
            while True:
                result = monitor.step()
                h = result.health
                status = (h.alarms, h.attention)
                if status != previous:
                    print(
                        encode(
                            {
                                "at_ms": h.at_ms,
                                "status": "alarm" if h.alarms else "monitoring",
                                "alarms": h.alarms,
                                "attention": h.attention,
                            }
                        ),
                        flush=True,
                    )
                    previous = status
                if args.once:
                    return 2 if h.alarms else 0
                time.sleep(0.5)
        elif task == "observer":
            key = relay.private(args.root / "observer.key", trust.observer)
            watcher = relay.Observer(box, trust, a, key, args.profile_db)

            def observe() -> None:
                w = watcher.witness()
                try:
                    watcher.reports(w)
                    watcher.funding()
                finally:
                    watcher.publish_status(w)

            _schedule(observe, 0.5, args.once)
        elif task == "command":
            view = box.read("public", display.Published)
            if not view:
                raise Conflict("verified_operator_view_required")
            key = relay.private(args.root / "operator.key", trust.operator)
            cmd = operator.issue(
                trust,
                a,
                view,
                args.action,
                key,
                utc_ms(),
                reason=args.reason,
                confirm=args.confirm,
                subject=args.subject,
                resolution=args.resolution,
                exception_ms=args.exception_ms,
                review=args.review,
            )
            box.emit("command", cmd)
            print(
                encode(
                    {
                        "command": cmd.instruction.action,
                        "request": cmd.instruction.request,
                        "expires_ms": cmd.seal.expires_ms,
                        "delivered": False,
                    }
                )
            )
        else:
            raise Conflict("unsupported_role")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return _run(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        # Never stringify a raw response, validation error, secret, path or credential.
        print(
            encode(
                {
                    "status": "blocked",
                    "reason": supervisor.reason(exc),
                    "activation_allowed": False,
                }
            ),
            file=sys.stderr,
        )
        return 2
