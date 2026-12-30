"""Unconnected venue fixture. Pinned public test addresses, fictional USD and manual time."""

from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from typing import Any

import httpx

from forven.exchange.pool_live import facts
from forven.exchange.pool_live.collect import Collector
from forven.exchange.pool_live.transport import Budget, Info, Json, Target
from forven.portfolio.pool_models import Limits, Route
from forven.portfolio.sizing import ZERO, fmt

D = Decimal
NOW = 1_780_000_000_000
TARGET = Target(network="testnet", owner="0x" + "11" * 20, agent="0x" + "22" * 20)


class Venue:
    residual_lots: tuple[int, ...] = ()

    def __init__(self, target: Target = TARGET) -> None:
        self.target = target
        self.now = NOW
        self.level = 1
        self.mark = D("100000")
        self.net = ZERO
        self.equity = D(2000)
        self.orders: dict[int, Json] = {}
        self.changes: dict[str, Any] = {}
        self.fills: list[Json] = []
        self.funding: list[Json] = []
        self.flows: list[Json] = []
        self.logs: list[Json] = []
        self.posts: list[Json] = []
        self.code = 200
        self.meta = {
            "universe": [
                {"name": "BTC", "szDecimals": 5, "maxLeverage": 40, "marginTableId": 56}
            ],
            "marginTables": [
                [
                    56,
                    {
                        "marginTiers": [
                            {"lowerBound": "0.0", "maxLeverage": 40},
                            {"lowerBound": "150000000", "maxLeverage": 20},
                        ]
                    },
                ]
            ],
            "collateralToken": 0,
        }
        inst = facts.instrument(self.meta, "BTC")
        self.route = Route(
            asset="BTC",
            revision=inst.revision,
            size_decimals=5,
            max_leverage=3,
            max_notional=5000,
            maintenance=".025",
            no_fill_move=".15",
            protection_verified=True,
            recovery_verified=True,
            cross=True,
            can_reopen=True,
            partial_recovery=True,
            residual_lots=self.residual_lots,
        )
        self.client = httpx.Client(transport=httpx.MockTransport(self.reply))
        self.budget = Budget(self.clock)
        self.info = Info(self.target, self.client, self.budget)
        self.collector = Collector(
            self.info, (self.route,), Limits(revision="pilot"), self.clock
        )

    def clock(self) -> int:
        return self.now

    def account(self) -> Json:
        ntl = abs(self.net) * self.mark
        margin = ntl / self.level
        summary = {
            "totalMarginUsed": fmt(margin),
            "accountValue": fmt(self.equity),
            "totalNtlPos": fmt(ntl),
            "totalRawUsd": fmt(self.equity - self.net * self.mark),
        }
        return {
            "time": self.now - 5,
            "crossMarginSummary": summary,
            "marginSummary": summary.copy(),
            "crossMaintenanceMarginUsed": fmt(ntl / D("80")),
            "withdrawable": fmt(self.equity - margin),
            "assetPositions": [
                {
                    "type": "oneWay",
                    "position": {
                        "coin": "BTC",
                        "leverage": {"type": "cross", "value": self.level},
                        "szi": fmt(self.net),
                        "marginUsed": fmt(margin),
                        "positionValue": fmt(ntl),
                        "liquidationPx": "2000000" if self.net < 0 else None,
                    },
                }
            ]
            if self.net
            else [],
        }

    def raw(self, body: Json) -> Any:
        k = body["type"]
        if k == "userRole":
            return (
                {"role": "user"}
                if body["user"] == self.target.owner
                else {"role": "agent", "data": {"user": self.target.owner}}
            )
        if k == "clearinghouseState":
            return self.account()
        if k == "userAbstraction":
            return "disabled"
        if k == "userFees":
            return {"userCrossRate": "0.00045", "userAddRate": "0.00015"}
        if k == "userRateLimit":
            return {"nRequestsCap": 10000, "nRequestsUsed": 100, "nRequestsSurplus": 0}
        if k == "l2Book":
            return {
                "coin": "BTC",
                "time": self.now - 10,
                "levels": [
                    [{"px": fmt(px), "sz": "5", "n": 2}]
                    for px in (self.mark - 1, self.mark + 1)
                ],
            }
        if k == "metaAndAssetCtxs":
            return [self.meta, [{"markPx": fmt(self.mark)}]]
        if k == "activeAssetData":
            return {
                "user": self.target.owner,
                "coin": "BTC",
                "leverage": {"type": "cross", "value": self.level},
                "markPx": fmt(self.mark),
                "maxTradeSzs": ["1", "1"],
                "availableToTrade": ["2000", "2000"],
            }
        if k == "frontendOpenOrders":
            return [v["order"] for v in self.orders.values() if v["status"] == "open"]
        if k == "orderStatus":
            for v in self.orders.values():
                if body["oid"] in (v["order"]["oid"], v["order"]["cloid"]):
                    return {"status": "order", "order": v}
            return {"status": "unknownOid"}
        data = {
            "userFillsByTime": self.fills,
            "userFunding": self.funding,
            "userNonFundingLedgerUpdates": self.flows,
        }[k]
        return [r for r in data if body["startTime"] <= r["time"] <= body["endTime"]]

    def submit(self, body: Json) -> Any:
        raise AssertionError("unexpected exchange action")

    def reply(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        host = (
            "api.hyperliquid-testnet.xyz"
            if self.target.network == "testnet"
            else "api.hyperliquid.xyz"
        )
        assert (
            req.method == "POST" and req.url.host == host and req.url.scheme == "https"
        )
        if req.url.path == "/exchange":
            self.posts.append(body)
            return httpx.Response(self.code, json=self.submit(body))
        assert req.url.path == "/info"
        self.logs.append(body)
        raw = deepcopy(self.raw(body))
        if body["type"] in self.changes:
            mod = self.changes[body["type"]]
            raw = mod(raw) if callable(mod) else mod
        return httpx.Response(self.code, json=raw)

    def record(
        self,
        expected: facts.Expected,
        oid: int,
        status: str = "open",
        left: Decimal | None = None,
    ) -> None:
        entry = {
            "coin": expected.asset,
            "oid": oid,
            "side": "B" if expected.direction == "buy" else "A",
            "cloid": expected.cloid,
            "timestamp": self.now - 20,
            "triggerPx": fmt(expected.trigger or ZERO),
            "limitPx": fmt(expected.limit),
            "sz": fmt(expected.units if left is None else left),
            "origSz": fmt(expected.units),
            "reduceOnly": expected.reduce,
            "isTrigger": bool(expected.trigger),
            "children": [],
            "orderType": "Stop Market" if expected.trigger else "Limit",
            "tif": None if expected.trigger else "Ioc",
            "isPositionTpsl": False,
        }
        self.orders[oid] = {
            "status": status,
            "statusTimestamp": self.now - 10,
            "order": entry,
        }
