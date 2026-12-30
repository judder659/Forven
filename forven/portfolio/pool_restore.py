"""Offline verification of a newly restored, isolated database. Never run a worker."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

from pydantic import StrictBool

from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, identity
from forven.portfolio.pool_ledger import legs, rebuild
from forven.portfolio.schema import install


class Manifest(Frozen):
    remote_copy: Key
    database_sha256: Key
    journal: Key
    profile_files: dict[Key, Key]
    recovery_key_id: Key
    source_identity: Key
    required_files: tuple[Key, ...]
    signing_disabled: StrictBool
    network_disabled: StrictBool


def journal(conn: sqlite3.Connection) -> str:
    """Stable, streaming audit over economic facts and operator/evidence history."""
    digest = hashlib.sha256()
    tables = (
        "pool_owners",
        "pool_mandates",
        "pool_hold_releases",
        "pool_signals",
        "pool_orders",
        "pool_effects",
        "pool_legs",
        "pool_postings",
        "pool_exits",
        "pool_marks",
        "pool_protection",
        "pool_seals",
        "pool_tracking",
        "pool_samples",
        "pool_reviews",
        "pool_commands",
        "pool_lifecycle",
        "pool_cycles",
        "pool_corrections",
        "pool_observations",
        "pool_campaigns",
        "pool_frames",
        "portfolio_trials",
        "portfolio_trial_inputs",
        "portfolio_events",
        "trades",
    )
    for table in tables:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue
        digest.update(table.encode("ascii"))
        width = len(list(conn.execute(f"PRAGMA table_info({table})")))
        ordering = ",".join(str(i + 1) for i in range(width))
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY {ordering}"):
            digest.update(
                identity(
                    tuple(x.hex() if isinstance(x, bytes) else x for x in row)
                ).encode("ascii")
            )
    return digest.hexdigest()


def verify(
    database: Path,
    expected: Manifest,
    *,
    profile_files: dict[str, str],
    key_id: str,
    source: str,
) -> dict:
    """Verify the archive receipt separately from the caller's copy. No in-place migration or lease."""
    if (
        not expected.network_disabled
        or not expected.signing_disabled
        or expected.recovery_key_id != key_id
        or expected.source_identity != source
        or not expected.required_files
        or not set(expected.required_files) <= profile_files.keys()
        or expected.profile_files != profile_files
    ):
        raise Conflict("restore_manifest_mismatch")
    if (
        not database.is_file()
        or database.is_symlink()
        or any(
            Path(str(database) + suffix).exists()
            for suffix in ("-wal", "-journal", "-shm")
        )
    ):
        raise Conflict("restore_not_isolated")
    with database.open("rb") as stream:
        if (
            hashlib.file_digest(stream, "sha256").hexdigest()
            != expected.database_sha256
        ):
            raise Conflict("restore_file_mismatch")
    # Apply schema changes only to an ephemeral offline copy.
    with (
        closing(
            sqlite3.connect(
                database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
            )
        ) as original,
        closing(sqlite3.connect(":memory:")) as scratch,
    ):
        original.execute("PRAGMA query_only=ON")
        original.execute("PRAGMA trusted_schema=OFF")
        if journal(original) != expected.journal:
            raise Conflict("restore_journal_mismatch")
        original.backup(scratch)
        scratch.execute("PRAGMA foreign_keys=ON")
        scratch.execute("BEGIN IMMEDIATE")
        install(scratch)
        before = journal(scratch)
        install(scratch)
        if (
            before != journal(scratch)
            or scratch.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or scratch.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise Conflict("restore_database_inconsistent")
        scopes = [row[0] for row in scratch.execute("SELECT account FROM pool_owners")]
        if any(legs(scratch, k, closed=True) != rebuild(scratch, k) for k in scopes):
            raise Conflict("restore_inventory_mismatch")
        scratch.execute("""UPDATE pool_owners SET epoch=epoch+1,holder='offline',state='halted',
                         incident='restore_quarantined',snapshot_id=NULL""")
        pending = scratch.execute(
            "SELECT COUNT(*) FROM pool_orders WHERE terminal_ms IS NULL"
        ).fetchone()[0]
        unknown = scratch.execute(
            "SELECT COUNT(*) FROM pool_effects WHERE settled_ms IS NULL"
        ).fetchone()[0]
        return {
            "receipt": identity(expected),
            "source": source,
            "accounts": len(scopes),
            "pending_orders": pending,
            "unresolved_maintenance": unknown,
            "authority": "disabled",
            "activation_allowed": False,
            "journal": expected.journal,
        }
