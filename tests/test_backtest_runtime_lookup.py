import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from forven.strategies import custom, registry
from forven.strategies.backtest import _resolve_strategy_class


@pytest.fixture
def custom_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    registry.reset()
    monkeypatch.setattr(custom, "__path__", [str(tmp_path)])
    monkeypatch.setattr(registry, "_builtin_discovered", True)
    monkeypatch.setattr(registry, "_ensure_active_db_strategy_modules", lambda: None)
    yield tmp_path
    for name in list(sys.modules):
        if name.startswith("forven.strategies.custom.lookup_fixture"):
            sys.modules.pop(name, None)
    registry.reset()


def test_unknown_type_never_imports_private_or_unrelated_archived_modules(custom_directory: Path) -> None:
    (custom_directory / "_probe_signal6.py").write_text("raise SystemExit(0)\n")
    (custom_directory / "lookup_fixture_unrelated_s99991.py").write_text(
        "TYPE_NAME = 'unrelated_fixture'\nraise SystemExit(0)\n"
    )
    assert _resolve_strategy_class("unknown_fixture") is None
    assert "forven.strategies.custom._probe_signal6" not in sys.modules
    assert "forven.strategies.custom.lookup_fixture_unrelated_s99991" not in sys.modules
    # No import was even attempted (a caught exception alone is insufficient).
    assert "lookup_fixture_unrelated_s99991" not in registry._FAILED_CUSTOM_MODULES


def test_archived_declared_type_loads_through_validated_registry(custom_directory: Path) -> None:
    (custom_directory / "lookup_fixture_alpha_s99992.py").write_text('''
from forven.strategies.base import BaseStrategy, Signal
class Alpha(BaseStrategy):
    TYPE_NAME = "fixture_alpha"
    name = "Alpha"
    asset = "BTC"
    strategy_type = "fixture_alpha"
    default_params = {}
    def generate_signal(self, df):
        return Signal()
''')
    cls = _resolve_strategy_class("fixture_alpha")
    assert cls is registry._TYPE_MAP["fixture_alpha"]
    assert cls("fixture-id", {}).strategy_type == "fixture_alpha"


def test_matching_archived_import_exit_is_quarantined(custom_directory: Path) -> None:
    (custom_directory / "lookup_fixture_broken_s99993.py").write_text(
        "TYPE_NAME = 'fixture_broken'\nraise SystemExit(0)\n"
    )
    assert _resolve_strategy_class("fixture_broken") is None
    assert "lookup_fixture_broken_s99993" in registry._FAILED_CUSTOM_MODULES
    assert _resolve_strategy_class("fixture_broken") is None


def test_worker_resolves_exact_builtin_without_unrelated_extensions(custom_directory: Path) -> None:
    from forven.strategies.backtest import _resolve_worker_strategy_class
    from forven.strategies.builtin.rule_engine import STRATEGY_CLASS

    registry.reset()
    (custom_directory / "lookup_fixture_broken.py").write_text("raise SystemExit(0)\n")
    assert _resolve_worker_strategy_class("rule_engine", "rule_engine") is STRATEGY_CLASS
    assert not registry._custom_discovered
    assert not registry._FAILED_CUSTOM_MODULES


def test_imported_probe_skips_discovery_of_custom_modules(custom_directory: Path) -> None:
    from forven.strategies.backtest import get_strategy_supported_trade_modes

    (custom_directory / "lookup_fixture_broken.py").write_text("raise SystemExit(0)\n")
    runtime_type = "imported__ExactName"
    assert _resolve_strategy_class(runtime_type) is None
    modes = get_strategy_supported_trade_modes(strategy_type=runtime_type, params={"trade_mode": "both"})
    assert "both" in modes
    assert not registry._custom_discovered
    assert not registry._FAILED_CUSTOM_MODULES


@pytest.mark.parametrize("error", ["raise ValueError('bad defaults')", "TYPE_NAME = }"])
def test_invalid_archived_module_quarantined_during_exact_lookup(
    custom_directory: Path, error: str, caplog: pytest.LogCaptureFixture,
) -> None:
    name = "lookup_fixture_fault_s99999"
    (custom_directory / f"{name}.py").write_text(error)
    assert _resolve_strategy_class(name) is None
    assert _resolve_strategy_class(name) is None
    assert name in registry._FAILED_CUSTOM_MODULES
    assert sum(name in r.message for r in caplog.records) == 1


def test_rejected_custom_type_cannot_replace_registered_instances(custom_directory: Path) -> None:
    from forven.strategies.builtin.rule_engine import STRATEGY_CLASS

    existing = STRATEGY_CLASS("S-GOOD", {})
    registry.register(existing)
    registry.register_type("rule_engine", STRATEGY_CLASS)
    (custom_directory / "lookup_fixture_shadow.py").write_text("""
from forven.strategies.base import BaseStrategy, Signal
TYPE_NAME = "rule_engine"
class Shadow(BaseStrategy):
    name = "Shadow"
    asset = "BTC"
    strategy_type = TYPE_NAME
    default_params = {}
    def generate_signal(self, df):
        return Signal()
STRATEGY_CLASS = Shadow
STRATEGIES = [("S-GOOD", Shadow, {}), ("S-NEW", Shadow, {})]
""")
    registry.discover()
    assert "lookup_fixture_shadow" in registry._FAILED_CUSTOM_MODULES
    assert registry.get("S-GOOD") is existing
    assert registry.get("S-NEW") is None


def test_invalid_source_bytes_are_rejected_before_import(custom_directory: Path) -> None:
    name = "lookup_fixture_encoding"
    (custom_directory / f"{name}.py").write_bytes(b"# windows \x97 dash\nTYPE_NAME = 'demo'\n")
    with pytest.raises(ImportError, match="UTF-8"):
        registry.assert_custom_module_safe(name)
    assert f"forven.strategies.custom.{name}" not in sys.modules


def test_imported_preview_keeps_exact_proxy_without_a_full_scan(
    custom_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.strategies import backtest
    from forven.strategies.sandbox_proxy import SandboxOnlyStrategy

    proxies: list[SandboxOnlyStrategy] = []

    def record_proxy(*args: object, strategy_obj: SandboxOnlyStrategy, **kwargs: object) -> list:
        proxies.append(strategy_obj)
        return []

    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kwargs: range(300))
    monkeypatch.setattr(backtest, "_run_signal_walk", record_proxy)
    backtest.preview_strategy_signals("BTC", "imported__ExactName")
    assert len(proxies) == 1 and isinstance(proxies[0], SandboxOnlyStrategy)
    assert proxies[0].strategy_type == "imported__ExactName"
    assert not registry._custom_discovered


def test_imported_backtest_validates_without_a_full_scan(
    custom_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.strategies import backtest

    monkeypatch.setattr("forven.api_core.get_settings", lambda: {})
    monkeypatch.setattr(backtest, "_validate_backtest_execution_parity", lambda *a, **kw: ({}, "blocked", None))
    result = backtest.backtest_strategy("S-TEST", "BTC", "imported__ExactName", {}, leverage=1)
    assert result["error"] == "blocked"
    assert not registry._custom_discovered
