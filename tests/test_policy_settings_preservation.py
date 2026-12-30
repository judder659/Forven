"""Effective limits and migration inputs survive reads and unrelated settings writes."""

from __future__ import annotations

import pytest

from forven import api_core, policy, probation, readiness_checks
from forven.api_models import PipelineSettingsUpdateBody
from forven.db import kv_get, kv_set
from forven.exchange import hyperliquid, risk
from forven.routers.probation import read_probation_automation
from forven.routers.system import get_settings, put_pipeline_settings, put_settings_section

pytestmark = [pytest.mark.gate_plan_defaults, pytest.mark.dsr_gate_default]


@pytest.mark.parametrize("testnet", [True, False])
@pytest.mark.parametrize("operation", ["seed", "save_first"])
@pytest.mark.parametrize("modern", [True, False], ids=["modern_wins", "legacy"])
def test_raw_limits_survive_settings_read_saves_and_repeated_startup(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, testnet: bool, operation: str, modern: bool,
) -> None:
    monkeypatch.setattr(hyperliquid, "resolve_configured_testnet", lambda: testnet)
    saved = {"initial_capital": 10_000, "max_daily_loss": 50, "max_position_size_pct": .25}
    daily, per_trade = .5, .25
    if modern:
        daily, per_trade = .3, .2
        saved.update(max_daily_loss_pct=daily, max_risk_per_trade_pct=per_trade)
    kv_set("forven:settings", saved)

    def check() -> None:
        limits = risk._get_risk_limits()
        assert limits["daily_loss_limit"] == daily / 100
        assert limits["max_risk_per_trade"] == per_trade / 100
        ui = get_settings()
        assert ui["max_daily_loss_pct"] == daily
        assert ui["max_risk_per_trade_pct"] == per_trade
        assert ui["risk_effective"]["on_mainnet"] is (not testnet)
        assert {"max_daily_loss_pct", "max_risk_per_trade_pct"}.isdisjoint(ui["risk_effective"]["locked"])

    check()
    assert kv_get("forven:settings") == saved
    if operation == "save_first":
        put_settings_section("risk", {"cooldown_after_loss_hours": 4})
        check()
    for _ in range(2):
        api_core.seed_default_research_settings()
        check()
        put_settings_section("risk", {"cooldown_after_loss_hours": 3})
        check()
        stored = kv_get("forven:settings")
        assert stored["max_position_size_pct"] == .25 and stored["max_daily_loss"] == 50


def test_small_dollar_limit_is_never_rounded_to_zero(forven_db: object) -> None:
    kv_set("forven:settings", {"initial_capital": "1234567", "max_daily_loss": "0.01"})
    expected = risk._get_risk_limits()["daily_loss_limit"]
    assert 0 < expected < .000001
    api_core.seed_default_research_settings()
    assert risk._get_risk_limits()["daily_loss_limit"] == expected
    put_settings_section("risk", {"max_daily_loss": .02})
    assert risk._get_risk_limits()["daily_loss_limit"] == 2 * expected


@pytest.mark.parametrize("saved", [None, False, True], ids=["inherited", "off", "on"])
@pytest.mark.parametrize("migrated", [False, True])
def test_pre_startup_reads_and_sparse_patches_preserve_readiness_migration_inputs(
    forven_db: object, saved: bool | None, migrated: bool,
) -> None:
    key = readiness_checks.PIPELINE_STORAGE_KEY
    switch = "deflated_sharpe_gate_enabled"
    limits = {"min_deflated_sharpe": .95}
    if saved is not None:
        limits[switch] = saved
    kv_set(key, {"robustness_thresholds": limits})
    kv_set(probation.AUTOMATION_KV_KEY, {"auto_entry": False})
    if migrated:
        kv_set(readiness_checks.READINESS_CHECKS_MIGRATION_KEY, {"applied_at": "2026-10-02"})
    for _ in range(2):
        assert get_settings()["robustness_thresholds"][switch] is bool(saved)
        put_pipeline_settings(PipelineSettingsUpdateBody(updates={"gauntlet": {"min_trades": 30}}))
        assert kv_get(key)["robustness_thresholds"].get(switch) is saved
        api_core.update_pipeline_config({"quick_screen": {"min_trades": 21}})
        assert kv_get(key)["robustness_thresholds"].get(switch) is saved
    for _ in range(2):
        readiness_checks.apply_readiness_checks(kv_get, kv_set)
        effective = policy.load_pipeline_config()["robustness_thresholds"]
        assert effective[switch] is (bool(saved) if migrated else saved is not None)
        assert effective["min_deflated_sharpe"] == .95
        assert read_probation_automation()["auto_demote"] is False
    put_pipeline_settings(PipelineSettingsUpdateBody(updates={"robustness_thresholds": {switch: False}}))
    readiness_checks.apply_readiness_checks(kv_get, kv_set)
    assert kv_get(key)["robustness_thresholds"][switch] is False
