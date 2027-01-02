"""No real credentials, network requests, notifications or live processes."""

from __future__ import annotations
from pathlib import Path
from unittest.mock import Mock

import pytest
from forven.exchange.pool_live import (
    authority as auth,
    cli,
    controls,
    custody,
    display,
    relay,
    stream,
    watchdog,
)
from forven.portfolio.ledger import Conflict
from tests.pool_pilot import Pilot
from tests.pool_private import BUILD
from tests.pool_service import Service, copy
from tests.test_pool_live_stream import hello


@pytest.fixture
def pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Service, watchdog.Watchdog]:
    l = Service(tmp_path, monkeypatch)
    root = tmp_path / "watch"
    cli.initialize(root, l.trust, "watchdog")
    box = relay.Spool(root)
    d = watchdog.Watchdog(box, l.trust, l.approved, l.principals["watchdog"], l.v.clock)
    return l, d


def observe(l: Service, d: watchdog.Watchdog) -> watchdog.Alert:
    l.projection()
    copy(l.broker, "public", d.box)
    report = d.step()
    copy(d.box, "alert", l.vault)
    return report


def test_fresh_watchdog_needed_for_growth_only(
    pair: tuple[Service, watchdog.Watchdog],
) -> None:
    l, d = pair
    l.ready()
    s = l.session
    s.read_watch = lambda: l.vault.read("alert", watchdog.Alert)
    with pytest.raises(Conflict, match="watchdog_required"):
        s.authority(l.now, growth=True)
    assert s.authority(l.now, growth=False) > l.now
    assert d.step().health.alarms == ("status_unverified",)
    l.v.now += 1
    receipt = observe(l, d)
    assert not receipt.health.alarms
    assert s.authority(l.now, growth=True) <= receipt.seal.expires_ms
    corrupt = receipt.model_copy(
        update={"health": receipt.health.model_copy(update={"source_ms": 1})}
    )
    custody.publish(l.vault.inbox / "alert.json", corrupt)
    with pytest.raises(Conflict, match="watchdog_required"):
        s.authority(l.now, growth=True)
    l.v.now += 5000
    assert d.step().health.alarms == ("status_unverified",)
    l.run(exit=True)
    l.run()
    assert not l.v.net


def test_heartbeat_can_be_established_before_arming(
    pair: tuple[Service, watchdog.Watchdog],
) -> None:
    l, d = pair
    l.session.read_watch = lambda: l.vault.read("alert", watchdog.Alert)
    l.connect()
    l.run(61000)
    first = observe(l, d)
    assert not first.health.alarms
    l.run(cmd="arm")
    assert l.driver.result == "arm"
    assert not observe(l, d).health.alarms
    l.run(cmd="resume")
    assert l.driver.result == "resume"
    assert not observe(l, d).health.alarms
    l.run(scan=True)
    assert not l.v.net and l.driver.notice == "protection_request_reserve"
    # Let setup reads expire. A routine idle reconciliation immediately
    # before the next signal must not starve its entry or its full close.
    for _ in range(61):
        l.run(1000)
        assert not observe(l, d).health.alarms
    l.run(scan=True)
    assert l.v.net > 0
    for _ in range(2):
        notice = observe(l, d).health
        assert not notice.alarms and "protection_readback_pending" in notice.attention
        l.run()
    assert not observe(l, d).health.alarms
    l.run(exit=True)
    for _ in range(2):
        assert not observe(l, d).health.alarms
        l.run()
    assert not observe(l, d).health.alarms
    assert not l.v.net and not l.projection().view.legs and l.v.budget.room() > 90


def test_stop_silence_net_zero_and_gaps_alert_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pilot()
    l.resume()
    l.runner.once(l.scan())
    l.tick()
    l.runner.once(urgent=True)
    l.tick()
    wire = stream.Stream(l.target, ("BTC",), 1000, l.v.clock)
    hello(l, wire)
    latest = l.runner.once(urgent=True)
    assert wire.reconciled(wire.status(l.now)["revision"], l.now)
    s = l.session
    card = display.Card(
        **controls.state(l.c, s.p.account),
        packet=s.key,
        release=s.release,
        session=s.id,
        at_ms=l.now,
        first_observation_ms=None,
        previous_request=None,
        previous_result=None,
        exceptional_risk={},
    )
    orig = display.snapshot(
        s,
        wire,
        latest,
        card=card,
        blockers=(),
        choices=(),
        result=None,
        room=l.v.budget.room(),
    )
    d = watchdog.Watchdog(
        Mock(spec=relay.Spool), l.trust, l.approved, l.principals["watchdog"], l.v.clock
    )
    v = orig.model_copy(
        update={
            "connected": False,
            "gaps": orig.gaps + 1,
            "markets": (
                orig.markets[0].model_copy(
                    update={"covered": False, "deadline_ms": l.now - 1, "venue": 0}
                ),
            ),
        }
    )
    assert d.assess(orig, l.now) == ((), ())
    bad, _ = d.assess(v, l.now)
    assert {
        "market_stream_gap",
        "protection_overdue",
        "position_mismatch",
        "virtual_monitor_unavailable",
    } <= set(bad)
    both = orig.model_copy(
        update={
            "connected": False,
            "legs": (orig.legs[0], orig.legs[0].model_copy(update={"side": "short"})),
            "markets": (
                orig.markets[0].model_copy(
                    update={"venue": 0, "short": orig.markets[0].long, "stop": None}
                ),
            ),
        }
    )
    errors, _ = d.assess(both, l.now)
    assert errors == ("virtual_monitor_unavailable",)
    pending = orig.model_copy(update={"pending": True})
    assert d.assess(pending, l.now)[1] == ("awaiting_order_proof",)
    assert "awaiting_order_proof" in d.assess(pending, l.now + 10000)[0]
    assert "account_observation_stale" in d.assess(orig, l.now + 60000)[0]


def test_isolated_cli(
    pair: tuple[Service, watchdog.Watchdog],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    l, d = pair
    l.ready()
    custody.publish(tmp_path / "trust", l.trust)
    custody.publish(tmp_path / "approval", l.approved)
    monkeypatch.setattr(auth, "build_id", lambda: BUILD)
    monkeypatch.setattr(cli, "utc_ms", l.v.clock)
    f = d.box.root / "watchdog.key"
    f.write_text(l.principals["watchdog"].private_bytes_raw().hex())
    f.chmod(0o400)
    args = [
        "watchdog",
        "--root",
        str(d.box.root),
        "--trust",
        str(tmp_path / "trust"),
        "--approval",
        str(tmp_path / "approval"),
        "--once",
    ]
    assert cli.main(args) == 2
    l.projection()
    copy(l.broker, "public", d.box)
    assert cli.main(args) == 0
    fresh = relay.document(d.box.out / "alert.json", watchdog.Alert)
    assert fresh.validate_for(l.trust, l.session.key, l.session.id, l.now) > l.now
    with pytest.raises(Conflict):
        fresh.validate_for(l.trust, l.session.key, "wrong", l.now)
    bad = relay.document(d.box.inbox / "public.json", display.Published)
    custody.publish(
        d.box.inbox / "public.json",
        bad.model_copy(update={"view": bad.view.model_copy(update={"active": False})}),
    )
    assert cli.main(args) == 2


def test_watchdog_cannot_extend_a_stale_heartbeat_or_stop_readback(
    pair: tuple[Service, watchdog.Watchdog],
) -> None:
    l, d = pair
    l.ready()
    l.projection()
    copy(l.broker, "public", d.box)
    l.v.now += 2600
    a = d.step()
    assert not a.health.alarms
    assert a.seal.expires_ms == l.now + 400
    l.v.now += 400
    assert "controls_stale" in d.step().health.alarms
    with pytest.raises(Conflict):
        a.validate_for(l.trust, l.session.key, l.session.id, l.now)
