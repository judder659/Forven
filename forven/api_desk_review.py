"""Match desk confirmations to the reviewed account before dispatch."""

import re
from collections.abc import AsyncIterator
from threading import Lock

from fastapi import Depends, HTTPException, Request

from forven.api_domains import paper_control, trading
from forven.api_domains.paper import _compat_strategy_id_from_session_id


def check_desk_review(request: Request) -> str | None:
    """Additional consistency check for desk clients, independent of operator authorization."""
    fields = request.headers.getlist("x-forven-account-scope")
    if not fields:
        return None  # Legacy API clients have no pending desk confirmation.
    expected = fields[0]
    conflict = HTTPException(status_code=409, detail="The account changed. Refresh and review the action again.")
    if len(fields) != 1 or not expected:
        raise conflict
    session_id = request.path_params.get("session_id")
    if session_id:
        session = paper_control._resolve_action_session(session_id)
        request.state.desk_session = paper_control.session_identity(session)
        if not paper_control._session_is_live(session):
            if expected == "paper" and session.get("compat_kind") == "paper":
                return expected
            raise conflict
        if session.get("account_scope") != expected:
            raise conflict
    if expected == "paper" or expected != trading.current_account_scope():
        raise conflict
    return expected


# The two desks share one API process. Reject overlapping submissions instead
# of queuing a second action behind a slow exchange call.
_in_flight: set[str] = set()
_guard = Lock()


async def bind_review(request: Request, expected: str | None = Depends(check_desk_review)) -> AsyncIterator[None]:
    """Carry the reviewed state into FastAPI's worker thread."""
    fields = request.headers.getlist("x-forven-position-review")
    review = None
    if fields:
        if (not expected or len(fields) != 1 or not re.fullmatch("[0-9a-f]{64}", fields[0])
                or not request.path_params.get("session_id") or request.url.path.endswith("/open-position")):
            raise HTTPException(status_code=409, detail="Invalid position review. Refresh and review the action again.")
        review = fields[0]
    session = getattr(request.state, "desk_session", None)
    # A stamped URL and a legacy strategy ID address the same book. Its open,
    # close, flip and protection edits must share a lock, even for clients that
    # don't send review headers or that observed a later position fingerprint.
    key = _compat_strategy_id_from_session_id(str(request.path_params["session_id"])).strip()
    with _guard:
        if key in _in_flight:
            raise HTTPException(status_code=409, detail="An action on this position is already in progress.")
        _in_flight.add(key)
    session_token = paper_control.reviewed_session.set(session)
    token = paper_control.reviewed_account.set(expected)
    position_token = paper_control.reviewed_position.set(review)
    try:
        yield
    finally:
        paper_control.reviewed_position.reset(position_token)
        paper_control.reviewed_account.reset(token)
        paper_control.reviewed_session.reset(session_token)
        with _guard:
            _in_flight.discard(key)
