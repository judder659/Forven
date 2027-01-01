"""The saved position counts and the raw values read by workers must agree."""

from pathlib import Path

from fastapi import HTTPException
import pytest

from forven import api_core, db
from forven.exchange.risk import _get_max_concurrent_positions, _get_paper_max_concurrent_positions

SETTINGS = "forven:settings"
LIVE = "max_concurrent_positions"
PAPER = "paper_max_concurrent_positions"


@pytest.mark.parametrize("key", [LIVE, PAPER])
def test_position_count_write_rejects_partial_or_invalid_counts_atomically(forven_db: Path, key: str) -> None:
    before = {LIVE: 1, PAPER: 2, "cooldown_after_loss_hours": 4}
    db.kv_set(SETTINGS, before)
    for invalid in (0.5, 12.5, "1.00000000000000001", "1e-400", True, False, -1, 1001, "NaN", "inf", 10**400):
        with pytest.raises(HTTPException) as refused:
            api_core.put_settings_section("risk", {key: invalid, "cooldown_after_loss_hours": 0})
        assert refused.value.status_code == 422 and key in refused.value.detail
        assert db.kv_get(SETTINGS) == before


def test_exact_counts_save_and_null_keeps_both_choices(forven_db: Path) -> None:
    for value, expected in ((0, 0), (1, 1), ("4.0", 4), (25, 25), (1000, 1000)):
        api_core.put_settings_section("risk", {LIVE: value, PAPER: value})
        api_core.put_settings_section("risk", {LIVE: None, PAPER: None})
        saved = db.kv_get(SETTINGS)
        assert all(type(saved[key]) is int and saved[key] == expected for key in (LIVE, PAPER))
        assert _get_max_concurrent_positions(saved) == (expected or None)
        assert _get_paper_max_concurrent_positions(saved) == (expected or None)


def test_empty_profile_seeds_the_worker_defaults(forven_db: Path) -> None:
    db.kv_set(SETTINGS, {})
    api_core.seed_default_research_settings()
    saved = db.kv_get(SETTINGS)
    assert _get_max_concurrent_positions(saved) == 5
    assert _get_paper_max_concurrent_positions(saved) is None


@pytest.mark.parametrize("seed_first", [True, False])
def test_legacy_count_survives_the_first_seed_or_unrelated_edit(forven_db: Path, seed_first: bool) -> None:
    db.kv_set(SETTINGS, {LIVE: "1.0", PAPER: "3.00"})
    if seed_first:
        api_core.seed_default_research_settings()
    else:
        api_core.put_settings_section("risk", {"cooldown_after_loss_hours": 3})
    saved = db.kv_get(SETTINGS)
    assert _get_max_concurrent_positions(saved) == 1
    assert _get_paper_max_concurrent_positions(saved) == 3


def test_sparse_startup_only_seeds_live_count_and_upgrades_legacy_gaps(forven_db: Path) -> None:
    research = api_core.seed_default_research_settings()["research_settings"]
    raw = {
        "research_settings": research, "updated_at": "original", "backtest_slippage_bps": 7.5,
        "walkforward_purge_gap": 0, "walkforward_embargo_pct": 0,
    }
    db.kv_set(SETTINGS, raw)
    view = api_core.get_settings()
    assert view[LIVE] == 5 and view[PAPER] == 0
    assert db.kv_get(SETTINGS) == raw
    for _ in range(2):
        api_core.seed_default_research_settings()
        saved = db.kv_get(SETTINGS)
        assert saved == {**raw, LIVE: 5, "walkforward_purge_gap": 6, "walkforward_embargo_pct": 0.02}
        assert _get_max_concurrent_positions(saved) == 5
        assert _get_paper_max_concurrent_positions(saved) is None
    api_core.put_settings_section("risk", {"cooldown_after_loss_hours": 3})
    assert db.kv_get(SETTINGS)[LIVE] == 5


@pytest.mark.parametrize(("value", "expected"), [(0, 0), (1, 1), (25, 25), ("4.0", 4), ("01.00", 1), (None, None)])
def test_upgrade_preserves_explicit_limits_and_repairs_exact_legacy_counts(
    forven_db: Path, value: object, expected: int | None,
) -> None:
    research = api_core.seed_default_research_settings()["research_settings"]
    raw = {"research_settings": research, LIVE: value, PAPER: "7.00", "custom": {"enabled": False}}
    db.kv_set(SETTINGS, raw)
    assert api_core.get_settings()[LIVE] == expected
    assert db.kv_get(SETTINGS) == raw
    for _ in range(2):
        api_core.seed_default_research_settings()
        saved = db.kv_get(SETTINGS)
        assert saved == {**raw, LIVE: expected, PAPER: 7}
        assert _get_max_concurrent_positions(saved) == (expected or None)
        assert _get_paper_max_concurrent_positions(saved) == 7
    api_core.put_settings_section("risk", {LIVE: None, "cooldown_after_loss_hours": 3})
    assert db.kv_get(SETTINGS)[LIVE] == expected


def test_count_repair_preserves_explicit_research_hold_and_custom_gaps(forven_db: Path) -> None:
    raw = {"research_settings": None, LIVE: "1.0", "walkforward_purge_gap": 0, "walkforward_embargo_pct": 0.03}
    db.kv_set(SETTINGS, raw)
    api_core.seed_default_research_settings()
    assert db.kv_get(SETTINGS) == {**raw, LIVE: 1}
