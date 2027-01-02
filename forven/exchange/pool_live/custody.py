"""Exclusive leases and an independent, irreversible send high-water mark.

The signer is a separate OS principal from the application. Its journal and
anchor have different restore policies. Only their public heads go to the
guardian, which must run against one authoritative, non-restored store.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from forven.exchange.pool_live.authority import Approved, Digest, Seal, Trust, message
from forven.exchange.pool_live.transport import decode
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Millis, encode, identity

LEASE_MS = 15_000
SKEW = 1_000


def directory(path: Path) -> None:
    if not path.is_absolute() or path.resolve() != path:
        raise Conflict("absolute_private_directory_required")
    s = path.stat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.geteuid() or s.st_mode & 0o077:
        raise Conflict("private_directory_required")


def read_file(path: Path, *, secret: bool = False, limit: int = 4_194_304) -> bytes:
    """Never follow a final symlink, read a device/pipe, or include bytes in errors."""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        s = os.fstat(fd)
        if (
            not stat.S_ISREG(s.st_mode)
            or s.st_size > limit
            or s.st_nlink != 1
            or secret
            and (s.st_uid != os.geteuid() or s.st_mode & 0o077)
        ):
            raise Conflict("unsafe_file")
        data = os.read(fd, limit + 1)
        if len(data) != s.st_size or os.fstat(fd).st_mtime_ns != s.st_mtime_ns:
            raise Conflict("inconsistent_read")
        return data
    finally:
        os.close(fd)


def publish(path: Path, data: Any) -> None:
    """Atomic replacement of a public receipt or challenge under the service's own directory."""
    raw = encode(data).encode()
    tmp = path.with_name(".write-" + secrets.token_hex(16))
    with os.fdopen(
        os.open(tmp, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600), "wb"
    ) as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def exclusive(directory_path: Path) -> Iterator[None]:
    import fcntl

    directory(directory_path)
    d = os.open(
        directory_path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY | os.O_CLOEXEC
    )
    try:
        try:
            fcntl.flock(d, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Conflict("signer_in_use") from None
        yield
    finally:
        os.close(d)


def database(path: Path, *, create: bool = False) -> sqlite3.Connection:
    directory(path.parent)
    if create:
        os.close(
            os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        )
    s = path.lstat()
    if (
        not stat.S_ISREG(s.st_mode)
        or s.st_uid != os.geteuid()
        or s.st_nlink != 1
        or s.st_mode & 0o077
    ):
        raise Conflict("unsafe_database")
    c = sqlite3.connect(
        path.as_uri() + "?mode=rw", uri=True, timeout=0.25, isolation_level=None
    )
    c.execute("PRAGMA trusted_schema=OFF")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA synchronous=FULL")
    if (
        c.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal"
        or c.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or c.execute("PRAGMA foreign_key_check").fetchone()
    ):
        c.close()
        raise Conflict("journal_integrity_failed")
    return c


@contextmanager
def write(c: sqlite3.Connection) -> Iterator[None]:
    if c.in_transaction:
        raise Conflict("nested_effect_transaction")
    with c:
        c.execute("BEGIN IMMEDIATE")
        yield


class Head(Frozen):
    sequence: Millis
    nonce: Millis
    digest: Digest


class Challenge(Frozen):
    trust: Digest
    packet: Digest
    account: Digest
    epoch: Millis
    provision: Digest
    session: Digest
    issued_ms: Millis
    head: Head
    journal_generation: Millis

    @property
    def key(self) -> str:
        return identity("hl-session-v1", self)


class Lease(Frozen):
    request: Challenge
    seal: Seal

    def check(self, trust: Trust, expected: Challenge, now: int) -> None:
        q = self.request
        if (
            q != expected
            or q.trust != trust.key
            or q.account != trust.target.account.key
            or not q.issued_ms <= self.seal.issued_ms <= now
            or self.seal.expires_ms > q.issued_ms + LEASE_MS
        ):
            raise Conflict("wrong_signer_session")
        self.seal.check(trust, "lease", q.key, now)


def guardian_schema(c: sqlite3.Connection) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS guard_reply(account TEXT PRIMARY KEY,data TEXT NOT NULL)"
    )
    c.execute("""CREATE TABLE IF NOT EXISTS guard(account TEXT PRIMARY KEY,epoch INTEGER NOT NULL,
        provision TEXT NOT NULL,session TEXT NOT NULL,through_ms INTEGER NOT NULL,issued_ms INTEGER NOT NULL,
        sequence INTEGER NOT NULL,nonce INTEGER NOT NULL,digest TEXT NOT NULL,generation INTEGER NOT NULL,
        packet TEXT NOT NULL, revoked INTEGER NOT NULL)""")


def issue(
    c: sqlite3.Connection,
    trust: Trust,
    approved: Approved,
    q: Challenge,
    now: int,
    key: Ed25519PrivateKey,
) -> Lease:
    """Single serialized guardian. Restarts and cross-host failover use new random challenges."""
    m = approved.packet.mandate
    p = m.proposal
    # A guardian never grants signing authority on a different mandate, even for the same agent.
    if (
        key.public_key().public_bytes_raw().hex() != trust.guardian.public
        or q.trust != trust.key
        or q.packet != approved.packet.key
        or q.epoch != p.epoch
        or q.provision != m.provision
        or q.account != p.account
        or not 0 <= now - q.issued_ms <= 3000
        or not approved.operator.issued_ms <= now < m.protect_until_ms
    ):
        raise Conflict("guardian_request_invalid")
    approved.review.check(trust, "review", q.packet, now)
    approved.operator.check(trust, "mandate", identity(q.packet, approved.review), now)
    until = min(m.protect_until_ms, q.issued_ms + LEASE_MS)
    h = q.head
    with write(c):
        row = c.execute("SELECT * FROM guard WHERE account=?", (q.account,)).fetchone()
        if row:
            (
                _,
                epoch,
                provision,
                session,
                through,
                latest,
                seq,
                nonce,
                digest,
                generation,
                packet,
                revoked,
            ) = row
            if (
                q.epoch < epoch
                or q.issued_ms <= latest
                or (q.session != session or q.epoch != epoch)
                and now < through + SKEW
                or q.epoch == epoch
                and (revoked or provision != q.provision or packet != q.packet)
                or q.epoch > epoch
                and (
                    q.epoch != epoch + 1
                    or p.change != "renew"
                    or not revoked
                    or provision == q.provision
                )
                or h.sequence < seq
                or h.nonce < nonce
                or q.journal_generation < generation
                or h.sequence == seq
                and (h.digest != digest or h.nonce != nonce)
            ):
                raise Conflict("guardian_fenced")
        elif p.change != "pilot":
            raise Conflict("guardian_initial_pilot_required")
        c.execute(
            "INSERT OR REPLACE INTO guard VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
            (
                q.account,
                q.epoch,
                q.provision,
                q.session,
                until,
                q.issued_ms,
                h.sequence,
                h.nonce,
                h.digest,
                q.journal_generation,
                q.packet,
            ),
        )
    sig = key.sign(message(trust, "lease", q.key, now, until)).hex()
    return Lease(request=q, seal=Seal(issued_ms=now, expires_ms=until, signature=sig))


def revoke(c: sqlite3.Connection, trust: Trust) -> None:
    with write(c):
        if not c.execute(
            "UPDATE guard SET revoked=1 WHERE account=?", (trust.target.account.key,)
        ).rowcount:
            raise Conflict("no_guardian_session")


def load_json(path: Path) -> Any:
    return decode(read_file(path))
