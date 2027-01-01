"""Exercise reminders with isolated settings, a fake clock and no venue or desktop calls."""

import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from forven import notifications, wallet_expiry as expiry
from forven.db import get_db, kv_set

MAIN = "0x" + "a" * 40
AGENT = "0x" + "b" * 40
OTHER = "0x" + "c" * 40
START = 1_800_000_000_000
DAY = 86_400_000


def configure(agent: str = AGENT, testnet: bool | None = False) -> None:
    kv_set("forven:settings", {
        "hyperliquid_wallet": MAIN, "hyperliquid_api_address": agent, "hyperliquid_testnet": testnet,
    })


@pytest.fixture
def watch(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    configure()
    ctx = SimpleNamespace(
        now=START, until=START + 31 * DAY, agent=AGENT, desktop=Mock(), path=forven_db.with_name("wallet-expiry.json"),
    )
    monkeypatch.setattr(expiry, "time", SimpleNamespace(time_ns=lambda: ctx.now * 1_000_000))
    monkeypatch.setattr(expiry, "subprocess", SimpleNamespace(run=ctx.desktop))
    monkeypatch.setattr(notifications, "_discord_configured", lambda: False)

    def response(*args: object, **kwargs: object) -> BytesIO:
        return BytesIO(json.dumps([
            {"address": "0x" + "d" * 40, "validUntil": START},
            {"address": ctx.agent.upper(), "validUntil": ctx.until},
        ]).encode())

    ctx.lookup = Mock(side_effect=response)
    monkeypatch.setattr(expiry.urllib.request, "urlopen", ctx.lookup)
    return ctx


def test_thresholds_persist_across_checks_and_share_lookup(watch: SimpleNamespace) -> None:
    assert "approval ends" in expiry.check_wallet_expiry()
    watch.desktop.assert_not_called()
    for days, label in [(30, "30 days"), (7, "7 days"), (1, "24 hours"), (0, "no longer approved")]:
        watch.now = watch.until - days * DAY
        for desktop in (True, False, False, True):
            assert label in expiry.check_wallet_expiry(desktop=desktop)
    assert watch.lookup.call_count == 5
    assert watch.desktop.call_count == 4
    assert watch.desktop.call_args.args[0][3] == "critical"
    with get_db() as conn:
        events = conn.execute("SELECT severity, summary, status FROM notifications WHERE source='wallet_expiry'").fetchall()
    assert [r["severity"] for r in events] == ["warn", "warn", "critical", "critical"]
    assert all(r["status"] == "stored" and "Settings" in r["summary"] for r in events)
    assert expiry._local_time(watch.until) in events[0]["summary"]
    for value in (watch.path.read_text(), str(watch.desktop.call_args_list), str([tuple(r) for r in events])):
        assert MAIN not in value and AGENT not in value
    req = watch.lookup.call_args.args[0]
    assert req.full_url == "https://api.hyperliquid.xyz/info"
    assert json.loads(req.data) == {"type": "extraAgents", "user": MAIN}


def test_skipped_windows_rotation_and_renewal(watch: SimpleNamespace) -> None:
    watch.until = START + 2 * DAY
    assert "7 days" in expiry.check_wallet_expiry(desktop=True)
    assert watch.desktop.call_count == 1
    configure(OTHER)
    watch.agent = OTHER
    expiry.check_wallet_expiry(desktop=True)
    assert watch.desktop.call_count == 2
    watch.now += DAY
    watch.until += DAY
    expiry.check_wallet_expiry(desktop=True)
    assert watch.desktop.call_count == 3
    configure(OTHER, True)
    assert "testnet" in expiry.check_wallet_expiry(desktop=True)
    assert watch.lookup.call_args.args[0].full_url == "https://api.hyperliquid-testnet.xyz/info"


def test_cached_expiry_and_unknown_during_outage(watch: SimpleNamespace) -> None:
    expiry.check_wallet_expiry(desktop=True)
    watch.lookup.side_effect = TimeoutError
    watch.now += DAY
    assert "30 days" in expiry.check_wallet_expiry(desktop=True)
    watch.now = watch.until
    assert "Check your" in expiry.check_wallet_expiry(desktop=True)
    assert watch.desktop.call_count == 2


@pytest.mark.parametrize("payload", [{}, [None], [{"address": AGENT, "validUntil": True}],
                                    [{"address": AGENT, "validUntil": 1790000000}]])
def test_invalid_responses_never_claim_revocation(watch: SimpleNamespace, payload: object) -> None:
    watch.lookup.side_effect = lambda *a, **k: BytesIO(json.dumps(payload).encode())
    assert "unavailable" in expiry.check_wallet_expiry(desktop=True)
    watch.desktop.assert_not_called()
    watch.now += DAY
    assert "Check your" in expiry.check_wallet_expiry(desktop=True)


def test_missing_approval_and_failed_delivery_retry(watch: SimpleNamespace) -> None:
    watch.lookup.side_effect = lambda *a, **k: BytesIO(b"[]")
    watch.desktop.side_effect = [OSError, None]
    with pytest.raises(OSError):
        expiry.check_wallet_expiry(desktop=True)
    for _ in range(2):
        assert "no longer approved" in expiry.check_wallet_expiry(desktop=True)
    assert watch.desktop.call_count == 2


def test_skip_incomplete_settings_and_recheck_before_sending(watch: SimpleNamespace) -> None:
    for agent, network in [(MAIN, False), ("", True), (AGENT, None)]:
        configure(agent, network)
        expiry.check_wallet_expiry(desktop=True)
    watch.lookup.assert_not_called()
    configure()

    def changed(*args: object, **kwargs: object) -> BytesIO:
        configure(OTHER)
        return BytesIO(b"[]")

    watch.lookup.side_effect = changed
    assert "changed" in expiry.check_wallet_expiry(desktop=True)
    watch.desktop.assert_not_called()


def test_app_retry_waits_without_delaying_desktop_or_escalation(
    watch: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch.until = START + DAY + 1
    send = Mock(side_effect=[{"status": "failed"}, {"status": "delivered"}])
    monkeypatch.setattr(notifications, "emit_notification", send)
    with pytest.raises(RuntimeError, match="delivery failed"):
        expiry.check_wallet_expiry()
    expiry.check_wallet_expiry()
    send.assert_called_once()
    expiry.check_wallet_expiry(desktop=True)
    watch.desktop.assert_called_once()
    watch.now += 2
    expiry.check_wallet_expiry()
    assert send.call_count == 2
    assert send.call_args.args[0] == "risk_critical"
