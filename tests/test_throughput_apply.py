"""Applying Wizard throughput cannot split the research budget from the scheduler."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from forven import api_core, scheduler
from forven.db import kv_get
from forven.routers import system
from forven.throughput_policy import THROUGHPUT_DEFAULTS, THROUGHPUT_PRESETS, effective_throughput_preset


def test_each_preset_commits_once_before_scheduler_refresh(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_core.put_settings_section("research", {"research_holdout": {"min_trades": 12}})
    original = api_core.kv_set_many
    commits: list[dict] = []
    refreshes: list[str] = []

    def commit(batch: dict) -> None:
        original(batch)
        commits.append(batch)

    monkeypatch.setattr(api_core, "kv_set_many", commit)
    monkeypatch.setattr(scheduler, "apply_runtime_scheduler_overrides", lambda: refreshes.append(
        effective_throughput_preset(kv_get("forven:settings")),
    ))
    for i, (name, bundle) in enumerate(THROUGHPUT_PRESETS.items(), 1):
        saved = system.put_settings_section("throughput", {"preset": name})
        assert len(commits) == len(refreshes) == i
        assert refreshes[-1] == name
        assert saved == commits[-1]["forven:settings"] == kv_get("forven:settings")
        assert api_core.get_settings()["throughput_preset_effective"] == name
        assert all(saved[key] == bundle[key] for key in THROUGHPUT_DEFAULTS)
        budget = "strategy_creation_daily_budget"
        assert saved["research_settings"][budget] == bundle[budget]
        assert saved["research_settings"]["research_holdout"]["min_trades"] == 12
        assert "preset" not in saved and "throughput_preset" not in saved
        assert "throughput.research_settings.strategy_creation_daily_budget" in {
            record["id"] for record in saved["audit_log"] if record["actor"] == "ui"
        }


@pytest.mark.parametrize("payload", [
    {}, {"preset": None}, {"preset": []}, {"preset": 1}, {"preset": "custom"}, {"preset": "bogus"},
    {"preset": "balanced", "allow_auto_live_promotion": True},
])
def test_unknown_pace_or_extra_keys_make_no_changes(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, payload: dict,
) -> None:
    monkeypatch.setattr(api_core, "kv_set_many", lambda *_: pytest.fail("unexpected save"))
    monkeypatch.setattr(scheduler, "apply_runtime_scheduler_overrides", lambda: pytest.fail("unexpected refresh"))
    with pytest.raises(HTTPException) as exc:
        system.put_settings_section("throughput", payload)
    assert exc.value.status_code == 422
    assert "preset" in str(exc.value.detail)


def test_write_failure_neither_changes_the_preset_nor_refreshes_runtime(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = api_core.put_settings_section("throughput", {"preset": "trickle"})

    def unavailable(*_: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(api_core, "kv_set_many", unavailable)
    monkeypatch.setattr(scheduler, "apply_runtime_scheduler_overrides", lambda: pytest.fail("unexpected refresh"))
    with pytest.raises(OSError, match="disk unavailable"):
        api_core.put_settings_section("throughput", {"preset": "max"})
    assert kv_get("forven:settings") == saved
