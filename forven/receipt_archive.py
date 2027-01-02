"""Profile-local Hyperliquid evidence for reporting. Never write to the trading database."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from forven.portfolio.maker_close import netting_account_tag

NAME = "exchange-receipts.sqlite3"
log = logging.getLogger(__name__)


def identity(ledger: sqlite3.Connection) -> tuple[str, bool, str]:
    """Only the public master address and explicit network. Never read signing material."""
    row = ledger.execute(
        """SELECT json_extract(value,'$.hyperliquid_wallet'),
                  json_type(value,'$.hyperliquid_testnet')
           FROM kv WHERE key='forven:settings'"""
    ).fetchone()
    if not row or row[1] not in ("true", "false") or not re.fullmatch(r"0x[0-9a-fA-F]{40}", row[0] or ""):
        raise ValueError("Configure the public Hyperliquid wallet and network first.")
    testnet = row[1] == "true"
    return row[0].lower(), testnet, netting_account_tag(row[0], testnet)


def open_archive(path: Path) -> sqlite3.Connection:
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    if path.is_symlink() or not path.is_file():
        raise ValueError("Invalid receipt archive path.")
    db = sqlite3.connect(path, timeout=3)
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS capture(
                account TEXT PRIMARY KEY, since_ms INTEGER NOT NULL, until_ms INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events(
                account TEXT NOT NULL, kind TEXT NOT NULL, event_key TEXT NOT NULL,
                stamp_ms INTEGER NOT NULL, payload TEXT NOT NULL, checksum TEXT NOT NULL,
                PRIMARY KEY(account,kind,event_key)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS desk_estimates(
                account TEXT NOT NULL, asset TEXT NOT NULL, source TEXT NOT NULL,
                payload TEXT NOT NULL, checksum TEXT NOT NULL, PRIMARY KEY(account,asset)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS matches(
                account TEXT NOT NULL, trade_id TEXT NOT NULL, reason TEXT NOT NULL,
                entry_fee_usd TEXT, exit_fee_usd TEXT, candidate_exit_oid TEXT,
                receipt TEXT, PRIMARY KEY(account,trade_id)
            ) WITHOUT ROWID;
        """)
        return db
    except Exception:
        db.close()
        raise


def report_receipts(ledger: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Read one small projection per report, scoped to the actual open profile.

    Missing or unreadable archives must not affect existing verified receipts.
    The report reader separately validates each checksum and current book hash.
    """
    try:
        name = ledger.execute("PRAGMA database_list").fetchone()[2]
        if not name or Path(name).name != "forven.db":
            return {}
        path = Path(name).with_name(NAME)
        if not path.is_file() or path.is_symlink():
            return {}
        _, _, account = identity(ledger)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            return {tid: json.loads(raw) for tid, raw in db.execute(
                "SELECT trade_id, receipt FROM matches WHERE account=? AND receipt IS NOT NULL", (account,)
            )}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        log.warning("Receipt archive unavailable for this report.")
        return {}
