"""Warm workers can resolve later intakes without importing code in the host."""

import hashlib
import importlib
import json
import os
import py_compile
import sys
from pathlib import Path

import pandas as pd
import pytest

from forven.sandbox import strategy_worker as sw
from forven.strategies import custom, imported, registry


@pytest.fixture
def imported_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    name = "worker_late_intake_fixture"
    runtime = registry.imported_runtime_type(name)
    source = Path(__file__).parent / "fixtures" / "parity_strategy.py"
    (tmp_path / f"{name}.py").write_text(source.read_text(), encoding="utf-8")
    monkeypatch.setattr(imported, "__path__", [str(tmp_path)])
    monkeypatch.setattr(registry, "imported_module_exists", lambda rt: rt == runtime)
    monkeypatch.setitem(sys.modules, f"forven.strategies.imported.{name}", None)
    sys.modules.pop(f"forven.strategies.imported.{name}", None)
    monkeypatch.setattr(registry, "_TYPE_MAP", {})
    monkeypatch.delattr(imported, name, raising=False)
    yield runtime, tmp_path
    vars(imported).pop(name, None)
    sys.modules.pop(f"forven.strategies.imported.{name}", None)


def test_missing_import_is_loaded_on_demand_under_the_worker_guard(imported_fixture, monkeypatch):
    runtime, directory = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: True)
    scanned = []
    original_guard = registry.assert_custom_module_safe

    def guard(module: str, package: str = "custom", *, return_source: bool = False) -> str | None:
        scanned.append((module, package))
        return original_guard(module, package=package, return_source=return_source)

    monkeypatch.setattr(registry, "assert_custom_module_safe", guard)
    index = pd.date_range("2026-01-01", periods=10, freq="h", tz="UTC")
    pd.DataFrame({"close": range(100, 110)}, index=index).to_parquet(directory / "in.parquet")
    (directory / "request.json").write_text(json.dumps({"strategy_type": runtime, "params": {}}))
    assert runtime not in registry._TYPE_MAP
    assert sw._compute_signals(directory)
    output = pd.read_parquet(directory / "out.parquet")
    assert output["long_entries"].tolist() == [False] * 4 + [True] * 6
    assert scanned == [("worker_late_intake_fixture", "imported")]
    assert sw._compute_signals(directory)
    assert len(scanned) == 1  # stable worker reuses the exact loaded class


def test_parent_never_imports_untrusted_module(imported_fixture, monkeypatch):
    runtime, _ = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: False)
    monkeypatch.setattr(registry.importlib, "import_module", lambda *a: pytest.fail("parent imported strategy"))
    assert registry.load_imported_runtime_type(runtime) is None


def test_guard_failure_cannot_be_bypassed_by_late_loading(imported_fixture, monkeypatch):
    runtime, _ = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: True)

    def reject(*args, **kwargs) -> None:
        raise registry.RegistryTypeError("AST guard rejected source")

    monkeypatch.setattr(registry, "assert_custom_module_safe", reject)
    with pytest.raises(registry.RegistryTypeError, match="AST guard"):
        registry.load_imported_runtime_type(runtime)
    assert runtime not in registry._TYPE_MAP


def test_missing_import_never_discovers_unrelated_modules(
    imported_fixture: tuple[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, directory = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: True)
    monkeypatch.setattr(registry, "discover", lambda: pytest.fail("missing import triggered a full scan"))
    pd.DataFrame({"close": [1, 2]}).to_parquet(directory / "in.parquet")
    (directory / "request.json").write_text(json.dumps({"strategy_type": runtime + "_missing"}))
    with pytest.raises(sw.StrategyWorkerError, match="unknown strategy type"):
        sw._compute_signals(directory)


def test_worker_rejects_cached_class_after_same_size_edit(
    imported_fixture: tuple[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, directory = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: True)
    pd.DataFrame({"close": range(10)}).to_parquet(directory / "in.parquet")
    (directory / "request.json").write_text(json.dumps({"strategy_type": runtime}))
    assert sw._compute_signals(directory)
    path = directory / "worker_late_intake_fixture.py"
    original = path.read_bytes()
    path.write_bytes(original.replace(b"rolling(5)", b"rolling(7)"))
    with pytest.raises(registry.RegistryTypeError, match="changed"):
        sw._compute_signals(directory)


def test_worker_rejects_cached_class_from_another_module(
    imported_fixture: tuple[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.strategies.builtin.rule_engine import STRATEGY_CLASS

    runtime, _ = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: True)
    registry._TYPE_MAP[runtime] = STRATEGY_CLASS
    with pytest.raises(registry.RegistryTypeError):
        registry.load_imported_runtime_type(runtime)


@pytest.mark.parametrize("cache_kind", ["missing_class", "old_class"])
def test_worker_compiles_guarded_source_despite_matching_timestamp_bytecode(
    imported_fixture: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, cache_kind: str,
) -> None:
    runtime, directory = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: True)
    name = "worker_late_intake_fixture"
    path = directory / f"{name}.py"
    current = path.read_bytes()
    stale = (b"#".ljust(len(current)) if cache_kind == "missing_class"
             else current.replace(b"parity_fixture_type", b"parity_fixture_oldx"))
    assert len(stale) == len(current) and stale != current
    path.write_bytes(stale)
    timestamp = path.stat().st_mtime_ns
    bytecode = Path(py_compile.compile(
        str(path), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
    ))
    old_cache = bytecode.read_bytes()
    path.write_bytes(current)
    os.utime(path, ns=(timestamp, timestamp))

    cls = registry.load_imported_runtime_type(runtime)
    assert cls is not None
    assert cls.__module__ == f"forven.strategies.imported.{name}"
    module = importlib.import_module(cls.__module__)
    assert module is getattr(imported, name)
    assert module.STRATEGY_CLASS is cls
    assert module.TYPE_NAME == "parity_fixture_type"
    assert cls._forven_source_sha256 == hashlib.sha256(current).hexdigest()
    assert bytecode.read_bytes() == old_cache


@pytest.mark.parametrize("mode", ["runtime", "imported", "custom"])
@pytest.mark.parametrize("reason", ["no single BaseStrategy", "strategy class origin mismatch"])
def test_imported_rejection_distinguishes_missing_class_from_wrong_origin(
    imported_fixture: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, mode: str, reason: str,
) -> None:
    runtime, directory = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: True)
    name = "worker_late_intake_fixture"
    path = directory / f"{name}.py"
    if reason.startswith("no single"):
        path.write_text("TYPE_NAME = 'no_class'\n", encoding="utf-8")
    else:
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\nParityStrategy.__module__ = 'foreign_origin'\n")
    package = custom if mode == "custom" else imported
    if mode == "custom":
        monkeypatch.setattr(custom, "__path__", [str(directory)])
    if mode != "runtime":
        monkeypatch.setattr(registry, "discover", lambda *args, **kwargs: None)
        (directory / "request.json").write_text(
            json.dumps({"module_name": name, "package": mode}), encoding="utf-8",
        )
        result = sw._validate_custom_module(directory)
        assert not result["ok"] and reason in result["error"]
    else:
        with pytest.raises(registry.RegistryTypeError, match=reason):
            registry.load_imported_runtime_type(runtime)
    assert runtime not in registry._TYPE_MAP
    assert "parity_fixture_type" not in registry._TYPE_MAP
    assert f"{package.__name__}.{name}" not in sys.modules
    assert not hasattr(package, name)


def test_worker_rejects_source_drift_after_guard(
    imported_fixture: tuple[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, directory = imported_fixture
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: True)
    name = "worker_late_intake_fixture"
    path = directory / f"{name}.py"
    original = registry.assert_custom_module_safe

    def edit_after_guard(*args, **kwargs) -> str | None:
        text = original(*args, **kwargs)
        path.write_text("raise RuntimeError('must not execute')\n", encoding="utf-8")
        return text

    monkeypatch.setattr(registry, "assert_custom_module_safe", edit_after_guard)
    with pytest.raises(registry.RegistryTypeError, match="changed during load"):
        registry.load_imported_runtime_type(runtime)
    assert runtime not in registry._TYPE_MAP
    assert f"forven.strategies.imported.{name}" not in sys.modules


def test_validation_source_loader_is_worker_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "_in_strategy_worker", lambda: False)
    monkeypatch.setattr(registry.importlib, "import_module", lambda *a: pytest.fail("parent imported strategy"))
    with pytest.raises(registry.RegistryTypeError, match="isolated worker"):
        registry.load_worker_strategy_module("example", package="imported")
