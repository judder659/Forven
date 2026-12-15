"""Keep an operator's reviewed account and the reduce-only dispatch together."""
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field

from forven.control_plane.credentials import propr_connection_info
from forven.db import get_db_best_effort, kv_read_scope


class ReviewedAccount(BaseModel):
    account_id: str = Field(min_length=1)
    credential_revision: str
    attempt_id: str | None = None


@contextmanager
def reviewed_account(adapter: Any, review: ReviewedAccount | None) -> Iterator[None]:
    """Reject stale browser confirmations without changing the existing API exit lane.

    Pin the credential reads to a WAL snapshot. Key replacement from a different
    API process cannot redirect the confirmed close/cancel while it is in flight.
    Never hold a database writer during a venue call.
    """
    if review is None:  # Existing programmatic clients without a browser review.
        yield
        return
    conflict = "The Propr account changed. Refresh positions and orders before confirming again."
    with get_db_best_effort(timeout_seconds=1.0) as conn, kv_read_scope(connection=conn):
        conn.execute("BEGIN")
        if propr_connection_info()["credential_revision"] != review.credential_revision:
            raise HTTPException(409, conflict)
        try:
            account_id, attempt_id = adapter.resolve_account(force_refresh=True)
        except Exception as exc:
            raise HTTPException(503, "Could not verify the account. Check open exposure directly at Propr.") from exc
        if account_id != review.account_id or attempt_id != review.attempt_id:
            raise HTTPException(409, conflict)
        yield
