"""App-level controls remain vetoes. Only temporary SQLite files and test keys."""

from __future__ import annotations
import sqlite3
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import pytest
from forven.exchange.pool_live import profile, controls
from forven.portfolio.ledger import Conflict
from tests.pool_pilot import Pilot


@pytest.fixture
def example(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Pilot, Path]:
    for key, value in {
        "FORVEN_EXECUTION_MODE": "live",
        "FORVEN_POOL_NETWORK": "testnet",
        "FORVEN_API_KEY": "isolated-api",
        "FORVEN_OPERATOR_KEY": "isolated-operator",
        "FORVEN_ALLOCATION_MODE": "pool",
    }.items():
        monkeypatch.setenv(key, value)
    p = tmp_path / "profile.sqlite"
    with sqlite3.connect(p) as c:
        c.executescript(
            "CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT);CREATE TABLE trades(status TEXT,execution_type TEXT);"
        )
        c.executemany(
            "INSERT INTO kv VALUES(?,?)",
            [
                (k, json.dumps(v))
                for k, v in {
                    "system_state": {"paused": False},
                    "forven:settings": {},
                    "daemon_state": {"recovery_active": False},
                    "risk_state": {"kill_switch_active": False},
                }.items()
            ],
        )
    return Pilot(), p


def change(p: Path, k: str, v: Any) -> None:
    with sqlite3.connect(p) as c:
        c.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v)))


def test_profile_no_write_and_confirmation_required(example: tuple) -> None:
    l, p = example
    original = p.read_bytes()
    r = profile.observe(p, l.approved, l.session.id, l.now)
    assert r.confirmed and not r.blockers and r.action == "running"
    assert original == p.read_bytes()
    before = l.runner.once()
    controls.checkpoint(l.session, before.cut)
    l.tick(61000)
    after = l.runner.once()
    with pytest.raises(Conflict, match="pilot_subject_changed"):
        controls.execute(l.session, l.command("arm", confirmation=None), after.cut)


@pytest.mark.parametrize(
    "k,v,expected",
    [
        ("system_state", {"paused": True}, "system_paused"),
        ("risk_state", {"daily_loss_halt": True}, "daily_halt"),
        ("risk_state", {"kill_switch_active": True}, "kill_switch"),
        ("daemon_state", {"recovery_requires_operator": True}, "recovery_pending"),
        ("forven:settings", {"max_risk_per_trade_pct": 0.5}, "tighter_risk_settings"),
        ("forven:settings", {"max_daily_loss_pct": 2}, "tighter_risk_settings"),
        ("forven:settings", {"max_drawdown_pct": 4}, "tighter_risk_settings"),
        ("forven:settings", {"paper_test_mode_enabled": True}, "simulated_inputs"),
        (
            "forven:live:asset_ceilings",
            {"example": {"asset": "BTC", "ceiling_usd": 100}},
            "position_ceiling",
        ),
        (
            "forven:live:asset_ceilings",
            {"example": {"asset": "ETH", "ceiling_usd": 100000}},
            "position_ceiling",
        ),
    ],
)
def test_controls(example: tuple, k: str, v: dict, expected: str) -> None:
    l, p = example
    change(p, k, v)
    r = profile.observe(p, l.approved, l.session.id, l.now)
    assert not r.confirmed and expected in r.blockers


@pytest.mark.parametrize(
    "key,value",
    [
        ("FORVEN_ALLOCATION_MODE", "slots"),
        ("FORVEN_EXECUTION_MODE", "paper"),
        ("FORVEN_POOL_NETWORK", "mainnet"),
        ("FORVEN_OPERATOR_KEY", "isolated-api"),
        ("FORVEN_API_KEY", ""),
        ("FORVEN_HL_API_SECRET", "fake-secret"),
        ("FORVEN_ENV", "beta"),
    ],
)
def test_wrong_deployment(
    example: tuple, key: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    l, p = example
    monkeypatch.setenv(key, value)
    assert not profile.observe(p, l.approved, l.session.id, l.now).confirmed
    if key == "FORVEN_ENV":
        with pytest.raises(Conflict):
            l.boot()


def test_missing_db_or_corrupt_flags(example: tuple) -> None:
    l, p = example
    change(p, "risk_state", {"kill_switch_active": "false"})
    with pytest.raises(Conflict):
        profile.observe(p, l.approved, l.session.id, l.now)
    fn = p.with_suffix(".missing")
    with pytest.raises(OSError):
        profile.observe(fn, l.approved, l.session.id, l.now)
    assert not fn.exists()


def test_linked_control_database_is_rejected(example: tuple) -> None:
    l, p = example
    link = p.with_suffix(".link")
    try:
        link.symlink_to(p)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("Windows did not grant symbolic link creation privilege")
    with pytest.raises(Conflict, match="unverified_control_database"):
        profile.observe(link, l.approved, l.session.id, l.now)


def test_old_live_record_holds(example: tuple) -> None:
    l, p = example
    with sqlite3.connect(p) as c:
        c.execute("INSERT INTO trades VALUES('OPEN','live')")
    assert (
        "legacy_trade_present"
        in profile.observe(p, l.approved, l.session.id, l.now).blockers
    )


def test_mainnet_expiry_never_rearmed(
    example: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.pool_private import Lab

    l = Lab("mainnet")
    p = example[1]
    monkeypatch.setenv("FORVEN_POOL_NETWORK", "mainnet")
    change(p, "forven:settings", {"mainnet_arming_expiry_hours": 1})
    change(
        p,
        "forven:mainnet:armed_since",
        datetime.fromtimestamp(l.now / 1000 - 30, tz=timezone.utc).isoformat(),
    )
    assert not profile.observe(p, l.approved, l.session.id, l.now).confirmed
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "1")
    r = profile.observe(p, l.approved, l.session.id, l.now)
    assert r.confirmed and r.entries_until_ms == l.now + 3570000
    assert not profile.observe(
        p, l.approved, l.session.id, r.entries_until_ms
    ).confirmed


@pytest.mark.parametrize(
    "setting,field,percent",
    [
        ("live_max_total_open_risk_pct", "open_risk", "0.5"),
        ("live_max_asset_exposure_pct", "asset_notional", "40"),
        ("live_max_group_exposure_pct", "gross_notional", "170"),
        ("live_max_effective_exposure_pct", "gross_notional", "110"),
        ("live_hard_max_per_trade_risk_pct", "initial", "0.5"),
        ("live_hard_max_order_notional_pct", "order_notional", "20"),
        ("live_max_book_margin_pct", "margin", "50"),
    ],
)
def test_inherited_hard_ceilings(
    example: tuple, setting: str, field: str, percent: str
) -> None:
    from decimal import Decimal
    from forven.portfolio.pool_models import Limits
    from forven.portfolio.models import identity

    l, p = example
    change(p, "forven:settings", {setting: percent})
    r = profile.observe(p, l.approved, l.session.id, l.now)
    assert not r.confirmed and "tighter_risk_settings" in r.blockers
    lowered = Limits.model_validate(
        {**l.m.limits.model_dump(), field: Decimal(percent) / 100}
    )
    assert identity(lowered) != identity(l.m.limits)
    assert profile._budget({setting: percent}, lowered)[1]
    assert Limits.model_validate_json(lowered.model_dump_json()) == lowered
    change(p, "forven:settings", {setting: 0})
    assert not profile.observe(p, l.approved, l.session.id, l.now).confirmed
    for invalid in (None, -1, True, "NaN"):
        change(p, "forven:settings", {setting: invalid})
        with pytest.raises(ValueError):
            profile.observe(p, l.approved, l.session.id, l.now)


def test_corrupt_open_trade_cannot_disappear_from_inventory(example: tuple) -> None:
    l, p = example
    with sqlite3.connect(p) as db:
        db.execute("INSERT INTO trades VALUES(NULL,NULL)")
    assert (
        "legacy_trade_present"
        in profile.observe(p, l.approved, l.session.id, l.now).blockers
    )
