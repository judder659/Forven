"""Private test transport. No account credentials or outbound connections."""

from __future__ import annotations

import json
from collections import deque
from decimal import Decimal as D
from typing import Any

import pytest

from forven.exchange.pool_live import account_stream, stream, unified
from forven.exchange.pool_live.collect import Collector
from forven.exchange.pool_live.transport import Budget, Json, Target, Window
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode, identity
from forven.portfolio.sizing import fmt
from tests.pool_venue import TARGET, Venue


class Wallet(Venue):
    mode = "unifiedAccount"
    delta = D(0)
    shock = ""
    reads = 0
    hold = D(0)
    after = D(0)

    def __init__(self, target: Target | None = None) -> None:
        super().__init__(
            target
            or TARGET.model_copy(
                update={"account_mode": "unified", "other_dexes": ("other",)}
            )
        )
        self.route = self.route.model_copy(
            update={
                "cross": False,
                "isolated_proof": identity("isolation-drill"),
                "max_leverage": D(1),
            }
        )
        self.feed = account_stream.AccountStream(self.info, ("BTC",))
        self.collector = Collector(
            self.info,
            (self.route,),
            self.collector.limits,
            self.clock,
            stream=self.feed,
            boundary=account_stream.AccountStream(self.info, ("BTC",)),
        )

    @property
    def locked(self) -> D:
        return abs(self.net) * self.mark + self.delta

    def leverage(self) -> Json:
        return {
            "type": "isolated",
            "value": self.level,
            "rawUsd": fmt(self.locked - self.net * self.mark),
        }

    def account(self) -> Json:
        data = super().account()
        data["crossMarginSummary"] = {k: "0" for k in data["crossMarginSummary"]}
        data.update(withdrawable="0", crossMaintenanceMarginUsed="0")
        data["marginSummary"].update(
            accountValue=fmt(self.locked),
            totalRawUsd=self.leverage()["rawUsd"],
            totalMarginUsed=fmt(self.locked),
        )
        if self.net:
            data["assetPositions"][0]["position"].update(
                leverage=self.leverage(), marginUsed=fmt(self.locked)
            )
        return data

    def raw(self, body: Json) -> Any:
        k = body["type"]
        if k == "perpDexs":
            return [None, {"name": "new" if self.shock == "roster" else "other"}]
        if k == "spotClearinghouseState":
            self.reads += 1
            total = self.equity + int(self.shock == "transfer" and self.reads > 1)
            return {
                "balances": [
                    {
                        "coin": "USDC",
                        "token": 0,
                        "hold": fmt(self.hold),
                        "total": fmt(total),
                    }
                ],
                "tokenToAvailableAfterMaintenance": [[0, fmt(total - self.after)]],
            }
        if k == "userAbstraction":
            return self.mode
        data = super().raw(body)
        if k == "activeAssetData":
            data["leverage"] = self.leverage()
            if self.shock == "cash":
                data["leverage"]["rawUsd"] = "90"
            if self.shock == "cross":
                data["leverage"] = {"type": "cross", "value": 1}
        return data

    def cut(self) -> Any:
        return self.collector.observe({}, (), self.now - 65000)


class Socket:
    def __init__(self, v: Wallet) -> None:
        self.v = v
        self.queue: deque[str] = deque()

    def send(self, packet: str) -> None:
        msg = json.loads(packet)
        sub = msg["subscription"]
        kind = sub["type"]
        v = self.v
        ack = msg if v.shock != "ack" else {**msg, "method": "other"}
        self.queue.append(encode({"channel": "subscriptionResponse", "data": ack}))
        if msg["method"] == "unsubscribe":
            return
        assert msg["method"] == "subscribe"
        value: Json = {"user": v.target.owner}
        if kind == "activeAssetData":
            value = v.raw(sub)
        elif kind == "spotState":
            value.update(spotState=v.raw({"type": "spotClearinghouseState"}))
            if v.shock == "spot":
                value["spotState"]["balances"][0]["hold"] = "1.0"
        elif kind == "openOrders":
            value.update(orders=[{}] if v.shock == "order" else [], dex=sub["dex"])
        elif kind == "allDexsClearinghouseState":
            base = v.account()
            foreign = Venue().account()
            foreign["time"] = v.now - 5
            places = [["", base], ["other", foreign]]
            if v.shock == "missing":
                places.pop()
            if v.shock == "stale":
                foreign["time"] -= 1500
            if v.shock == "position":
                foreign["assetPositions"] = [{}]
            if v.shock == "torn":
                base["withdrawable"] = "2"
            value["clearinghouseStates"] = places
        else:
            raise AssertionError(kind)
        if v.shock == "owner":
            value["user"] = TARGET.agent
        self.queue.append(encode({"channel": kind, "data": value}))

    def recv(self, timeout: float) -> str:
        return self.queue.popleft()

    def close(self) -> None:
        self.queue.clear()


@pytest.fixture
def wallet(monkeypatch: pytest.MonkeyPatch) -> Wallet:
    v = Wallet()
    monkeypatch.setattr(account_stream, "connect", lambda *a, **kw: Socket(v))
    return v


@pytest.mark.parametrize(
    ("net", "extra", "available"),
    [("0", 0, 2000), (".001", 5, 1895), ("-.001", -15, 1900)],
)
def test_unified_wallet(wallet: Wallet, net: str, extra: int, available: int) -> None:
    v = wallet
    v.net = D(net)
    v.delta = D(extra)
    cut = v.cut()
    assert cut.view.isolated == ("BTC",)
    assert cut.view.account_mode == "unified"
    assert cut.view.collateral.equity == 2000
    assert cut.view.collateral.available == available
    assert cut.view.collateral.charged == abs(v.net) * v.mark
    v.collector.revalidate(cut, {}, growth=True, age=1000)
    assert v.reads == 5
    assert not v.posts
    v.equity += 1
    with pytest.raises(Conflict, match="venue_facts_changed"):
        v.collector.revalidate(cut, {}, growth=True, age=1000)


@pytest.mark.parametrize(
    ("shock", "reason"),
    [
        ("roster", "dex_universe_changed"),
        ("ack", "unexpected_account_subscription"),
        ("missing", "dex_inventory_missing"),
        ("order", "foreign_venue_order"),
        ("position", "foreign_venue_exposure"),
        ("stale", "stale_dex_inventory"),
        ("owner", "stream_owner_changed"),
        ("transfer", "torn_collateral_cut"),
        ("spot", "torn_collateral_cut"),
        ("cash", "isolated_margin_not_reconciled"),
        ("cross", "isolated_1x_required"),
        ("torn", "torn_account_cut"),
    ],
)
def test_incomplete_cuts(wallet: Wallet, shock: str, reason: str) -> None:
    wallet.net = D(".0002")
    wallet.shock = shock
    with pytest.raises(Conflict, match=reason):
        wallet.cut()


def test_modes_and_limits(wallet: Wallet) -> None:
    v = wallet
    cut = v.cut()
    v.mode = "disabled"
    with pytest.raises(Conflict, match="account_mode_changed"):
        v.collector.revalidate(cut, {}, growth=False, age=1000)
    v.mode = "unifiedAccount"
    v.level = 10
    with pytest.raises(Conflict, match="isolated_1x_required"):
        v.cut()
    v.level = 1
    v.hold = D("1")
    with pytest.raises(Conflict, match="unified_margin_not_reconciled"):
        v.cut()
    v.hold = D(0)
    v.net = D("-.001")
    v.delta = D("-99")
    with pytest.raises(Conflict, match="isolated_margin_not_reconciled"):
        v.cut()
    v.collector.stream = None
    with pytest.raises(Conflict, match="independent_account_stream_required"):
        v.cut()


@pytest.mark.parametrize("event", ["extra", "borrow", "amount", "token"])
def test_unsupported_collateral(wallet: Wallet, event: str) -> None:
    raw = wallet.raw({"type": "spotClearinghouseState"})
    if event == "extra":
        raw["balances"].append({})
    if event == "borrow":
        raw["balances"][0]["borrow"] = "1.0"
    if event == "amount":
        raw["tokenToAvailableAfterMaintenance"] = [[0, "2500"]]
    if event == "token":
        raw["tokenToAvailableAfterMaintenance"] = [[2, "2000"]]
    with pytest.raises(Conflict):
        unified.balance(raw)


def test_ws_budget_restart(wallet: Wallet) -> None:
    history: list[Window] = []
    budget = Budget(wallet.clock, persist=history.append)
    budget.reserve_stream(1, 1100, False)
    other = Budget(
        wallet.clock, history=Window.model_validate_json(encode(history[-1]))
    )
    with pytest.raises(Conflict, match="stream_budget_exhausted"):
        other.reserve_stream(0, 1, False)
    other.reserve_stream(0, 700, True)
    with pytest.raises(Conflict, match="stream_budget_exhausted"):
        other.reserve_stream(0, 1, True)
    wallet.now += 60000
    other.reserve_stream(1, 1, False)


@pytest.mark.parametrize(
    ("kind", "defaults", "invalid"),
    [
        ("userFills", {"aggregateByTime": False}, {"aggregateByTime": True}),
        (
            "l2Book",
            {"nSigFigs": None, "mantissa": None, "fast": False},
            {"nSigFigs": 2},
        ),
    ],
)
def test_exact_defaults(kind: str, defaults: Json, invalid: Json) -> None:
    key = {"type": kind}
    plain = {"method": "subscribe", "subscription": key}
    assert stream._acknowledged(
        {**plain, "subscription": {**key, **defaults}}
    ) == encode(plain)
    assert stream._acknowledged(
        {**plain, "subscription": {**key, **invalid}}
    ) != encode(plain)


def test_unified_pilot_to_reconciled_close(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.exchange.pool_live.gateway import Gateway
    from forven.exchange.pool_live.coordinator import Coordinator
    from forven.portfolio import ownership
    from tests.pool_pilot import Pilot, MockExchange
    from tests.pool_private import Lab

    class MockWallet(Wallet, MockExchange):
        pass

    class UnifiedPilot(Pilot):
        def __init__(self) -> None:
            Lab.__init__(self, venue=MockWallet, unified=True)
            self.start()
            self.runner = Coordinator(
                self.session,
                self.v.collector,
                Gateway(self.session, self.v.collector, self.account),
            )

    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    lab = UnifiedPilot()
    v = lab.v
    monkeypatch.setattr(account_stream, "connect", lambda *a, **kw: Socket(v))
    cert = lab.approved.packet.certification
    evidence = lab.approved.packet.evidence
    for field in (
        "isolated_margin",
        "unified_collateral",
        "other_dexes",
        "mode_change",
        "unified_settlement",
        "stop_short",
    ):
        bad = {k: value for k, value in cert.routes["BTC"].items() if k != field}
        with pytest.raises(Conflict, match="venue_certification_missing"):
            cert.model_copy(update={"routes": {"BTC": bad}}).check(
                lab.m, evidence, lab.now
            )
    lab.resume()
    r = lab.runner
    assert r.once(lab.scan()).outcome and v.net
    lab.tick()
    assert r.once(urgent=True).outcome
    assert v.posts[-1]["action"]["orders"][0]["r"] is True
    lab.tick()
    assert not r.once(urgent=True).outcome
    lab.tick()
    assert r.once(lab.scan(close=True), urgent=True).outcome and not v.net
    lab.tick()
    assert r.once(urgent=True).outcome
    lab.tick()
    assert not r.once(urgent=True).outcome and ownership.clean(
        lab.c, lab.session.p.account
    )
    assert lab.c.execute("SELECT count(*) FROM pool_cycles").fetchone() == (1,)
    assert [order["action"]["type"] for order in v.posts] == [
        "order",
        "order",
        "order",
        "cancel",
    ]
