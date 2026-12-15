"""Scanner and Bot Factory read one strict meaning for the persisted paper-test flag."""
from __future__ import annotations

import pytest

from forven import db, scanner


@pytest.mark.parametrize("settings", [
    {}, {"paper_test_mode_enabled": False}, {"paper_test_mode_enabled": 0},
    {"paper_test_mode_enabled": "  No  "}, {"paper_test_mode_enabled": "Off"},
])
def test_inactive_test_settings_do_not_block_existing_preflight(
    monkeypatch: pytest.MonkeyPatch, settings: dict,
) -> None:
    monkeypatch.setattr(scanner, "kv_get", lambda *args: settings)
    assert db.paper_test_blocks_orders(settings) is False
    scanner._check_order_simulation_scope("T-1")


@pytest.mark.parametrize("settings", [
    None, [], "{}", {"paper_test_mode_enabled": None}, {"paper_test_mode_enabled": True},
    {"paper_test_mode_enabled": "yes"}, {"paper_test_mode_enabled": "unknown"},
    {"paper_test_mode_enabled": {}}, {"paper_test_mode_enabled": 2},
])
def test_ambiguous_or_active_test_settings_always_refuse_new_orders(
    monkeypatch: pytest.MonkeyPatch, settings: object,
) -> None:
    monkeypatch.setattr(scanner, "kv_get", lambda *args: settings)
    assert db.paper_test_blocks_orders(settings) is True
    with pytest.raises(scanner.LiveOpenRefused, match="paper test"):
        scanner._check_order_simulation_scope("T-1")
