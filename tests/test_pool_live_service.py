from __future__ import annotations
from pathlib import Path
import pytest
from tests.pool_service import Service
from forven.exchange.pool_live import controls
from forven.portfolio import pool_lifecycle as life, pool_protection as stops


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Service:
    return Service(tmp_path, monkeypatch)


def test_full_pilot_offline(service: Service) -> None:
    l = service
    l.ready()
    assert stops.verified(l.c, l.session.p.account, "BTC")
    sig = l.projection()
    sig.seal.check(l.trust, "display", sig.view.key, l.now)
    assert (
        sig.view.connected and sig.view.state == "running" and len(sig.view.legs) == 1
    )
    assert (
        l.target.owner not in sig.model_dump_json()
        and l.target.agent not in sig.model_dump_json()
    )
    l.run(exit=True)
    assert not l.v.net
    l.run()
    l.run()
    p = l.projection().view
    assert not p.pending and not p.legs
    assert life.get(l.c, p.account, "example").stage == "verified"
    assert len(l.v.posts) == 4


def test_halt_does_not_depend_on_venue(service: Service) -> None:
    l = service
    l.connect()
    l.stream.disconnect()
    l.run(cmd="halt")
    assert controls.state(l.c, l.session.p.account)["prior_state"] == "halted"
    assert not l.v.posts


def test_flatten_ignores_poll_interval_and_uses_reduction(service: Service) -> None:
    l = service
    l.ready()
    n = len(l.v.posts)
    l.run(cmd="flatten")
    assert l.driver.result == "flatten"
    assert len(l.v.posts) == n and l.v.net > 0
    l.run()
    assert l.v.net == 0 and l.v.posts[-1]["action"]["orders"][0]["r"]
    l.run()
    l.run()
    assert l.projection().view.state == "flatten" and not l.projection().view.legs
    assert life.get(l.c, l.session.p.account, "example").credited == 0


def test_projection_is_public_only_authenticated_scope_and_fresh(
    service: Service, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from forven.portfolio import pool_status
    from forven.exchange.pool_live import custody
    from tests.pool_private import BUILD

    l = service
    l.ready()
    view = l.projection()
    mirror = tmp_path / "mirror"
    mirror.mkdir(mode=0o700)
    monkeypatch.setattr(pool_status, "time_ns", lambda: l.now * 1000000)
    monkeypatch.setattr(pool_status, "_installed", lambda: BUILD)
    assert pool_status.snapshot()["reason"] == "signed_status_required"
    monkeypatch.setenv("FORVEN_POOL_STATUS_DIR", str(mirror))
    monkeypatch.setenv("FORVEN_POOL_TRUST_ID", l.trust.key)
    monkeypatch.setenv("FORVEN_POOL_PACKET_ID", l.session.key)
    assert pool_status.snapshot()["reason"] == "status_not_received"
    custody.publish(mirror / "trust.json", l.trust)
    custody.publish(mirror / "public.json", view)
    for api, operator in [("", ""), ("one", ""), ("", "two"), ("one", " one ")]:
        with monkeypatch.context() as restricted:
            restricted.setenv("FORVEN_API_KEY", api)
            restricted.setenv("FORVEN_OPERATOR_KEY", operator)
            empty = pool_status.snapshot()
            assert (
                empty["current"] is None
                and empty["reason"] == "access_controls_missing"
            )
    result = pool_status.snapshot()
    assert (
        result["verified"]
        and not result["activation_allowed"]
        and 0 < result["valid_ms"] <= 3000
    )
    public = result["current"]
    assert public["watch_ms"] <= result["as_of_ms"] < public["watch_until_ms"]
    assert public["outstanding_funding"] == 0
    assert public["days"] == 10 and public["eligible_signals"] == 25
    assert public["markets"][0]["covered"] and public["markets"][0]["stop"]
    assert public["markets"][0]["after_long_exit"] in ("0", "-0")
    assert not set(public) & {"card", "account", "session", "packet", "build", "seal"}
    for private in (
        l.target.owner,
        l.target.agent,
        l.session.key,
        l.session.p.account,
        l.session.id,
        view.seal.signature,
    ):
        assert private not in str(result)
    custody.publish(
        mirror / "public.json",
        view.model_copy(
            update={"view": view.view.model_copy(update={"equity": l.v.equity + 1})}
        ),
    )
    assert pool_status.snapshot()["current"] is None
    custody.publish(mirror / "public.json", view)
    monkeypatch.setenv("FORVEN_POOL_NETWORK", "mainnet")
    assert pool_status.snapshot()["reason"] == "display_scope_mismatch"
    monkeypatch.setenv("FORVEN_POOL_NETWORK", "testnet")
    l.v.now += 5000
    assert pool_status.snapshot()["reason"] == "display_expired"


def test_bad_paper_tail_cannot_prevent_a_protective_exit(service: Service) -> None:
    l = service
    l.ready()
    binding = l.m.cohort[0].tracking.key
    (l.broker.inbox / ("paper-" + binding + ".json")).write_text("broken")
    l.run(exit=True)
    assert l.observer.paper_issues[binding] == "unverified_paper_history"
    assert not l.v.net and l.v.posts[-1]["action"]["orders"][0]["r"]


def test_stale_scanner_fails_closed_and_does_not_silence_observer(
    service: Service,
) -> None:
    l = service
    l.ready()
    (l.broker.inbox / "reading.json").write_text("{}")
    l.v.now += 1
    w = l.observer.witness()
    assert "scanner_incomplete" in w.pulse.blockers
    assert not w.pulse.confirmed and w.pulse.action == "reduce_only"


def test_clock_advances_between_signer_checks(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No frozen time while the lease, writer, response and checks are being processed."""
    l = service
    s = l.session

    def tick() -> int:
        l.v.now += 1
        return l.now

    publish = l.publish

    def sample(**flags: bool) -> None:
        publish(**flags)
        last = l.health()
        s.read_watch = lambda: last

    monkeypatch.setattr(s, "clock", tick)
    monkeypatch.setattr(l, "publish", sample)
    l.ready()
    assert l.v.net and stops.verified(l.c, s.p.account, "BTC")
    l.run(exit=True)
    l.run()
    l.run()
    assert not l.v.net and not l.projection().view.legs
    assert not controls.state(l.c, s.p.account)["incident"]


@pytest.mark.parametrize("veto", ["pause", "halt", "invalid"])
def test_order_cannot_overtake_a_late_operator_veto(
    service: Service, monkeypatch: pytest.MonkeyPatch, veto: str
) -> None:
    from forven.exchange.pool_live import custody, gateway, journal

    l = service
    l.connect()
    l.run(61000, cmd="arm")
    armed = l.projection().view
    assert armed.state == "paused" and "release_missing" not in armed.blockers
    l.run(cmd="resume")
    active = l.projection().view
    assert active.state == "running" and "entries_paused" not in active.blockers
    original = gateway.sign_l1_action

    def deliver(*args: object) -> dict:
        signature = original(*args)
        veto_message = {"unrecognized": True} if veto == "invalid" else l.command(veto)
        custody.publish(l.vault.inbox / "command.json", veto_message)
        return signature

    monkeypatch.setattr(gateway, "sign_l1_action", deliver)
    l.run(61000, scan=True)
    assert not l.v.posts and not l.v.net
    assert journal.head(l.anchor).sequence == 1
    assert l.c.execute("SELECT state FROM pool_orders").fetchall() == [("withheld",)]
    l.run()
    view = l.projection().view
    if veto == "invalid":
        assert view.blockers and not l.v.posts
    else:
        # A withheld signature is still an incident. A pause takes effect
        # first and the incident then requires an explicit recovery review.
        assert view.last_result == veto
        assert view.incident == "signature_withheld"
        assert view.state == {"pause": "reduce_only", "halt": "halted"}[veto]


def test_unreadable_command_never_prevents_protection(service: Service) -> None:
    from forven.exchange.pool_live import custody

    l = service
    l.connect()
    l.run(61000, cmd="arm")
    l.run(cmd="resume")
    l.run(61000, scan=True)
    assert len(l.v.posts) == 1 and l.v.net > 0
    custody.publish(l.vault.inbox / "command.json", {"truncated": True})
    l.run()
    assert l.v.posts[-1]["action"]["orders"][0]["t"]["trigger"]["tpsl"] == "sl"
    l.run()
    assert stops.verified(l.c, l.session.p.account, "BTC")
    assert l.projection().view.state == "reduce_only"


def test_crossing_vetoes_an_entry_during_signing(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.exchange.pool_live import gateway, journal
    from tests.test_pool_live_stream import price

    l = service
    l.connect()
    l.run(61000, cmd="arm")
    l.run(cmd="resume")
    original = gateway.sign_l1_action

    def move(*args: object) -> dict:
        signed = original(*args)
        price(l.stream, "94999")
        price(l.stream)
        return signed

    monkeypatch.setattr(gateway, "sign_l1_action", move)
    l.run(61000, scan=True)
    assert not l.v.posts and not l.v.net
    assert journal.head(l.anchor).sequence == 1
    assert l.c.execute("SELECT state FROM pool_orders").fetchall() == [("withheld",)]
