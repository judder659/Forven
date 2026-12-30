"""Independent local alarm. No venue client, signing path, jobs or database writes."""

from __future__ import annotations
import argparse
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from forven.portfolio.book import kv, timestamp
from forven.portfolio.guards import open_rows
from forven.portfolio.protection import shared_stops
from forven.portfolio.sizing import decimal


def inspect(conn: sqlite3.Connection, now: int) -> list[str]:
    state = kv(conn, "daemon_state")
    sweep = kv(conn, "forven:live_netting:last_sweep")
    problems = []

    def fresh(value: object) -> bool:
        ts = timestamp(value)
        return ts is not None and 0 <= now - ts <= 45_000

    if not state.get("running"):
        problems.append("daemon offline")
    if not fresh(state.get("last_tick_ts")) or not fresh(
        state.get("last_mark_check_at")
    ):
        problems.append("mark monitoring stale")
    if state.get("recovery_requires_operator") or state.get(
        "recovery_discrepancy_count"
    ):
        problems.append("reconciliation requires review")
    if (
        not fresh(sweep.get("at"))
        or sweep.get("read_failed")
        or sweep.get("mismatched")
        or sweep.get("confirmed")
        or sweep.get("disaster_fired")
    ):
        problems.append("venue evidence stale or inconsistent")
    rows = open_rows(conn)
    carried = dict(conn.execute("SELECT coin,units FROM live_netting_carry"))
    if conn.execute("SELECT 1 FROM live_netting_carry_pending LIMIT 1").fetchone():
        problems.append("carry pending")
    account = state.get("exchange_account") or {}
    network = account.get("network")
    if (
        network != "mainnet"
        or account.get("degraded")
        or not account.get("exposure_verified")
    ):
        problems.append("mainnet account unverified")
    if not sweep.get("account") or network != sweep.get("network"):
        problems.append("venue scope missing")
    if not isinstance(sweep.get("positions"), dict):
        return [*problems, "venue positions missing"]
    held = {k for k, v in sweep["positions"].items() if decimal(v)}
    if held - {r["asset"] for r in rows}:
        problems.append("unmatched venue position")
    _, issues = shared_stops(
        conn,
        rows,
        sweep=sweep,
        network=network,
        fresh=fresh(sweep.get("at")),
        carry=carried,
    )
    for r in rows:
        sd = json.loads(r["signal_data"] or "{}")
        if (
            not sd.get("netting")
            or not sd.get("netting_account")
            or not r["fill_entry_price"]
            or not sd.get("stop_loss_price")
            or sd.get("pending_close_reconcile")
            or sd.get("pending_open_reconcile")
            or sd.get("fill_persistence_failed")
        ):
            problems.append(f"{r['asset']} unresolved leg")
        if not (state.get("last_prices") or {}).get(r["asset"]):
            problems.append(f"{r['asset']} mark missing")
    problems.extend(f"{k} {v}" for k, v in sorted(issues.items()))
    return problems


def sample(path: Path) -> list[str]:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        errors = inspect(conn, time.time_ns() // 1_000_000)
    finally:
        conn.close()
    try:
        with build_opener(ProxyHandler({})).open(
            "http://127.0.0.1:8003/api/health", timeout=2
        ) as reply:
            if reply.status != 200 or not isinstance(json.load(reply), dict):
                errors.append("API unhealthy")
    except Exception:
        errors.append("API unavailable")
    return errors


def desktop_alert(status: str, replace: str | None) -> str | None:
    """Replace only our own outstanding alert when coverage changes or recovers."""
    recovered = status == "coverage confirmed"
    body = status.replace("protection_unknown", "stop verification pending").replace(
        "position_mismatch", "position check pending"
    )
    command = [
        "notify-send", "--app-name=Forven", "--print-id",
        "--urgency", "normal" if recovered else "critical",
    ]
    if replace and replace.isdecimal() and int(replace) > 0:
        command.append("--replace-id=" + replace)
    if recovered:
        command.append("--expire-time=6000")
    command.extend(["Forven live protection", f"{time.strftime('%H:%M:%S')} · {body}"])
    result = subprocess.run(command, check=True, timeout=2, capture_output=True, text=True)
    new_id = (result.stdout or "").strip()
    return new_id if not recovered and new_id.isdecimal() and int(new_id) > 0 else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.once:
        problems = sample(args.database)
        print("; ".join(problems) if problems else "coverage confirmed", flush=True)
        return int(bool(problems))
    previous = None
    desktop_id = None
    transition = False
    last = 0.0
    while True:
        try:
            probe = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    __spec__.name,
                    str(args.database),
                    "--once",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            status = probe.stdout.strip() if probe.returncode in (0, 1) else ""
            status = status or "read-only coverage probe failed"
        except (OSError, subprocess.TimeoutExpired):
            status = "coverage probe timed out"
        now = time.monotonic()
        # Keep every observation in the journal. Give an in-progress fill
        # or stop replacement one sample to settle before paging the desktop.
        # A stale feed, unhealthy process, missing account or timeout alerts
        # immediately. Changing symptoms cannot restart the grace period.
        if (
            not transition and previous == "coverage confirmed"
            and all(part.endswith((" unresolved leg", " protection_unknown", " position_mismatch"))
                    for part in status.split("; "))
        ):
            print(status, flush=True)
            transition = True
            time.sleep(4)
            continue
        transition = False
        if status != previous or now - last >= 300:
            print(status, flush=True)
            if status != "coverage confirmed" or (previous and previous != status):
                try:
                    desktop_id = desktop_alert(status, desktop_id)
                except (OSError, subprocess.SubprocessError):
                    print(
                        "Desktop notification unavailable. See service journal.",
                        flush=True,
                    )
            previous = status
            last = now
        time.sleep(4)


if __name__ == "__main__":
    raise SystemExit(main())
