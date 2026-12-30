"""Shared utilities for Forven."""

import base64
import hashlib
import logging
import math
import os
import secrets
import time
from pathlib import Path
from typing import Any

from forven.roster import LEGACY_REVIEW_STAGES

log = logging.getLogger("forven")


# Untrusted strategy code runs ONLY inside the out-of-process strategy worker
# (forven.sandbox.strategy_worker sets FORVEN_IN_STRATEGY_WORKER). That worker must
# never reach the production database: the confused-deputy modules it can still
# import (forven.scanner re-exports get_db/kv_get/kv_set; forven.data/data_manager)
# funnel DB reads, secret decryption (kv_get), trade tampering and settings /
# kill-switch writes through the guarded SQLite connection factories. Refusing a connection
# here is the boundary that makes a guard bypass inert (see
# the 2026-06 strategy-import security audit, R3). The parent process never
# sets this flag, so the guard is a no-op outside the sandbox.
_STRATEGY_WORKER_FLAG = "FORVEN_IN_STRATEGY_WORKER"


def assert_db_access_allowed() -> None:
    """Guard every local SQLite store before opening a connection."""
    if os.environ.get(_STRATEGY_WORKER_FLAG):
        raise RuntimeError(
            "database access is disabled inside the strategy sandbox "
            "(forven.db connection requested from the isolated strategy worker)"
        )


def replace_staged_file(staged: Path, destination: Path) -> None:
    """Publish a closed temporary file, tolerating brief Windows sharing conflicts."""
    # Retry only the atomic rename. The caller retains ownership of the
    # staged file and handles cleanup if the destination stays unavailable.
    for attempt in range(6):
        try:
            staged.replace(destination)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or attempt == 5:
                raise
            time.sleep(0.01 * 2**attempt)


def is_remote() -> bool:
    """Detect if running in a remote/headless environment (SSH, codespaces, etc.)."""
    indicators = [
        "SSH_CLIENT",
        "SSH_TTY",
        "SSH_CONNECTION",
        "REMOTE_CONTAINERS",
        "CODESPACES",
    ]
    if any(os.environ.get(k) for k in indicators):
        return True
    # Headless Linux: no DISPLAY and no WAYLAND_DISPLAY
    if os.name == "posix" and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return True
    return False


def generate_pkce() -> tuple[str, str]:
    """Generate PKCE verifier and S256 challenge."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def generate_state() -> str:
    """Generate a random OAuth state parameter."""
    return secrets.token_urlsafe(32)


# The scheduled validation lookup and lifecycle parser must use the same
# spelling set. Unknown stages are never a request for automated research.
TESTING_STAGES = {
    "quick_screen": "quick_screen",
    "researching": "quick_screen",
    "developing": "quick_screen",
    "ideation": "quick_screen",
    "candidate": "quick_screen",
    "generated": "quick_screen",
    "gauntlet": "gauntlet",
    "backtesting": "gauntlet",
    "testing": "gauntlet",
    "validation": "gauntlet",
    "ranked": "gauntlet",
}


def normalize_stage(value: str | None) -> str:
    """Consolidated logic to map lifecycle aliases to canonical stages.

    Tradable pipeline:
    quick_screen -> gauntlet -> paper -> live_graduated

    Terminal states:
    archived, rejected, backtest_failed

    The former research_only ("Parked") side lane was retired in Sept 2026; a
    strategy that cannot be fairly tested is archived with an untestable
    status_reason instead (see untestable_status_reason).
    """
    return requested_stage(value) or "quick_screen"


def requested_stage(value: str | None) -> str | None:
    """Canonical write target. Never reinterpret a typo or retired review as recovery."""
    normalized = str(value or "").strip().lower()
    if not normalized or normalized in LEGACY_REVIEW_STAGES:
        return None

    aliases = {
        **TESTING_STAGES,

        # Retired research_only lane: legacy spellings read as the graveyard.
        "research_only": "archived",
        "research-only": "archived",
        "researchonly": "archived",

        # paper aliases
        "paper_trading": "paper",
        "papertrading": "paper",
        "paper-trading": "paper",
        "paper_queued": "paper",
        "paper_running": "paper",
        "paper_evaluated": "paper",
        "paper_staging": "paper",
        
        # live_graduated aliases
        "deployed": "live_graduated",
        "live": "live_graduated",
        "execution": "live_graduated",
        "promoted": "live_graduated",
        
        # Terminal states
        "retired": "archived",
        "trash": "archived",
        "killed": "archived",
        "deprecated": "archived",
        "failed": "rejected",
        "backtest_failed": "backtest_failed",
        "backtest-failed": "backtest_failed",
        "backtestfailed": "backtest_failed",
    }
    
    mapped = aliases.get(normalized, normalized)
    valid = {
        "quick_screen",
        "gauntlet",
        "paper",
        "live_graduated",
        "archived",
        "rejected",
        "backtest_failed",
    }
    return mapped if mapped in valid else None


UNTESTABLE_PREFIX = "untestable"


def untestable_status_reason(code: str, detail: str | None = None) -> str:
    """status_reason for a strategy archived because it could not be fairly tested.

    Untestable is not a merit verdict: the code cannot run, reads future bars,
    lacks data, or cannot gather enough validation history. The prefix lets the
    Forge and the evidence consumers (hypothesis verdicts, skill outcomes) tell
    these graveyard rows apart from strategies that failed on merit.
    """
    text = " ".join(str(detail or "").split())
    reason = f"{UNTESTABLE_PREFIX}:{code}: {text}" if text else f"{UNTESTABLE_PREFIX}:{code}"
    return reason[:500]


def is_untestable_reason(status_reason: str | None) -> bool:
    return str(status_reason or "").strip().lower().startswith(f"{UNTESTABLE_PREFIX}:")


def params_fingerprint(params: Any) -> str | None:
    """Stable short fingerprint of a strategy params blob (dict or JSON string).

    Robustness validation rows stamp the fingerprint of the params they were run
    against; the gauntlet status compares it to the strategy's CURRENT params to
    flag results as STALE once the params they validated have changed. Returns
    None for empty/unparseable input (callers treat that as "staleness unknown").
    """
    import json

    if params is None:
        return None
    value = params
    if isinstance(value, (bytes, str)):
        text = value.decode() if isinstance(value, bytes) else value
        text = text.strip()
        if not text:
            return None
        try:
            value = json.loads(text)
        except Exception:
            value = text
    try:
        canonical = json.dumps(value, sort_keys=True, default=str)
    except Exception:
        return None
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def sanitize_json_floats(value: Any) -> Any:
    """Recursively replace non-finite floats (nan, +/-inf) with None.

    Starlette's JSONResponse rejects these with `ValueError: Out of range
    float values are not JSON compliant`. Metrics like profit_factor can
    legitimately be +inf (zero losses); a sibling `*_is_infinite` flag
    preserves the signal once the wire value is None.
    """
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, dict):
        return {k: sanitize_json_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_json_floats(v) for v in value]
    if isinstance(value, tuple):
        return tuple(sanitize_json_floats(v) for v in value)
    return value
