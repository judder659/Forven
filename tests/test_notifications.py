from forven.db import get_db, init_db
from forven.notifications import (
    acknowledge_notification,
    acknowledge_notifications,
    create_notification_repair_task,
    emit_notification,
    get_notification_preferences,
    get_notification_stats,
    list_notification_deliveries,
    list_notifications,
    list_notifications_grouped,
    list_notifications_grouped_page,
    resend_notification,
    send_test_notification,
    update_notification_preferences,
)


import pytest


@pytest.fixture(autouse=True)
def _discord_token_configured(monkeypatch):
    """These tests exercise the Discord DELIVERY machinery (mocked send_sync,
    failure recording, resend). DELIVERY-SOFT-1 downgrades unconfigured
    installs to app_only BEFORE delivery, so simulate a configured token here
    to keep the delivery paths reachable."""
    import forven.notifications as notifications

    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    notifications._DISCORD_CONFIGURED_CACHE = None
    yield
    notifications._DISCORD_CONFIGURED_CACHE = None


def test_agent_completion_stores_without_discord(monkeypatch):
    init_db()
    sent = []
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: sent.append((args, kwargs)) or True)

    item = emit_notification(
        "agent_task_completed",
        source="agent:strategy-developer",
        title="Strategy Developer: finished review",
        summary="Generated three candidate fixes",
        metadata={"task_id": "T01001", "agent_id": "strategy-developer"},
    )

    assert item["status"] == "stored"
    assert sent == []


def test_trade_alert_delivers_and_records_delivery(monkeypatch):
    init_db()
    sent = []

    def fake_send(channel_name: str, message: str, channel_id=None):
        sent.append((channel_name, message, channel_id))
        return True

    monkeypatch.setattr("forven.bot.send_sync", fake_send)

    item = emit_notification(
        "trade_opened",
        source="scanner",
        title="Paper trade opened",
        summary="LONG SOL @ $88.43",
        metadata={"trade_id": "E0212", "asset": "SOL", "side": "LONG", "price": "$88.43", "execution_type": "paper"},
    )

    assert item["status"] == "delivered"
    assert sent
    assert sent[0][0] == "paper-trades"

    with get_db() as conn:
        row = conn.execute(
            "SELECT status, channel_name FROM notification_deliveries WHERE notification_id = ?",
            (item["id"],),
        ).fetchone()
    assert row["status"] == "delivered"
    assert row["channel_name"] == "paper-trades"


def test_duplicate_system_alert_is_suppressed(monkeypatch):
    init_db()
    sent = []
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: sent.append((args, kwargs)) or True)

    first = emit_notification(
        "system_degraded",
        source="daemon",
        title="Scanner execution stale",
        summary="Last execution scan 31m ago",
        dedupe_key="runtime:scanner-stale",
    )
    second = emit_notification(
        "system_degraded",
        source="daemon",
        title="Scanner execution stale",
        summary="Last execution scan 32m ago",
        dedupe_key="runtime:scanner-stale",
    )

    assert first["status"] == "delivered"
    assert second["status"] == "suppressed"
    assert len(sent) == 1


def test_critical_not_deduped_against_lower_severity_with_same_key(monkeypatch):
    """B-33: a recent warning row sharing a dedupe key must never suppress a
    CRITICAL — cross-severity collisions silently muted health_critical."""
    init_db()
    sent = []
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: sent.append((args, kwargs)) or True)

    warning = emit_notification(
        "health_warning",
        severity="warn",
        source="health_monitor",
        title="WARNING: scheduler",
        summary="slow",
        dedupe_key="health_scheduler",
    )
    critical = emit_notification(
        "health_critical",
        severity="critical",
        source="health_monitor",
        title="CRITICAL: scheduler",
        summary="dead",
        dedupe_key="health_scheduler",
    )

    assert warning["status"] == "delivered"
    assert critical["status"] == "delivered"  # NOT suppressed by the warning
    assert len(sent) == 2


def test_critical_duplicate_still_suppressed(monkeypatch):
    """Regression guard: critical-vs-critical dedupe still works."""
    init_db()
    sent = []
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: sent.append((args, kwargs)) or True)

    first = emit_notification(
        "health_critical",
        severity="critical",
        source="health_monitor",
        title="CRITICAL: scheduler",
        summary="dead",
        dedupe_key="health_scheduler",
    )
    second = emit_notification(
        "health_critical",
        severity="critical",
        source="health_monitor",
        title="CRITICAL: scheduler",
        summary="still dead",
        dedupe_key="health_scheduler",
    )

    assert first["status"] == "delivered"
    assert second["status"] == "suppressed"
    assert len(sent) == 1


def test_failed_delivery_does_not_block_reemission(monkeypatch):
    """B-33: a 'failed' row must not count as a duplicate — otherwise one
    Discord outage mutes the alert for the whole cooldown window."""
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: False)
    first = emit_notification(
        "system_degraded",
        source="daemon",
        title="Scanner execution stale",
        summary="Last execution scan 31m ago",
        dedupe_key="runtime:scanner-stale",
    )
    assert first["status"] == "failed"

    sent = []
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: sent.append((args, kwargs)) or True)
    second = emit_notification(
        "system_degraded",
        source="daemon",
        title="Scanner execution stale",
        summary="Last execution scan 32m ago",
        dedupe_key="runtime:scanner-stale",
    )
    assert second["status"] == "delivered"
    assert len(sent) == 1


def test_digest_uses_thread_delivery(monkeypatch):
    init_db()
    delivered = []

    def fake_thread(channel_name: str, title: str, message: str, channel_id=None):
        delivered.append((channel_name, title, message, channel_id))
        return True

    monkeypatch.setattr("forven.bot.send_thread_sync", fake_thread)

    item = emit_notification(
        "digest_daily",
        source="daily_learning",
        title="Daily Briefing - 2026-03-05",
        summary="Daily learning digest",
        body="Key lessons and system review.",
    )

    assert item["status"] == "delivered"
    assert delivered
    assert delivered[0][0] == "morning-brief"


def test_digest_thread_fallback_records_attempts_and_final_delivery(monkeypatch):
    init_db()
    immediate_deliveries = []

    def fake_thread(channel_name: str, title: str, message: str, channel_id=None):
        raise RuntimeError("thread create failed")

    def fake_send(channel_name: str, message: str, channel_id=None):
        immediate_deliveries.append((channel_name, message, channel_id))
        return True

    monkeypatch.setattr("forven.bot.send_thread_sync", fake_thread)
    monkeypatch.setattr("forven.bot.send_sync", fake_send)

    item = emit_notification(
        "digest_daily",
        source="daily_learning",
        title="Daily Briefing - 2026-03-05",
        summary="Daily learning digest",
        body="Key lessons and system review.",
    )

    assert item["status"] == "delivered"
    assert immediate_deliveries

    deliveries = list_notification_deliveries(item["id"])
    assert len(deliveries) == 2
    assert deliveries[0]["target"] == "discord_fallback"
    assert deliveries[0]["delivery_mode"] == "discord_immediate"
    assert deliveries[0]["status"] == "delivered"
    assert "thread create failed" in str(deliveries[0]["detail"] or "")
    assert deliveries[1]["target"] == "discord_thread"
    assert deliveries[1]["delivery_mode"] == "discord_thread"
    assert deliveries[1]["status"] == "failed"


def test_digest_thread_delivery_marks_failed_when_all_attempts_fail(monkeypatch):
    init_db()

    monkeypatch.setattr("forven.bot.send_thread_sync", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("thread create failed")))
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("fallback send failed")))

    item = emit_notification(
        "digest_daily",
        source="daily_learning",
        title="Daily Briefing - 2026-03-05",
        summary="Daily learning digest",
        body="Key lessons and system review.",
    )

    assert item["status"] == "failed"
    assert "thread create failed" in str(item["delivery_error"] or "")
    assert "fallback send failed" in str(item["delivery_error"] or "")
    deliveries = list_notification_deliveries(item["id"])
    assert len(deliveries) == 2
    assert all(delivery["status"] == "failed" for delivery in deliveries)


def test_preferences_and_acknowledge_flow(monkeypatch):
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)

    prefs = get_notification_preferences()
    assert prefs["agent_completion_to_discord"] is False

    updated = update_notification_preferences({"agent_completion_to_discord": True, "response_channels": ["chat"]})
    assert updated["agent_completion_to_discord"] is True
    assert updated["response_channels"] == ["chat"]

    item = emit_notification(
        "agent_task_completed",
        source="agent:quant-researcher",
        title="Quant Researcher: research complete",
        summary="Three signals shortlisted",
        metadata={"task_id": "T01002"},
    )
    acknowledged = acknowledge_notification(item["id"])
    assert acknowledged["status"] == "acknowledged"

    items = list_notifications(limit=5)
    assert items
    stats = get_notification_stats()
    assert stats["recent_total"] >= 1


def test_bulk_acknowledge_flow(monkeypatch):
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)

    first = emit_notification(
        "agent_task_completed",
        source="agent:quant-researcher",
        title="Quant Researcher: research complete",
        summary="Three signals shortlisted",
    )
    second = emit_notification(
        "system_degraded",
        source="daemon",
        title="Scanner execution stale",
        summary="Last execution scan 31m ago",
    )

    acknowledged = acknowledge_notifications([first["id"], second["id"], first["id"]])
    assert len(acknowledged) == 2
    assert all(item["status"] == "acknowledged" for item in acknowledged)


def test_list_notifications_supports_event_type_before_id_and_group_key(monkeypatch):
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)

    first = emit_notification(
        "trade_opened",
        source="scanner",
        title="Paper trade opened",
        summary="LONG SOL @ $88.43",
        dedupe_key="trade:sol",
    )
    second = emit_notification(
        "system_degraded",
        source="daemon",
        severity="warn",
        title="Scanner execution stale",
        summary="Last execution scan 31m ago",
        dedupe_key="runtime:scanner-stale",
    )
    third = emit_notification(
        "trade_opened",
        source="scanner",
        title="Paper trade opened again",
        summary="LONG ETH @ $4120.00",
        dedupe_key="trade:eth",
    )

    trade_items = list_notifications(limit=10, event_type="trade_opened")
    assert [item["id"] for item in trade_items] == [third["id"], first["id"]]

    grouped_items = list_notifications(limit=10, group_key="trade:sol")
    assert [item["id"] for item in grouped_items] == [first["id"]]
    assert grouped_items[0]["group_key"] == "trade:sol"

    older_items = list_notifications(limit=10, before_id=third["id"])
    assert [item["id"] for item in older_items] == [second["id"], first["id"]]


def test_list_notifications_grouped_returns_issue_centric_counts_and_latest_item(monkeypatch):
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)

    older_trade = emit_notification(
        "system_degraded",
        source="daemon",
        severity="info",
        title="Scanner execution stale",
        summary="LONG SOL @ $88.43",
        dedupe_key="runtime:scanner-stale",
    )
    latest_trade = emit_notification(
        "system_degraded",
        source="daemon",
        severity="fail",
        title="Scanner execution stale",
        summary="Scanner still behind.",
        dedupe_key="runtime:scanner-stale",
    )
    critical_system = emit_notification(
        "system_degraded",
        source="queue-worker",
        severity="critical",
        title="Queue worker stalled",
        summary="Scanner and queue workers are stalled.",
        dedupe_key="runtime:queue-stalled",
    )
    acknowledge_notification(older_trade["id"])

    groups = list_notifications_grouped(limit=10)

    assert len(groups) == 2
    assert [group["group_key"] for group in groups] == [
        critical_system["group_key"],
        latest_trade["group_key"],
    ]

    trade_group = next(group for group in groups if group["group_key"] == "runtime:scanner-stale")
    assert trade_group["count"] == 2
    assert trade_group["unacknowledged_count"] == 1
    assert trade_group["highest_severity"] == "fail"
    assert trade_group["latest_item"]["id"] == latest_trade["id"]


def test_list_notifications_grouped_page_returns_cursor_metadata(monkeypatch):
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)

    warn_group = emit_notification(
        "system_degraded",
        source="daemon",
        severity="warn",
        title="Scanner execution stale",
        summary="Execution scanner is slipping.",
        dedupe_key="runtime:scanner-stale",
    )
    critical_group = emit_notification(
        "system_degraded",
        source="queue-worker",
        severity="critical",
        title="Queue worker stalled",
        summary="Queue workers are stalled.",
        dedupe_key="runtime:queue-stalled",
    )
    fail_group = emit_notification(
        "trade_failed",
        source="scanner",
        severity="fail",
        title="Trade submission failed",
        summary="Order rejected by venue.",
        dedupe_key="trade:submission-failed",
    )

    first_page = list_notifications_grouped_page(limit=1)

    assert [group["group_key"] for group in first_page["groups"]] == [critical_group["group_key"]]
    assert first_page["pagination"]["has_more"] is True
    assert isinstance(first_page["pagination"]["next_cursor"], str)

    second_page = list_notifications_grouped_page(limit=1, cursor=first_page["pagination"]["next_cursor"])

    assert [group["group_key"] for group in second_page["groups"]] == [fail_group["group_key"]]
    assert second_page["pagination"]["has_more"] is True
    assert isinstance(second_page["pagination"]["next_cursor"], str)

    third_page = list_notifications_grouped_page(limit=1, cursor=second_page["pagination"]["next_cursor"])

    assert [group["group_key"] for group in third_page["groups"]] == [warn_group["group_key"]]
    assert third_page["pagination"]["has_more"] is False
    assert third_page["pagination"]["next_cursor"] is None


def test_delivery_history_and_resend_flow(monkeypatch):
    init_db()
    sent = []

    def fake_send(channel_name: str, message: str, channel_id=None):
        sent.append((channel_name, message, channel_id))
        return True

    monkeypatch.setattr("forven.bot.send_sync", fake_send)

    original = emit_notification(
        "system_degraded",
        source="daemon",
        title="Scanner execution stale",
        summary="Last execution scan 41m ago",
        metadata={"scanner": "execution"},
    )
    deliveries = list_notification_deliveries(original["id"])
    assert len(deliveries) == 1
    assert deliveries[0]["status"] == "delivered"

    replay = resend_notification(original["id"])
    assert replay["id"] != original["id"]
    assert replay["status"] == "delivered"
    assert replay["metadata"]["resent_from_notification_id"] == original["id"]
    assert replay["metadata"]["manual_retry"] is True
    assert len(sent) == 2


def test_send_test_notification_records_delivery(monkeypatch):
    init_db()
    sent = []

    def fake_send(channel_name: str, message: str, channel_id=None):
        sent.append((channel_name, message, channel_id))
        return True

    monkeypatch.setattr("forven.bot.send_sync", fake_send)

    item = send_test_notification()
    assert item["event_type"] == "system_degraded"
    assert item["status"] == "delivered"
    assert item["metadata"]["test_notification"] is True
    assert sent[0][0] == "ops"


def test_create_notification_repair_task_creates_and_dedupes(monkeypatch):
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO agents (id, name, role, model, enabled, visibility, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, 'visible', datetime('now'), datetime('now'))
            """,
            ("full-stack-engineer", "Full-Stack Engineer", "Fix runtime and UI issues", "openai"),
        )

    item = emit_notification(
        "system_degraded",
        source="daemon",
        title="Scanner execution stale",
        summary="Execution scanner has not completed recently.",
    )

    first = create_notification_repair_task(item["id"])
    second = create_notification_repair_task(item["id"])

    assert first["created"] is True
    assert first["task"]["agent_id"] == "full-stack-engineer"
    assert first["task"]["status"] == "pending"
    assert second["created"] is False
    assert second["task"]["display_id"] == first["task"]["display_id"]

    listed = list_notifications(limit=5)
    assert listed[0]["repair_task"]["display_id"] == first["task"]["display_id"]


def test_non_actionable_notification_cannot_create_repair_task(monkeypatch):
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)

    item = emit_notification(
        "daemon_online",
        source="daemon",
        severity="info",
        title="Forven daemon online",
        summary="Daemon startup complete.",
    )

    try:
        create_notification_repair_task(item["id"])
    except ValueError as exc:
        assert "not actionable" in str(exc)
    else:
        raise AssertionError("Expected non-actionable notification to reject repair task creation")


# ------------------------------------------------------ notification catalog
# Routing is keyed by the notification catalog (forven/notification_catalog.py):
# every event belongs to one category, and each category's switches decide its
# pop-up and Discord delivery.


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def test_emit_normalizes_severity_aliases(monkeypatch):
    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)

    item = emit_notification(
        "execution_quality",
        severity="warning",
        source="watchdog",
        title="Execution skew over cost budget: S1 (live)",
        metadata={"bucket": "live"},
    )

    # Stored as 'warn', so the inbox, the badge and the severity rank see it.
    assert item["severity"] == "warn"
    assert item["category"] == "system_warning"
    with get_db() as conn:
        raw = conn.execute("SELECT severity FROM notifications WHERE id = ?", (item["id"],)).fetchone()
    assert raw["severity"] == "warn"


def test_legacy_warning_rows_read_back_as_warn_and_count_as_actionable():
    from forven.notifications import get_actionable_notification_summary

    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO notifications (event_type, severity, source, title, status, delivery_mode, metadata, created_at) "
            "VALUES ('propr_mirror_failure', 'warning', 'propr_mirror', 'legacy row', 'stored', 'app_only', '{}', ?)",
            (_utc_now_iso(),),
        )
    items = list_notifications(limit=5, severity="warn")
    assert [item["title"] for item in items] == ["legacy row"]
    assert items[0]["severity"] == "warn"
    summary = get_actionable_notification_summary()
    assert summary["count"] == 1


def test_actionable_summary_is_not_starved_by_routine_traffic(monkeypatch):
    """Regression: the Diagnostics badge counted actionable rows among the
    newest 50 notifications, so ~250 routine info rows a day pushed real
    issues out of its window and the number drifted at random."""
    from forven.notifications import get_actionable_notification_summary

    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)

    issue = emit_notification(
        "health_critical",
        severity="critical",
        source="health_monitor",
        title="CRITICAL: scanner_execution",
    )
    for index in range(60):
        emit_notification(
            "agent_task_completed",
            source="agent:strategy-developer",
            title=f"finished review {index}",
            metadata={"task_id": f"T{index:05d}"},
        )

    summary = get_actionable_notification_summary()
    assert summary["notification_ids"] == [int(issue["id"])]
    assert summary["danger_ids"] == [int(issue["id"])]
    assert summary["highest_severity"] == "critical"
    # The inbox query is the same predicate: the newest actionable rows, not the
    # actionable subset of the newest rows.
    inbox = list_notifications(limit=50, actionable=True)
    assert [int(item["id"]) for item in inbox] == [int(issue["id"])]


def test_actionable_summary_ignores_issues_outside_the_window():
    from forven.notifications import get_actionable_notification_summary

    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO notifications (event_type, severity, source, title, status, delivery_mode, metadata, created_at) "
            "VALUES ('system_degraded', 'warn', 'daemon', 'old issue', 'stored', 'app_only', '{}', '2020-01-01T00:00:00+00:00')"
        )
    assert get_actionable_notification_summary()["count"] == 0


def test_sql_and_python_actionable_filters_agree(monkeypatch):
    from forven.notifications import filter_actionable_notifications

    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)
    samples = [
        ("health_recovery", "info"),
        ("health_warning", "warn"),
        ("trade_failed", "info"),
        ("bug_report", "fail"),
        ("agent_task_completed", "info"),
        ("execution_quality", "warning"),
        ("risk_critical", "critical"),
    ]
    for index, (event_type, severity) in enumerate(samples):
        emit_notification(event_type, severity=severity, source="test", title=f"sample {index}")
    oldest_actionable = list_notifications(limit=50, actionable=True)[-1]
    acknowledge_notification(int(oldest_actionable["id"]))

    everything = list_notifications(limit=50)
    python_ids = [item["id"] for item in filter_actionable_notifications(everything)]
    sql_ids = [item["id"] for item in list_notifications(limit=50, actionable=True)]
    assert sql_ids == python_ids
    assert len(sql_ids) == 3  # health_warning, trade_failed, risk_critical (bug_report never counts)


def test_agent_bug_reports_stay_out_of_the_inbox_and_old_issues_age_out(monkeypatch):
    """Agents file dozens of unverified [BUG] reports a day at fail/critical; they
    belong in the Log, not in what needs the operator. An issue nobody acted on
    for a week leaves the inbox, as it already left the badge."""
    from forven.notifications import get_actionable_notification_summary

    init_db()
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: True)
    emit_notification("bug_report", severity="critical", source="brain", title="[BUG] something")
    real = emit_notification("health_critical", severity="critical", source="health_monitor", title="CRITICAL: x")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO notifications (event_type, severity, source, title, status, delivery_mode, metadata, created_at) "
            "VALUES ('system_degraded', 'warn', 'daemon', 'old issue', 'stored', 'app_only', '{}', '2020-01-01T00:00:00+00:00')"
        )
    assert [int(n["id"]) for n in list_notifications(limit=50, actionable=True)] == [int(real["id"])]
    assert get_actionable_notification_summary()["notification_ids"] == [int(real["id"])]
    assert len(list_notifications(limit=50)) == 3  # all still in the Log


def test_paper_trades_use_their_own_discord_switch(monkeypatch):
    init_db()
    sent = []
    monkeypatch.setattr(
        "forven.bot.send_sync", lambda channel, message, channel_id=None: sent.append(channel) or True
    )
    update_notification_preferences({"paper_trade_opened_to_discord": False})

    paper = emit_notification(
        "trade_opened",
        source="scanner",
        title="PAPER signal S1",
        metadata={"trade_id": "E1", "execution_type": "paper"},
    )
    live = emit_notification(
        "trade_opened",
        source="scanner",
        title="LIVE signal S2",
        metadata={"trade_id": "E2", "execution_type": "live"},
    )

    assert paper["status"] == "stored"
    assert paper["category"] == "paper_trade_opened"
    assert live["status"] == "delivered"
    assert live["category"] == "live_trade_opened"
    assert sent == ["autopilot"]


def test_silenced_trade_entries_stay_silenced_for_paper_after_the_split():
    # An operator who switched trade entries off before paper got its own switch
    # must not start receiving paper entries after the upgrade.
    from forven.db import kv_set

    init_db()
    kv_set("forven:notification_preferences", {"trade_opened_to_discord": False})
    prefs = get_notification_preferences()
    assert prefs["trade_opened_to_discord"] is False
    assert prefs["paper_trade_opened_to_discord"] is False
    assert prefs["paper_trade_closed_to_discord"] is True


def test_bug_reports_follow_their_discord_switch(monkeypatch):
    init_db()
    sent = []
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: sent.append(args) or True)
    update_notification_preferences({"bug_report_to_discord": False})

    item = emit_notification("bug_report", severity="fail", source="brain", title="[BUG] something broke")

    assert item["status"] == "stored"
    assert sent == []


def test_paper_only_warnings_stay_in_the_app(monkeypatch):
    init_db()
    sent = []
    monkeypatch.setattr("forven.bot.send_sync", lambda *args, **kwargs: sent.append(args) or True)

    paper = emit_notification(
        "execution_quality",
        severity="warning",
        source="watchdog",
        title="Execution skew over cost budget: S1 (paper)",
        metadata={"bucket": "paper"},
    )
    live = emit_notification(
        "execution_quality",
        severity="warning",
        source="watchdog",
        title="Execution skew over cost budget: S2 (live)",
        metadata={"bucket": "live"},
    )

    assert paper["delivery_mode"] == "app_only"
    assert live["status"] == "delivered"
    assert len(sent) == 1


def test_notification_test_reaches_discord_whatever_the_switches(monkeypatch):
    init_db()
    sent = []
    monkeypatch.setattr(
        "forven.bot.send_sync", lambda channel, message, channel_id=None: sent.append(channel) or True
    )
    update_notification_preferences({"system_degraded_to_discord": False, "trade_opened_to_discord": False})

    item = send_test_notification("notification_test")

    assert item["event_type"] == "notification_test"
    assert item["category"] == "test"
    assert item["status"] == "delivered"
    assert sent == ["alerts"]


def test_a_bot_fill_announced_by_two_api_workers_is_shown_once():
    """Each API worker runs its own bot monitor, so every fill is announced
    twice, up to 30 seconds apart. The key names the trade and its event:
    the second copy is dropped and other fills are not."""
    init_db()

    def announce(trade_id: str, event: str):
        return emit_notification(
            "bot_trade",
            source="bot_factory",
            title=f"Bot Momentum Scalper {event} LONG BTC/USDT",
            metadata={"bot_id": "B1", "trade_id": trade_id, "trade_event": event, "execution_type": "paper"},
            dedupe_key=f"bot_trade:{trade_id}:{event}",
        )

    first = announce("BT-1", "opened")
    second_worker = announce("BT-1", "opened")
    close = announce("BT-1", "closed")
    next_trade = announce("BT-2", "opened")

    assert first["status"] == "stored"
    assert second_worker["status"] == "suppressed"
    assert close["status"] == "stored"
    assert next_trade["status"] == "stored"


@pytest.mark.parametrize("level", ["critical", "warning"])
def test_health_recovery_clears_only_its_incident_and_allows_a_relapse(
    monkeypatch: pytest.MonkeyPatch, level: str,
) -> None:
    from forven.notifications import (
        filter_actionable_notifications, get_actionable_notification_summary, get_notification,
    )

    init_db()
    monkeypatch.setattr("forven.notifications._discord_configured", lambda: False)

    def health(component: str, kind: str) -> dict:
        return emit_notification(
            f"health_{kind}", source="health_monitor", severity="info" if kind == "recovery" else kind,
            title=component, dedupe_key=f"health_{component}:{kind}",
        )

    other = health("data_collector", "critical")
    old = health("data_freshness", level)
    recovered = health("data_freshness", "recovery")
    assert get_notification(old["id"])["recovered_at"] == recovered["created_at"]
    assert get_notification(old["id"])["acknowledged_at"] is None
    assert [n["id"] for n in list_notifications(actionable=True, limit=1)] == [other["id"]]
    assert get_actionable_notification_summary()["notification_ids"] == [other["id"]]
    new = health("data_freshness", level)
    assert new["status"] != "suppressed"
    assert not get_notification(new["id"])["recovered_at"]
    assert [n["id"] for n in filter_actionable_notifications(list_notifications())] == [new["id"], other["id"]]
    assert get_actionable_notification_summary()["notification_ids"] == [new["id"], other["id"]]
    assert health("data_freshness", level)["status"] == "suppressed"
