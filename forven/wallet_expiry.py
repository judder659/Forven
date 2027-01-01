"""Hyperliquid approval reminders. Read public addresses only, never sign or trade."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path

from filelock import FileLock

log = logging.getLogger(__name__)
_HOUR = 3_600_000
_DAY = 24 * _HOUR
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.I)


def _wallet(database: Path) -> tuple[str, str, bool] | None:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        row = conn.execute(
            """SELECT json_extract(value,'$.hyperliquid_wallet'),
                      json_extract(value,'$.hyperliquid_api_address'),
                      json_type(value,'$.hyperliquid_testnet')
               FROM kv WHERE key='forven:settings'"""
        ).fetchone()
    if not row or row[2] not in ("true", "false"):
        return None
    if not all(isinstance(v, str) and _ADDRESS.fullmatch(v.strip()) for v in row[:2]):
        return None
    main, agent = (v.strip().lower() for v in row[:2])
    return None if main == agent else (main, agent, row[2] == "true")


def _expiry(main: str, agent: str, testnet: bool) -> int | None:
    url = "https://api.hyperliquid-testnet.xyz/info" if testnet else "https://api.hyperliquid.xyz/info"
    request = urllib.request.Request(
        url, data=json.dumps({"type": "extraAgents", "user": main}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        agents = json.load(response)
    if not isinstance(agents, list) or any(
        not isinstance(item, dict) or not _ADDRESS.fullmatch(str(item.get("address"))) for item in agents
    ):
        raise ValueError("Invalid API wallet list")
    matches = [item for item in agents if item["address"].lower() == agent]
    if not matches:
        return None
    until = matches[0].get("validUntil")
    if len(matches) != 1 or type(until) is not int or not 10**12 <= until < 10**14:
        raise ValueError("Invalid API wallet expiry")
    return until


def _local_time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone().strftime("%d %b %Y at %H:%M %Z")


def _notice(state: dict, now: int, network: str) -> tuple[str, str, str] | None:
    until = state.get("until")
    wallet = f"Hyperliquid {network} API wallet"
    action = "Approve a new API wallet on Hyperliquid, then update Forven → Settings → Exchange."
    if state.get("missing") or (until and until <= now and "offline" not in state):
        return ("inactive", f"{wallet} is no longer approved",
                f"Automated entries and exits may fail. Check open positions on Hyperliquid. {action}")
    if until and until > now:
        for days, label in ((1, "24 hours"), (7, "7 days"), (30, "30 days")):
            if until - now <= days * _DAY:
                return (str(days), f"{wallet} expires within {label}",
                        f"Approval ends on {_local_time(until)}. {action}")
    if "offline" in state and (now - state["offline"] >= _DAY or (until and until <= now)):
        return ("unknown", f"Check your {wallet} approval",
                "Forven cannot verify the expiry. Check the API wallet directly on Hyperliquid.")
    return None


def _send(desktop: bool, key: str, title: str, summary: str, critical: bool) -> bool:
    if desktop:
        subprocess.run(
            ["notify-send", "--app-name=Forven", "--urgency", "critical" if critical else "normal",
             title, summary], check=True, timeout=5, capture_output=True,
        )
        return True
    from forven.notifications import emit_notification

    result = emit_notification(
        "risk_critical" if critical else "system_degraded",
        source="wallet_expiry", severity="critical" if critical else "warn",
        title=title, summary=summary, dedupe_key=key, channel_name="alerts",
    )
    return result["status"] in {"stored", "delivered", "new"}


def _save(path: Path, state: dict) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        json.dump(state, f)
    Path(f.name).replace(path)


def check_wallet_expiry(*, desktop: bool = False) -> str:
    """Share one hourly lookup across the health monitor and optional desktop timer."""
    from forven.config import FORVEN_DB

    wallet = _wallet(FORVEN_DB)
    if not wallet:
        return "No separate API wallet configured"
    scope = hashlib.sha256(repr(wallet).encode()).hexdigest()[:24]
    path = FORVEN_DB.with_name("wallet-expiry.json")
    with FileLock(str(path) + ".lock", timeout=12):
        try:
            state = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            state = {}
        if not isinstance(state, dict) or state.get("scope") != scope:
            state = {"scope": scope}
        now = time.time_ns() // 1_000_000
        age = now - state.get("checked", 0)
        if not 0 <= age < _HOUR:
            try:
                until = _expiry(*wallet)
            except (OSError, ValueError, HTTPException):
                # Retain the last verified deadline even during a venue outage.
                state.setdefault("offline", now)
                log.warning("Could not refresh Hyperliquid API wallet expiry")
            else:
                state.pop("offline", None)
                state["missing"] = until is None
                if until is not None:
                    state["until"] = until
            state["checked"] = now
            _save(path, state)
        if _wallet(FORVEN_DB) != wallet:
            return "Wallet changed during check"
        notice = _notice(state, now, "testnet" if wallet[2] else "mainnet")
        if not notice:
            if state.get("until"):
                return "API wallet approval ends on " + _local_time(state["until"])
            return "Approval check unavailable"
        stage, title, summary = notice
        key = f"wallet-expiry:{scope}:{state.get('until', 0)}:{stage}"
        channel = "desktop" if desktop else "app"
        if state.get(channel) != key:
            # A failed Discord attempt already made a local inbox row. Avoid
            # filling the inbox on every health poll while delivery is down.
            if not desktop and state.get("failed") == key and now < state["retry_at"]:
                return title
            if not _send(desktop, key, title, summary, stage in {"1", "inactive"}):
                state.update(failed=key, retry_at=now + 6 * _HOUR)
                _save(path, state)
                raise RuntimeError("Wallet expiry notification delivery failed")
            state[channel] = key
            _save(path, state)
        return title


if __name__ == "__main__":
    print(check_wallet_expiry(desktop=True))
