"""Offline independent signer, watcher and guardian connected by serialized files."""

from __future__ import annotations
from pathlib import Path
import os
import sqlite3
import shutil
import json

import pytest
from forven.exchange.pool_live import (
    custody,
    controls,
    display,
    relay,
    stream,
    supervisor,
    feed,
)
from tests.pool_pilot import Pilot
from tests.test_pool_live_stream import hello, send, price

_CUSTODY_REASON = "isolated pool services require POSIX file custody"
posix_custody = pytest.mark.skipif(os.name != "posix", reason=_CUSTODY_REASON)


def create_box(root: Path) -> relay.Spool:
    root.mkdir(mode=0o700)
    for name in ("in", "out"):
        (root / name).mkdir(mode=0o700)
    return relay.Spool(root)


def copy(source: relay.Spool, name: str, target: relay.Spool) -> None:
    shutil.copyfile(source.out / (name + ".json"), target.inbox / (name + ".json"))


class Service(Pilot):
    def start(self) -> None:
        pass

    def __init__(self, root: Path, mp: pytest.MonkeyPatch) -> None:
        if os.name != "posix":
            pytest.skip(_CUSTODY_REASON)
        for k, v in {
            "FORVEN_EXECUTION_MODE": "live",
            "FORVEN_POOL_NETWORK": "testnet",
            "FORVEN_API_KEY": "isolated",
            "FORVEN_OPERATOR_KEY": "operator",
            "FORVEN_ALLOCATION_MODE": "pool",
        }.items():
            mp.setenv(k, v)
        super().__init__()
        self.broker = create_box(root / "observer")
        self.fence = create_box(root / "guardian")
        self.vault = create_box(root / "signer")
        self.db = root / "app.sqlite"
        with sqlite3.connect(self.db) as c:
            c.executescript(
                "CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT);CREATE TABLE trades(status TEXT,execution_type TEXT);"
            )
            c.executemany(
                "INSERT INTO kv VALUES(?,?)",
                [
                    (k, json.dumps(v))
                    for k, v in {
                        "system_state": {"paused": False},
                        "forven:settings": {},
                        "daemon_state": {"recovery_active": False},
                        "risk_state": {"kill_switch_active": False},
                    }.items()
                ],
            )
        self.signer_session = self.session
        self.session.read_controls = lambda: supervisor.witness(self.vault)
        self.session.emergency = lambda: supervisor.interlock(self.vault.root)
        self.guardian = relay.Guardian(
            self.fence,
            self.guard,
            self.trust,
            self.approved,
            self.principals["guardian"],
            self.v.clock,
        )
        self.observer = relay.Observer(
            self.broker,
            self.trust,
            self.approved,
            self.principals["observer"],
            self.db,
            self.v.clock,
        )
        self.stream = stream.Stream(self.target, ("BTC",), 1000, self.v.clock)
        self.driver = supervisor.Supervisor(self.runner, self.vault, self.stream)

    def lease(self) -> None:
        copy(self.vault, "challenge", self.fence)
        if self.guardian.step():
            copy(self.fence, "lease", self.vault)
            copy(self.fence, "lease", self.broker)

    def publish(
        self, *, scan: bool = False, exit: bool = False, qualify: bool = False
    ) -> None:
        if not (scan or qualify or exit):
            item = self.scan(bar_ms=self.now - 80, entry=None).scan.reports[0]
            y = feed.Reading(
                design=self.m.design, reports=(item,), observed_ms=self.now
            )
            custody.publish(self.broker.inbox / "reading.json", y)
        if scan or qualify or exit:
            spec = self.m.cohort[0].tracking
            r = self.scan(close=exit, bar_ms=self.now - 80).scan.reports[0]
            if qualify:
                r = r.model_copy(update={"entry": None})
            if exit:
                r = r.model_copy(update={"exit": False, "exits": {"long": r.bar_ms}})
            y = feed.Reading(design=self.m.design, reports=(r,), observed_ms=self.now)
            custody.publish(self.broker.inbox / "reading.json", y)
            if qualify:
                p = relay.PaperPrefix(
                    design=self.m.design,
                    binding=spec.key,
                    fit="trial",
                    samples=self.paper().paper.samples,
                    through_ms=self.now,
                )
                a = relay.ContinuingPaper(
                    prefix=p,
                    review=self.seal("paper", p.key),
                    tail=(),
                    through_ms=self.now,
                )
                custody.publish(self.broker.inbox / ("paper-" + spec.key + ".json"), a)
        w = self.observer.witness()
        copy(self.broker, "pulse", self.vault)
        if scan or qualify or exit:
            self.observer.reports(w)
            if qualify:
                copy(self.broker, "enroll-" + spec.key, self.vault)
            copy(self.broker, "signal", self.vault)

    def market(self) -> None:
        price(self.stream, str(self.v.mark))
        send(
            self.stream,
            "l2Book",
            {
                "coin": "BTC",
                "time": self.now,
                "levels": [[{"px": "99999", "sz": "2"}], [{"px": "100001", "sz": "3"}]],
            },
        )

    def run(
        self,
        dt: int = 200,
        *,
        cmd: controls.Control | None = None,
        scan: bool = False,
        exit: bool = False,
    ) -> None:
        self.v.now += dt
        self.market()
        self.driver.renewal.step()
        self.lease()
        self.publish(scan=scan, exit=exit)
        if cmd:
            custody.publish(self.vault.inbox / "command.json", self.command(cmd))
        self.driver.tick()
        assert not self.driver.error, self.driver.error

    def connect(self) -> None:
        self.driver.tick()
        assert not self.driver.opened and not self.v.posts
        self.lease()
        self.publish(qualify=True)
        hello(self, self.stream)
        self.driver.tick()
        assert not self.driver.error, self.driver.error
        assert self.driver.first
        assert self.driver.opened and not self.v.posts

    def ready(self) -> None:
        self.connect()
        self.run(61000, cmd="arm")
        assert self.driver.result == "arm", self.driver.result
        self.run(cmd="resume")
        assert self.driver.result == "resume", self.driver.result
        self.run(61000, scan=True)
        assert self.v.net > 0, (
            self.driver.result,
            self.driver.notice,
            self.driver.choices,
            self.driver.latest.frame.holds,
        )
        self.run()
        self.run()

    def projection(self) -> display.Published:
        self.driver._status(force=True)
        copy(self.vault, "status", self.broker)
        self.observer.publish_status(self.observer.last_pulse)
        return relay.document(self.broker.out / "public.json", display.Published)
