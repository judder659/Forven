"""A stance updates only its declared thresholds, including when returning to Default."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from forven import api_core, policy
from forven.api_models import PipelineSettingsUpdateBody


def _save(**updates: object) -> dict:
    api_core.put_pipeline_settings(PipelineSettingsUpdateBody(updates=updates))
    return policy.load_pipeline_config()


def _owned_paths() -> set[tuple[str, str]]:
    return {(section, key) for bundle in policy.PIPELINE_PRESETS.values()
            for section, values in bundle.items() for key in values}


@pytest.mark.parametrize("via_settings", [True, False])
def test_default_restores_all_named_values_without_touching_independent_controls(
    forven_db: object, via_settings: bool,
) -> None:
    _save(pipeline_preset="custom", quick_screen={"max_window_days": 730},
          paper_door={"mode": "strict"}, safety_floors={"live_max_drawdown_pct": 0.08},
          probation={"max_strategies": 2}, paper_pool={"max_strategies": 4})
    for name in ("strict", "relaxed", "strict", "default"):
        if via_settings:
            saved = _save(pipeline_preset=name)
        else:
            api_core.update_pipeline_config({"pipeline_preset": name})
            saved = policy.load_pipeline_config()
        expected = policy._normalize_pipeline_config({"pipeline_preset": name})
        assert saved["pipeline_preset"] == name
        for section, key in _owned_paths():
            assert saved[section][key] == expected[section][key], (section, key)
        assert saved["quick_screen"]["max_window_days"] == 730
        assert saved["paper_pool"]["max_strategies"] == 4
        assert saved["paper_door"]["mode"] == "strict"
        assert saved["safety_floors"]["live_max_drawdown_pct"] == 0.08
        assert saved["probation"]["max_strategies"] == 2


def test_lone_threshold_edit_becomes_custom_without_resetting_siblings(forven_db: object) -> None:
    strict = _save(pipeline_preset="strict")
    independent = _save(paper_pool={"max_strategies": 5})
    assert independent["pipeline_preset"] == "strict"
    edited = _save(gauntlet={"min_trades": 47})
    assert edited["pipeline_preset"] == "custom" and edited["gauntlet"]["min_trades"] == 47
    assert edited["paper_trading"] == strict["paper_trading"]
    assert edited["paper_pool"]["max_strategies"] == 5


def test_settings_preset_preview_contains_only_controls_the_stance_actually_owns(forven_db: object) -> None:
    for name, preview in api_core.get_settings()["pipeline_presets"].items():
        expected = policy.pipeline_thresholds_for_display(policy._normalize_pipeline_config({"pipeline_preset": name}))
        assert set(preview) == {section for section, _ in _owned_paths()}
        assert {(section, key) for section, values in preview.items() for key in values} == _owned_paths()
        for section, key in _owned_paths():
            assert preview[section][key] == expected[section][key]


@pytest.mark.parametrize("invalid", [
    {"pipeline_preset": "lax"}, {"pipeline_preset": []}, {"quick_screen": "oops"},
    {"quick_screen": {"min_trades": "oops"}}, {"paper_trading": {"min_closed_trades": -1}},
    {"gauntlet": {"wfa_baseline_hurdle_paper": "enfocre"}}, {"gauntlet": {"wfa_baseline_hurdle_live": []}},
    {"gauntlet": {"min_trades": True}}, {"gauntlet": {"required_tests": ["made_up"]}},
    {"robustness_thresholds": {"param_jitter_max_iterations": 9}},
    {"robustness_thresholds": {"param_jitter_max_bars": 719}},
    {"robustness_thresholds": {"param_jitter_deadline_seconds": -1}},
    {"robustness_thresholds": {"param_jitter_deadline_seconds": 1081}},
    {"robustness_thresholds": {"min_deflated_sharpe": "nan"}},
    {"robustness_thresholds": {"min_deflated_sharpe": 1.1}},
    {"probation": {"max_strategies": -1}}, {"probation": {"require_walk_forward": False}},
    {"probation": {"start_size_pct": 60}}, {"probation": {"step_trades": 11}},
    {"paper_door": {"min_oos_profit_factor": -1}}, {"paper_door": {"min_trades": 0}},
])
def test_invalid_patch_never_replaces_valid_operator_settings(forven_db: object, invalid: dict) -> None:
    prior = _save(pipeline_preset="strict", paper_pool={"max_strategies": 4})
    with pytest.raises(HTTPException) as exc:
        _save(**invalid)
    assert exc.value.status_code in {400, 422}
    assert next(iter(invalid)) in exc.value.detail
    assert policy.load_pipeline_config() == prior


@pytest.mark.parametrize("percentage", [0.25, 1.0, 5.0, 30.0])
def test_ui_percentage_fractions_round_trip_for_all_displayed_ratios(forven_db: object, percentage: float) -> None:
    patch: dict = {}
    for section, field in policy._UI_PERCENT_THRESHOLD_PATHS:
        patch.setdefault(section, {})[field] = percentage / 100
    persisted = _save(**patch)
    refreshed = api_core.get_settings()
    for section, field in policy._UI_PERCENT_THRESHOLD_PATHS:
        assert persisted[section][field] == pytest.approx(percentage / 100)
        assert refreshed[section][field] == pytest.approx(percentage)


def test_soak_thresholds_reach_the_saved_policy_instead_of_the_flat_payload(forven_db: object) -> None:
    soak = {"paper_min_soak_days": 2, "paper_max_soak_days": 5, "paper_min_closed_trades": 17}
    assert _save(dethrone=soak)["dethrone"] == soak
    assert api_core.get_settings()["dethrone"] == soak


def test_failed_combined_edit_rolls_back_both_setting_groups(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _save(pipeline_preset="strict", min_backtest_trades=23)

    def fail(writes: dict) -> None:
        assert set(writes) == {"forven:pipeline_thresholds", "forven:pipeline:settings"}
        raise RuntimeError("simulated storage failure")

    monkeypatch.setattr(api_core, "kv_set_many", fail)
    with pytest.raises(RuntimeError, match="simulated storage failure"):
        _save(pipeline_preset="default", min_backtest_trades=4)
    assert api_core.get_pipeline_settings()["min_backtest_trades"] == 23
    assert policy.load_pipeline_config() == before


def test_a_config_consumer_cannot_mutate_the_next_preset() -> None:
    first = policy.pipeline_preset_bundle("strict")
    first["gauntlet"]["required_tests"].clear()
    assert "walk_forward" in policy.pipeline_preset_bundle("strict")["gauntlet"]["required_tests"]


def test_fractional_thresholds_survive_and_fixed_live_checks_never_round_down(forven_db: object) -> None:
    saved = _save(quick_screen={"min_robustness_score": 30.5}, gauntlet={"min_robustness_score": 36.8},
                  paper_trading={"live_gate_mode": "fixed", "min_paper_days": 3.5},
                  dethrone={"paper_min_soak_days": 1.25})
    assert saved["quick_screen"]["min_robustness_score"] == 30.5
    assert saved["gauntlet"]["min_robustness_score"] == 36.8
    assert saved["dethrone"]["paper_min_soak_days"] == 1.25
    assert saved["paper_trading"]["min_paper_days"] == 3.5
    assert policy._live_forward_minimums(saved)[0] == 4


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
def test_non_finite_legacy_limit_does_not_disable_a_live_kill_switch(bad: str) -> None:
    result = policy._normalize_pipeline_config({"live_graduated": {"decay_kill_switch_pct": bad}})
    assert result["live_graduated"]["decay_kill_switch_pct"] == policy.DEFAULT_PIPELINE_CONFIG["live_graduated"]["decay_kill_switch_pct"]


def test_saving_the_smallest_measurable_jitter_sweep(forven_db: object) -> None:
    settings = {"param_jitter_max_iterations": 10, "param_jitter_max_bars": 720, "param_jitter_deadline_seconds": 0}
    saved = _save(robustness_thresholds=settings)
    assert all(saved["robustness_thresholds"][key] == value for key, value in settings.items())
