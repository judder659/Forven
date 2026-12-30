"""Record a confirmed safety request without opening an incumbent exchange connection."""

from __future__ import annotations

import logging
import os
import re
import secrets
import time

from collections.abc import Callable, Mapping

log = logging.getLogger(__name__)


def request(
    set_system_paused: Callable[..., object],
    get_system_pause_state: Callable[[], Mapping[str, object]],
) -> dict[str, object]:
    # Scope comes from a private deployment setting. No HTTP parameter selects
    # the account, policy, signer or authority for a reduction.
    packet = os.getenv("FORVEN_POOL_PACKET_ID", "")
    api = os.getenv("FORVEN_API_KEY", "").strip()
    operator = os.getenv("FORVEN_OPERATOR_KEY", "").strip()
    emergency = None
    if re.fullmatch("[0-9a-f]{64}", packet) and api and operator and api != operator:
        emergency = dict(
            packet=packet,
            request=secrets.token_hex(32),
            at_ms=time.time_ns() // 1_000_000,
        )
    posted = False
    try:
        set_system_paused(True, pool_emergency=emergency)
        posted = bool(emergency)
    except Exception as exc:
        log.critical("Emergency pause write failed (%s)", type(exc).__name__)
    try:
        paused = get_system_pause_state()["paused"]
    except Exception:
        paused = None
    log.critical(
        "Pool emergency requested. Pause %s. Request stored %s. Venue unconfirmed.",
        paused,
        posted,
    )
    return {
        "ok": False,
        "execution_owner": "pool",
        "system_paused": paused,
        "request_stored": posted,
        "closed": [],
        "unconfirmed_count": 1,
        "open_live_rows": None,
        "requires_reconciliation": True,
        "error": (
            "Emergency requested. Verify the pool signer and every position, order and stop at the venue immediately."
            if posted and paused is True
            else "Emergency delivery unconfirmed. Use the independent console and verify the venue immediately."
        ),
    }
