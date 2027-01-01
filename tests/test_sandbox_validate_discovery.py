"""Sandbox validation of one module must not discover the whole strategy library.

Certification asked a cold registry for the type, which ran a full discover() in
the validation child: ~9,000 saved modules took longer than the 60s budget, so
agent registrations failed with "isolated validation ... timed out after 60s".
"""

import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from forven.strategies import custom as custom_pkg
from forven.strategies import registry

FIXTURE = Path(__file__).parent / "fixtures" / "parity_strategy.py"


@pytest.fixture
def library(monkeypatch, tmp_path):
    """A temp custom/ package holding the module under validation plus one other."""
    folder = tmp_path / "custom"
    folder.mkdir()
    monkeypatch.setattr(custom_pkg, "__path__", [str(folder)])
    monkeypatch.setattr(custom_pkg, "__file__", str(folder / "__init__.py"))

    def add(module_name: str, type_name: str) -> None:
        source = FIXTURE.read_text(encoding="utf-8").replace("parity_fixture_type", type_name)
        (folder / f"{module_name}.py").write_text(source, encoding="utf-8")

    registry.reset()
    yield add
    registry.reset()
    for key in [k for k in sys.modules if k.startswith("forven.strategies.custom.")]:
        if getattr(sys.modules[key], "__file__", "").startswith(str(folder)):
            sys.modules.pop(key, None)


def test_single_module_discovery_leaves_the_rest_of_the_library_alone(library):
    from forven.strategies.builtin.atr_volume_breakout import TYPE_NAME as BUILTIN_TYPE

    library("candidate_under_validation", "candidate_type")
    library("unrelated_library_module", "unrelated_type")

    registry.discover_for_single_module("candidate_under_validation")
    registry.discover()  # later callers see discovery as complete

    assert "candidate_type" in registry._TYPE_MAP
    assert BUILTIN_TYPE in registry._TYPE_MAP
    assert "unrelated_type" not in registry._TYPE_MAP


def test_nested_backtest_loads_only_the_same_verified_custom_module(
    library: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.strategies import backtest

    library("candidate_under_validation", "candidate_type")
    library("unrelated_library_module", "unrelated_type")
    registry.discover_for_single_module("candidate_under_validation")
    source = registry.single_custom_source("candidate_type")
    assert source is not None
    assert source[:2] == ("candidate_under_validation", "candidate_type")
    assert registry.single_custom_source("imported__candidate_under_validation") is None
    assert registry.single_custom_source("unrelated_type") is None
    registry.reset()
    assert registry.single_custom_source("candidate_type") is None
    sys.modules.pop("forven.strategies.custom.candidate_under_validation")
    priorities: list[str] = []
    monkeypatch.setattr("forven.cpu_priority.lower_process_priority", priorities.append)
    backtest._init_strategy_worker(source)
    cls = backtest._resolve_worker_strategy_class("candidate_type", "candidate_type")
    assert cls is not None and cls.__module__ == "forven.strategies.custom.candidate_under_validation"
    assert registry.single_custom_source("candidate_type") == source
    assert "forven.strategies.custom.unrelated_library_module" not in sys.modules
    assert priorities == ["gauntlet"]


def test_full_discovery_does_not_restrict_normal_workers(
    library: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.strategies import backtest

    library("regular_candidate", "regular_type")
    library("another_candidate", "another_type")
    monkeypatch.setattr(registry, "_ensure_active_db_strategy_modules", lambda: None)
    monkeypatch.setattr("forven.cpu_priority.lower_process_priority", lambda _role: None)
    backtest._init_strategy_worker(None)
    registry.discover()
    registry.discover_for_single_module("regular_candidate")
    assert registry.single_custom_source("regular_type") is None
    assert {"regular_type", "another_type"} <= registry._TYPE_MAP.keys()


def test_legacy_filename_requires_actual_registration_before_worker_can_inherit_it(
    library: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORVEN_INCLUDE_ARCHIVED_CUSTOM_STRATEGIES", raising=False)
    library("one_s54321", "declared_type")
    library("two_s54322", "unrelated_archived_type")
    registry.discover_for_single_module("one_s54321")
    assert registry.single_custom_source("declared_type") is None
    assert registry.find_archived_runtime_class("declared_type") is not None
    source = registry.single_custom_source("declared_type")
    assert source and source[:2] == ("one_s54321", "declared_type")
    registry.reset()
    sys.modules.pop("forven.strategies.custom.one_s54321")
    registry.restore_single_custom_source(source)
    assert registry.single_custom_source("declared_type") == source
    assert "forven.strategies.custom.two_s54322" not in sys.modules


def test_replay_worker_rejects_edits_before_import_even_with_same_size(
    library: Callable[[str, str], None],
) -> None:
    library("candidate_under_validation", "candidate_type")
    registry.discover_for_single_module("candidate_under_validation")
    source = registry.single_custom_source("candidate_type")
    assert source
    registry.reset()
    key = "forven.strategies.custom.candidate_under_validation"
    sys.modules.pop(key)
    library("candidate_under_validation", "candidate_typo")
    with pytest.raises(registry.RegistryTypeError, match="source changed"):
        registry.restore_single_custom_source(source)
    assert key not in sys.modules


def test_replay_worker_requires_the_registered_type_and_safety_scan(
    library: Callable[[str, str], None], tmp_path: Path,
) -> None:
    path = tmp_path / "custom" / "candidate_under_validation.py"
    path.write_text("import subprocess\n", encoding="utf-8")
    with pytest.raises(ImportError, match="AST security guard"):
        registry.restore_single_custom_source((path.stem, "candidate_type", hashlib.sha256(path.read_bytes()).hexdigest()))
    library(path.stem, "candidate_type")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(registry.RegistryTypeError, match="registration"):
        registry.restore_single_custom_source((path.stem, "other_type", digest))


@pytest.mark.parametrize(("name", "key"), [
    ("_private", "some_type"), ("pkg.name", "some_type"),
    ("../imported/name", "some_type"), ("name", "imported__name"),
])
def test_nested_replays_do_not_import_private_or_untrusted_names(name: str, key: str) -> None:
    with pytest.raises(registry.RegistryTypeError, match="Invalid"):
        registry.restore_single_custom_source((name, key, "0" * 64))


def test_archived_names_and_imported_modules_match_a_full_scan(library):
    library("candidate_v2", "archived_candidate_type")

    registry.discover_for_single_module("candidate_v2")
    assert registry._ARCHIVED_CUSTOM_MODULES["candidate_v2"] == "candidate_v2"
    assert "archived_candidate_type" not in registry._TYPE_MAP

    registry.reset()
    registry.discover_for_single_module("any_imported_module", package="imported")
    assert "any_imported_module" not in registry._TYPE_MAP


def test_validation_certifies_without_scanning_the_library(library, tmp_path, monkeypatch):
    from forven.sandbox.strategy_worker import _validate_custom_module

    monkeypatch.setenv("FORVEN_IN_STRATEGY_WORKER", "1")
    library("candidate_under_validation", "candidate_type")
    library("unrelated_library_module", "unrelated_type")
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "request.json").write_text(
        json.dumps({"module_name": "candidate_under_validation", "package": "custom"}), encoding="utf-8",
    )

    result = _validate_custom_module(workdir)

    assert result["ok"] and result["certified"], result
    assert result["type_name"] == "candidate_type"
    assert "unrelated_type" not in registry._TYPE_MAP


def test_validation_certifies_a_module_named_like_the_template(library, tmp_path, monkeypatch):
    """STRATEGY_TEMPLATE.md names drop-zone files ``{asset}_{family}_s{XXXXX}.py``,
    which custom_catalog reads as archived, so discovery skipped the module and every
    such registration was archived "uncertified: no runtime class registered"
    (2026-10-21)."""
    from forven.sandbox.strategy_worker import _validate_custom_module

    monkeypatch.setenv("FORVEN_IN_STRATEGY_WORKER", "1")
    library("sol_squeeze_breakout_s21001", "templated_candidate_type")
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "request.json").write_text(
        json.dumps({"module_name": "sol_squeeze_breakout_s21001", "package": "custom"}), encoding="utf-8",
    )

    result = _validate_custom_module(workdir)

    assert result["ok"] and result["certified"], result
    assert result["type_name"] == "templated_candidate_type"


def test_worker_startup_registers_builtins_without_scanning_the_library(library, monkeypatch):
    """The persistent worker's startup must not import the whole library: on a large
    one that outran the 90s ready timeout, so every spawn was killed (2026-10-02)."""
    from forven.sandbox import strategy_worker
    from forven.strategies.builtin.atr_volume_breakout import TYPE_NAME as BUILTIN_TYPE

    monkeypatch.setattr(strategy_worker, "_install_network_deny", lambda: None)
    library("unrelated_library_module", "unrelated_type")

    strategy_worker._prepare_worker_runtime()

    assert BUILTIN_TYPE in registry._TYPE_MAP
    assert "unrelated_type" not in registry._TYPE_MAP


def test_worker_resolves_a_custom_type_on_first_request(library, tmp_path, monkeypatch):
    import pandas as pd

    from forven.sandbox import strategy_worker

    monkeypatch.setattr(strategy_worker, "_install_network_deny", lambda: None)
    library("candidate_in_library", "candidate_type")
    strategy_worker._prepare_worker_runtime()
    idx = pd.date_range("2025-01-01", periods=300, freq="1h", tz="UTC")
    close = pd.Series(range(300), index=idx, dtype=float) + 100.0
    frame = pd.DataFrame({"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 1000.0})
    workdir = tmp_path / "request"
    workdir.mkdir()
    frame.to_parquet(workdir / "in.parquet")
    (workdir / "request.json").write_text(
        json.dumps({"strategy_type": "candidate_type", "params": {}, "trade_mode": "long_only"}), encoding="utf-8",
    )

    assert strategy_worker._compute_signals(workdir) is True
    assert (workdir / "out.parquet").is_file()


def test_validation_certifies_an_imported_module_like_intake_did(library, tmp_path, monkeypatch):
    """A graveyard re-entry check validates an agent strategy from imported/, where
    discovery registers no TYPE_NAME; it must certify it as intake did from custom/
    (every re-queue of an untestable agent strategy read "no runtime class
    registered", 2026-10-21)."""
    from forven.sandbox.strategy_worker import _validate_custom_module
    from forven.strategies import imported as imported_pkg

    monkeypatch.setenv("FORVEN_IN_STRATEGY_WORKER", "1")
    folder = tmp_path / "imported"
    folder.mkdir()
    monkeypatch.setattr(imported_pkg, "__path__", [str(folder)])
    monkeypatch.setattr(imported_pkg, "__file__", str(folder / "__init__.py"))
    source = FIXTURE.read_text(encoding="utf-8").replace("parity_fixture_type", "imported_candidate_type")
    (folder / "dropzone_imported_candidate_abc123.py").write_text(source, encoding="utf-8")
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "request.json").write_text(
        json.dumps({"module_name": "dropzone_imported_candidate_abc123", "package": "imported"}), encoding="utf-8",
    )

    try:
        result = _validate_custom_module(workdir)
    finally:
        sys.modules.pop("forven.strategies.imported.dropzone_imported_candidate_abc123", None)

    assert result["ok"] and result["certified"], result
    assert result["type_name"] == "imported_candidate_type"
