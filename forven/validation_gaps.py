"""Walk-forward settings shared by the history planner and validation runners."""
from __future__ import annotations

DEFAULT_PURGE_GAP = 6
DEFAULT_EMBARGO_PCT = 0.02
GAP_KEYS = ("walkforward_purge_gap", "walkforward_embargo_pct")
ZERO_OVERRIDE = "_walkforward_zero_override"
_GAP_AUDIT_IDS = {f"backtesting-defaults.{key}" for key in GAP_KEYS}


def normalize_saved_gaps(settings: dict) -> None:
    """Upgrade the old persisted default pair without resetting custom settings.

    Older releases wrote both zeros on every save. Honor an explicit change to
    zero in the audit trail, and remember it when that bounded log rolls over.
    """
    if not all(settings.get(key) == 0 for key in GAP_KEYS):
        settings.pop(ZERO_OVERRIDE, None)
        return
    audit = settings.get("audit_log")
    if settings.get(ZERO_OVERRIDE) is True or (isinstance(audit, list) and any(
        isinstance(entry, dict) and entry.get("to") == 0
        and str(entry.get("id")) in _GAP_AUDIT_IDS
        for entry in audit
    )):
        settings[ZERO_OVERRIDE] = True
        return
    settings["walkforward_purge_gap"] = DEFAULT_PURGE_GAP
    settings["walkforward_embargo_pct"] = DEFAULT_EMBARGO_PCT
