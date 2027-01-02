"""Validate an operator-supplied, anonymized wallet statement. Never store it.

An arithmetic match does not convert unverified costs to verified receipts.
All financial amounts arrive as decimal strings to keep the JSON round trip exact.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, field_validator

from forven.portfolio import accounting
from forven.portfolio.models import Frozen, Key, Millis

Alias = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,24}$")]
Dollars = Annotated[str, Field(pattern=r"^-?(0|[1-9][0-9]{0,17})(\.[0-9]{1,18})?$")]
Kind = Literal[
    "realized",
    "fees",
    "rebates",
    "funding",
    "settlement",
    "adjustment",
    "external",
    "transfer",
]


class Mark(Frozen):
    wallet: Alias
    at_ms: Millis
    equity: Dollars
    unrealized: Dollars
    carry: Dollars
    complete: StrictBool

    def balance(self, network: str) -> accounting.Balance:
        return accounting.Balance(
            network,
            self.wallet,
            self.at_ms,
            Decimal(self.equity),
            Decimal(self.unrealized),
            Decimal(self.carry),
            self.complete,
        )


class Movement(Frozen):
    wallet: Alias
    at_ms: Millis
    event_id: Key
    kind: Kind
    amount: Dollars
    transfer_id: Key | None = None
    reference: Key | None = None

    def event(self, network: str) -> accounting.CashEvent:
        return accounting.CashEvent(
            network,
            self.wallet,
            self.at_ms,
            self.event_id,
            self.kind,
            Decimal(self.amount),
            self.transfer_id or "",
            self.reference or "",
        )


class Statement(Frozen):
    schema_version: Literal[1]
    network: Literal["mainnet", "testnet", "simulation"]
    precision_usd: Dollars
    precision_source: Key
    history_complete: StrictBool
    opening: tuple[Mark, ...] = Field(min_length=1, max_length=128)
    closing: tuple[Mark, ...] = Field(min_length=1, max_length=128)
    events: tuple[Movement, ...] = Field(max_length=100_000)

    @field_validator("precision_usd")
    @classmethod
    def valid_precision(cls, value: str) -> str:
        if Decimal(value) <= 0:
            raise ValueError("precision_required")
        return value


def check(request: Statement) -> dict[str, Any]:
    result = accounting.reconcile(
        [m.balance(request.network) for m in request.opening],
        [m.balance(request.network) for m in request.closing],
        (m.event(request.network) for m in request.events),
        precision=Decimal(request.precision_usd),
        history_complete=request.history_complete,
    )
    aliases = frozenset(m.wallet for m in request.opening)
    for mark, row in zip(request.opening, result["by_wallet"], strict=True):
        row["wallet"] = mark.wallet
    report = None
    if request.network != "simulation":
        from forven.portfolio import read_model

        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        start = epoch + timedelta(milliseconds=result["from_ms"])
        end = epoch + timedelta(milliseconds=result["to_ms"])
        with read_model.read() as conn:
            report = accounting.audit_closes(
                conn, start, end, network=request.network, statement_wallets=aliases
            )
    return {
        **result,
        "schema_version": 1,
        "source": "operator_statement",
        "stored": False,
        "pilot_evidence": False,
        "ledger": report,
        "precision_source": request.precision_source,
    }


def example() -> dict[str, Any]:
    start = 1_800_000_000_000
    end = start + 86_400_000
    first = Mark(
        wallet="alpha",
        at_ms=start,
        equity="500",
        unrealized="2",
        carry="0",
        complete=True,
    )
    other = first.model_copy(update={"wallet": "beta"})
    return Statement(
        schema_version=1,
        network="simulation",
        precision_usd="0.01",
        precision_source="fixture",
        history_complete=True,
        opening=(first, other),
        closing=(
            first.model_copy(
                update={"at_ms": end, "equity": "535", "unrealized": "3", "carry": "1"}
            ),
            other.model_copy(update={"at_ms": end, "equity": "509"}),
        ),
        events=tuple(
            Movement(
                wallet=wallet,
                at_ms=start + index,
                event_id=f"event-{index}",
                kind=kind,
                amount=amount,
                transfer_id="pair" if kind == "transfer" else None,
            )
            for index, (wallet, kind, amount) in enumerate(
                (
                    ("alpha", "external", "40"),
                    ("alpha", "transfer", "-9"),
                    ("beta", "transfer", "9"),
                    ("alpha", "realized", "4"),
                    ("alpha", "fees", "-1.50"),
                    ("alpha", "rebates", "0.50"),
                    ("alpha", "funding", "-1"),
                )
            )
        ),
    ).model_dump(mode="json", exclude_none=True)
