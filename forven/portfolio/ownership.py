"""Exclusive economic-account ownership and durable execution fences.

Caller supplies the transaction. A fence is process-local, never a request
body. An external signing service must independently enforce the generation
before any non-simulated account can be provisioned. No such grant is made
from a local SQLite record.
"""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from typing import Concatenate, Literal, ParamSpec, Protocol, TypeVar

from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import Batch, Frozen, Key, identity

Allocator = Literal["slots", "compare", "pool"]
Posture = Literal["running", "paused", "reduce_only", "flatten", "halted"]
Effect = Literal["open", "exit", "protect", "cancel", "leverage", "flatten"]


# No generic HTTP or settings write may promote this build to a live signer.
def allocator(raw: object = "slots") -> Allocator:
    if raw == "slots":
        return "slots"
    if raw == "compare":
        return "compare"
    if raw == "pool":
        return "pool"
    raise Conflict("allocator_unavailable")


def require_incumbent(raw: object) -> None:
    if allocator(raw) == "pool":
        raise Conflict("pool_owner_required")


class Account(Frozen):
    """Opaque, resolved owner and subaccount tags. No profile or key aliases."""

    network: Literal["simulation", "testnet", "mainnet"]
    owner: Key
    subaccount: Key = "main"

    @property
    def key(self) -> str:
        return identity(
            "hyperliquid", self.network, self.owner.lower(), self.subaccount.lower()
        )


class VenueGuard(Protocol):
    """In-process capability owned solely by the independent signer service."""

    network: Literal["mainnet", "testnet"]
    signer: str
    release: str

    def verify(
        self,
        conn: sqlite3.Connection,
        writer: Writer,
        now: int,
        effect: Effect | None,
        increases_net: bool,
    ) -> None: ...

    def confirm(
        self, action: str, subject: str, digest: str, actor: str, now: int
    ) -> None: ...


@dataclass(frozen=True)
class Writer:
    account: str
    epoch: int
    token: str = field(repr=False)
    venue: VenueGuard | None = field(default=None, repr=False)

    @property
    def network(self) -> Literal["mainnet", "testnet", "simulation"]:
        return self.venue.network if self.venue else "simulation"

    @property
    def signer(self) -> str:
        return (
            self.venue.signer
            if self.venue
            else identity("recording", self.account, self.epoch)
        )

    def accepts(self, batch: Batch) -> bool:
        scope = batch.snapshot.scope
        return (
            batch.mode == ("mandated" if self.venue else "rehearsal")
            and scope.network == self.network
            and scope.book == "main"
            and Account(network=self.network, owner=scope.wallet).key == self.account
            and (self.venue is None or scope.profile == "pool")
        )


def transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("execution_requires_write_transaction")


_P = ParamSpec("_P")
_R = TypeVar("_R")


def atomic(
    fn: Callable[Concatenate[sqlite3.Connection, _P], _R],
) -> Callable[Concatenate[sqlite3.Connection, _P], _R]:
    """Keep a multi-row decision atomic even if its caller catches a rejection."""

    @wraps(fn)
    def apply(conn: sqlite3.Connection, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        transaction(conn)
        conn.execute("SAVEPOINT execution_decision")
        try:
            return fn(conn, *args, **kwargs)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK TO execution_decision")
            raise
        finally:
            if conn.in_transaction:
                conn.execute("RELEASE execution_decision")

    return apply


def _row(conn: sqlite3.Connection, account: str) -> sqlite3.Row:
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        "SELECT * FROM pool_owners WHERE account=?", (account,)
    ).fetchone()
    if row is None:
        raise Conflict("owner_missing")
    return row


def provision(
    conn: sqlite3.Connection, account: Account, policy: str, now: int, expires: int
) -> Writer:
    """Install a paused owner. Only the simulation transport is provisionable here."""
    transaction(conn)
    if account.network != "simulation" or account.owner.lower() in ("unknown", "none"):
        raise Conflict("external_signer_required")
    if not policy or not 0 <= now < expires:
        raise Conflict("mandate_invalid")
    writer = Writer(account.key, 1, secrets.token_hex(32))
    inserted = conn.execute(
        """INSERT INTO pool_owners(account,epoch,holder,network,mode,generation,policy,expires_ms,last_ms,state)
        VALUES(?,1,?,'simulation','pool',0,?,?,?,'paused') ON CONFLICT(account) DO NOTHING""",
        (writer.account, identity(writer.token), policy, expires, now),
    )
    if not inserted.rowcount:
        raise Conflict("owner_exists")
    event(
        conn,
        writer.account,
        identity("provision", 1),
        "provision",
        policy,
        now,
        now,
        {"epoch": 1},
    )
    return writer


def authorize(
    conn: sqlite3.Connection,
    writer: Writer,
    now: int,
    *,
    effect: Effect | None = None,
    increases_net: bool = False,
    continuing_exit: bool = False,
    version: int | None = None,
) -> sqlite3.Row:
    transaction(conn)
    row = _row(conn, writer.account)
    if (
        row["epoch"] != writer.epoch
        or row["holder"] != identity(writer.token)
        or row["network"] != writer.network
        or row["mode"] != "pool"
    ):
        raise Conflict("owner_changed")
    if writer.venue is not None:
        if configured() != "pool" or writer.network not in ("testnet", "mainnet"):
            raise Conflict("exclusive_pool_required")
        writer.venue.verify(conn, writer, now, effect, increases_net)
    if now < row["last_ms"]:
        raise Conflict("clock_regression")
    if version is not None and row["generation"] != version:
        raise Conflict("stale_revision")
    if effect is None:
        return row
    if effect not in ("open", "exit", "protect", "cancel", "leverage", "flatten"):
        raise Conflict("unknown_effect")
    state = row["state"]
    if state not in ("running", "paused", "reduce_only", "flatten"):
        raise Conflict("sends_halted")
    if effect in ("open", "leverage") and (state != "running" or row["incident"]):
        raise Conflict("entries_paused")
    if effect == "flatten" and state != "flatten":
        raise Conflict("flatten_not_authorized")
    if increases_net and effect != "open":
        if (
            effect != "exit"
            or row["incident"]
            or not (state == "running" or (state == "paused" and continuing_exit))
        ):
            raise Conflict("net_increase_forbidden")
    if (effect in ("open", "leverage") or increases_net) and now >= row["expires_ms"]:
        raise Conflict("mandate_expired")
    return row


def advance(
    conn: sqlite3.Connection, writer: Writer, now: int, *, incident: str | None = None
) -> int:
    row = authorize(conn, writer, now)
    state = row["state"]
    if incident and state in ("running", "paused"):
        state = "reduce_only"
    conn.execute(
        """UPDATE pool_owners SET generation=generation+1,last_ms=?,state=?,
                  incident=COALESCE(incident,?) WHERE account=?""",
        (now, state, incident, writer.account),
    )
    if incident:
        event(
            conn,
            writer.account,
            identity("incident", row["generation"]),
            "incident",
            incident,
            now,
            now,
            {"reason": incident, "epoch": writer.epoch},
        )
    return row["generation"] + 1


def pending(conn: sqlite3.Connection, account: str) -> bool:
    return bool(
        conn.execute(
            """SELECT 1 FROM pool_orders WHERE account=? AND terminal_ms IS NULL UNION ALL
           SELECT 1 FROM pool_effects WHERE account=? AND settled_ms IS NULL LIMIT 1""",
            (account, account),
        ).fetchone()
    )


def clean(conn: sqlite3.Connection, account: str) -> bool:
    return (
        not pending(conn, account)
        and not conn.execute(
            "SELECT 1 FROM pool_exits WHERE account=? LIMIT 1", (account,)
        ).fetchone()
        and not conn.execute(
            "SELECT 1 FROM pool_legs WHERE account=? AND closed_ms IS NULL", (account,)
        ).fetchone()
        and not conn.execute(
            "SELECT 1 FROM pool_protection WHERE account=? AND (due_ms IS NOT NULL OR receipt IS NOT NULL)",
            (account,),
        ).fetchone()
    )


@atomic
def fence(
    conn: sqlite3.Connection,
    writer: Writer,
    now: int,
    *,
    stopped: bool,
    new_owner: bool = False,
) -> Writer:
    """Rotate the capability only on affirmative exclusion. Preserve all possible fills."""
    row = authorize(conn, writer, now)
    if writer.venue is not None:
        raise Conflict("external_fence_required")
    if not stopped or (new_owner and not clean(conn, writer.account)):
        raise Conflict("writer_not_quiescent")
    successor = Writer(writer.account, writer.epoch + 1, secrets.token_hex(32))
    from forven.portfolio.pool_orders import unsent

    for (intent,) in conn.execute(
        """SELECT intent FROM pool_orders WHERE account=?
              AND sent_ms IS NULL AND terminal_ms IS NULL""",
        (writer.account,),
    ).fetchall():
        unsent(conn, writer, intent, now, "writer_fenced")
    conn.execute(
        """UPDATE pool_orders SET state='unknown' WHERE account=?
                 AND sent_ms IS NOT NULL AND terminal_ms IS NULL""",
        (writer.account,),
    )
    state = (
        row["state"]
        if row["state"] in ("halted", "flatten", "reduce_only")
        else "paused"
    )
    conn.execute(
        """UPDATE pool_owners SET epoch=?,holder=?,generation=generation+1,
                 state=?,snapshot_id=NULL,last_ms=? WHERE account=?""",
        (successor.epoch, identity(successor.token), state, now, writer.account),
    )
    event(
        conn,
        writer.account,
        identity("fenced", successor.epoch),
        "fenced",
        writer.account,
        now,
        now,
        {"epoch": successor.epoch, "previous": row["generation"]},
    )
    return successor


def configured() -> Allocator:
    """Deployment setting only. A settings API or preview cannot select a venue writer."""
    import os

    return allocator(os.environ.get("FORVEN_ALLOCATION_MODE", "slots"))


def incumbent_hold() -> str | None:
    """Compatibility veto shared by legacy scanner, lifecycle and venue entry paths."""
    try:
        require_incumbent(configured())
    except Conflict as exc:
        return str(exc)
    return None
