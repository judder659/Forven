"""Pipeline threshold unit normalization tests."""

from forven.db import kv_get, kv_set
from forven.policy import _validation_row_to_verdict_payload, load_pipeline_config, save_pipeline_config


def test_save_pipeline_config_accepts_percent_points(forven_db):
    save_pipeline_config(
        {
            "paper_gate": {"max_drawdown_pct": 40},
            "retirement": {"max_drawdown_pct": 25},
            "decay": {"degradation_threshold": 30},
        }
    )

    cfg = load_pipeline_config()
    assert abs(float(cfg["paper_gate"]["max_drawdown_pct"]) - 0.40) < 1e-9
    assert abs(float(cfg["retirement"]["max_drawdown_pct"]) - 0.25) < 1e-9
    assert abs(float(cfg["decay"]["degradation_threshold"]) - 0.30) < 1e-9

    stored = kv_get("forven:pipeline_thresholds", {})
    assert abs(float(stored["paper_gate"]["max_drawdown_pct"]) - 0.40) < 1e-9
    assert abs(float(stored["retirement"]["max_drawdown_pct"]) - 0.25) < 1e-9
    assert abs(float(stored["decay"]["degradation_threshold"]) - 0.30) < 1e-9


def test_load_pipeline_config_heals_legacy_percent_point_values(forven_db):
    kv_set(
        "forven:pipeline_thresholds",
        {
            "paper_gate": {"max_drawdown_pct": 55},
            "retirement": {"max_drawdown_pct": 40},
            "decay": {"degradation_threshold": 35},
        },
    )

    cfg = load_pipeline_config()
    assert abs(float(cfg["paper_gate"]["max_drawdown_pct"]) - 0.55) < 1e-9
    assert abs(float(cfg["retirement"]["max_drawdown_pct"]) - 0.40) < 1e-9
    assert abs(float(cfg["decay"]["degradation_threshold"]) - 0.35) < 1e-9

    healed = kv_get("forven:pipeline_thresholds", {})
    assert abs(float(healed["paper_gate"]["max_drawdown_pct"]) - 0.55) < 1e-9
    assert abs(float(healed["retirement"]["max_drawdown_pct"]) - 0.40) < 1e-9
    assert abs(float(healed["decay"]["degradation_threshold"]) - 0.35) < 1e-9


# --- M-2 (2026-06-09 audit): robustness_thresholds.wfa_fold_pass_rate_min ----
# Was read as a raw float with no normalization, so an operator entering 60
# (whole percent, the convention every other ratio threshold accepts) made the
# WFA fold gate unsatisfiable (pass_rate <= 1.0 < 60).


def test_wfa_fold_pass_rate_min_accepts_percent_points_and_fraction_identically(forven_db):
    save_pipeline_config({"robustness_thresholds": {"wfa_fold_pass_rate_min": 60}})
    as_percent = float(load_pipeline_config()["robustness_thresholds"]["wfa_fold_pass_rate_min"])

    save_pipeline_config({"robustness_thresholds": {"wfa_fold_pass_rate_min": 0.60}})
    as_fraction = float(load_pipeline_config()["robustness_thresholds"]["wfa_fold_pass_rate_min"])

    assert abs(as_percent - 0.60) < 1e-9
    assert abs(as_fraction - 0.60) < 1e-9
    assert as_percent == as_fraction


def test_wfa_fold_pass_rate_min_clamps_to_unit_interval(forven_db):
    save_pipeline_config({"robustness_thresholds": {"wfa_fold_pass_rate_min": 250}})
    cfg = load_pipeline_config()
    assert float(cfg["robustness_thresholds"]["wfa_fold_pass_rate_min"]) <= 1.0

    save_pipeline_config({"robustness_thresholds": {"wfa_fold_pass_rate_min": -3}})
    cfg = load_pipeline_config()
    assert float(cfg["robustness_thresholds"]["wfa_fold_pass_rate_min"]) >= 0.0


def test_wfa_fold_gate_passes_with_legacy_percent_point_floor(forven_db):
    # Legacy raw kv payload (bypasses save normalization) with the floor stored
    # as whole percent. 2/3 positive OOS folds (0.667) must satisfy a 60% floor.
    kv_set(
        "forven:pipeline_thresholds",
        {"robustness_thresholds": {"wfa_fold_pass_rate_min": 60}},
    )

    metrics = {
        "status": "completed",
        "splits": [
            {"out_of_sample": {"sharpe": 1.1}},
            {"out_of_sample": {"sharpe": 0.4}},
            {"out_of_sample": {"sharpe": -0.2}},
        ],
    }
    payload = _validation_row_to_verdict_payload("walk_forward", metrics, {})

    assert abs(payload["pass_rate"] - (2.0 / 3.0)) < 1e-9
    assert payload["passed"] is True
    assert payload["status"] == "pass"


def test_legacy_threshold_repair_never_overwrites_new_operator_settings(forven_db, monkeypatch) -> None:
    from forven import policy

    key = "forven:pipeline_thresholds"
    legacy = {"paper_gate": {"max_drawdown_pct": 55}}
    edited = {"quick_screen": {"max_drawdown_pct": 0.09}, "paper_pool": {"max_strategies": 3}}
    kv_set(key, legacy)
    normalize = policy._normalize_pipeline_config

    def concurrent_save(config: dict | None) -> dict:
        if config == legacy:
            kv_set(key, edited)
        return normalize(config)

    monkeypatch.setattr(policy, "_normalize_pipeline_config", concurrent_save)
    resolved = policy.load_pipeline_config()
    assert kv_get(key) == edited
    assert resolved["quick_screen"]["max_drawdown_pct"] == 0.09
    assert resolved["paper_pool"]["max_strategies"] == 3


def test_threshold_repair_joins_the_settings_writer_and_respects_json_types(forven_db) -> None:
    from forven.db import kv_replace_if_unchanged, kv_write_scope

    key = "forven:pipeline_thresholds"
    with kv_write_scope() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, datetime('now'))",
            (key, '{"testing_mode":false, "paper_gate":{"max_drawdown_pct":55}}'),
        )
        # JSON false and 0 compare equal in Python. A setting changed to a
        # different type must still win the conditional update.
        assert not kv_replace_if_unchanged(key, {"paper_gate": {"max_drawdown_pct": 55}, "testing_mode": 0}, {})
        assert kv_replace_if_unchanged(
            key, {"paper_gate": {"max_drawdown_pct": 55}, "testing_mode": False},
            {"paper_gate": {"max_drawdown_pct": 42}},
        )
        assert load_pipeline_config()["quick_screen"]["max_drawdown_pct"] == 0.42
        assert kv_get(key)["paper_gate"]["max_drawdown_pct"] == 0.42
    assert kv_get(key)["quick_screen"]["max_drawdown_pct"] == 0.42
