"""Bind the incumbent's provisional trade and its risk projection atomically.

The strict owner still performs all incumbent gates. This module has no venue
client and cannot switch ownership. The rehearsal ledger uses separate tables.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

from contextlib import AbstractContextManager

REGISTRATION_FAILURE = "Risk registration failed. Check Diagnostics before retrying."


class RegistrationFailure(RuntimeError):
    def __init__(self, trade_id: str) -> None:
        super().__init__(REGISTRATION_FAILURE)
        self.trade_id = trade_id


def bind(
    create: Callable[[sqlite3.Connection], str],
    register: Callable[[str, sqlite3.Connection], None],
    writer: AbstractContextManager[sqlite3.Connection],
) -> str:
    """Only an OPEN plus registration or an unsent FAILED row may commit."""
    from forven.sim.clock import get_now

    error = None
    with writer as conn:
        trade_id = create(conn)
        conn.execute("SAVEPOINT position_registration")
        try:
            register(trade_id, conn)
        except Exception as exc:
            # Keep the failed-open cooldown, discard any partial registration.
            conn.execute("ROLLBACK TO position_registration")
            error = exc
            row = conn.execute(
                "SELECT signal_data FROM trades WHERE id=?", (trade_id,)
            ).fetchone()
            if row is None:
                raise RegistrationFailure(trade_id) from exc
            sd = json.loads(row[0] or "{}")
            at = get_now().isoformat()
            sd.update(
                open_execution_failed=True,
                open_execution_failure_reason=REGISTRATION_FAILURE,
                open_execution_failed_at=at,
                entry_finalization_state="refused",
            )
            changed = conn.execute(
                """UPDATE trades SET status='FAILED',closed_at=?,failure_reason=?,signal_data=?
                   WHERE id=? AND status='OPEN' AND execution_type='live' AND fill_entry_price IS NULL""",
                (at, REGISTRATION_FAILURE, json.dumps(sd), trade_id),
            ).rowcount
            if changed != 1:
                raise RegistrationFailure(trade_id) from exc
        conn.execute("RELEASE position_registration")
    if error:
        raise RegistrationFailure(trade_id) from error
    return trade_id
