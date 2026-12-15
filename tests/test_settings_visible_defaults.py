"""What a first-run operator sees, and what survives a full section save."""

from __future__ import annotations

import pytest

from forven import api_core, settings_manifest
from forven.db import kv_get, kv_set
from tests.test_finish_manifest import _parse_manifest_entries


@pytest.mark.dsr_gate_default
@pytest.mark.gate_plan_defaults
def test_a_fresh_pipeline_and_regime_display_match_the_defaults_exactly(forven_db: object) -> None:
    shown = settings_manifest._flatten(api_core.get_settings())
    defaults = settings_manifest.generated_defaults()
    paths = {item["backend_path"] for item in _parse_manifest_entries() if item["id"].startswith("pipeline.")}
    assert paths
    for path in sorted(paths | {"regime_gate_block_long", "regime_gate_block_short"}):
        assert shown[path] == defaults[path], path


def test_a_full_save_of_remaining_fields_preserves_retired_values_for_rollback(forven_db: object) -> None:
    legacy = {"rolling_backtest_days": 91, "allow_unsupported_backtest_risk_controls": True}
    kv_set(api_core._SETTINGS_STORAGE_KEY, {**legacy, "other_legacy_field": "keep"})
    shown = api_core.get_settings()
    defaults = settings_manifest.generated_defaults()
    entries = _parse_manifest_entries()
    # A complete form can send every displayed field of the edited sections.
    # Omitted (retired) keys remain untouched in the underlying settings blob.
    for section in ("risk", "backtesting-defaults"):
        visible = {
            item["backend_path"] for item in entries if item["id"].startswith(section + ".")
            and item["backend_path"] and not settings_manifest._is_secret_leaf(item["backend_path"])
        }
        assert visible and not visible.intersection(legacy)
        edited = {
            key: shown.get(key, defaults.get(key)) for key in visible
            if key in shown or key in defaults
        }
        if section == "risk":
            edited["regime_gate_block_long"] = "TREND_DOWN,HIGH_VOL"
        else:
            edited["backtest_fee_bps"] = 6.0
        api_core._apply_settings_section(section, edited)
    restored = kv_get(api_core._SETTINGS_STORAGE_KEY)
    assert restored["other_legacy_field"] == "keep" and restored["backtest_fee_bps"] == 6.0
    for key, value in legacy.items():
        assert restored[key] == value
    # Rollback clients retain their old API shape without affecting any gates.
    api_core._apply_settings_section("backtesting-defaults", {"rolling_backtest_days": 57})
    api_core._apply_settings_section("risk", {"allow_unsupported_backtest_risk_controls": False})
    restored = kv_get(api_core._SETTINGS_STORAGE_KEY)
    assert restored["rolling_backtest_days"] == 57 and restored["allow_unsupported_backtest_risk_controls"] is False
