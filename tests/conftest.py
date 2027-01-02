"""Shared fixtures for Forven/Forven tests."""

import asyncio
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

# Enable feature-flagged modules for testing (must be set before forven.api import)
os.environ.setdefault("FORVEN_ENABLE_REGIME_LAB", "1")

# COLLECTION-TIME isolation (audit M-5): the per-test fixture below patches
# FORVEN_HOME only while a test runs, but pytest collection imports every test
# module first — and module-level imports (e.g. forven.ai's model-routing
# snapshot) open the DB at import time. Without this, collecting the suite on
# an operator machine connects to (and can create) the LIVE ~/.forven/forven.db
# while the app is trading. An explicit FORVEN_HOME can itself be a live
# profile. Keep collection, key discovery and legacy-home migration disposable.
_collection_dir = tempfile.TemporaryDirectory(prefix="forven_pytest_home_", ignore_cleanup_errors=True)
_collection_home = Path(_collection_dir.name)
os.environ.update(
    HOME=str(_collection_home),
    USERPROFILE=str(_collection_home),
    FORVEN_HOME=str(_collection_home / ".forven"),
    FORVEN_REPO_RESULTS_DIR=str(_collection_home / "results"),
    XDG_CONFIG_HOME=str(_collection_home / ".config"),
)
if os.name == "nt":
    os.environ["LOCALAPPDATA"] = str(_collection_home / "local")
os.environ.pop("FORVEN_ENCRYPTION_KEY", None)

# Captured before any forven.api import: importing that module on Windows swaps
# the global asyncio policy to the Selector loop (for API socket stability),
# which cannot spawn subprocesses. Hold the process default so we can restore it
# after each test and keep the side effect from leaking into subprocess-based
# asyncio tests (e.g. the MCP client) that run later in the session.
_DEFAULT_EVENT_LOOP_POLICY = asyncio.get_event_loop_policy()

import pytest

from tests.socketpair_support import allow_socketpair_connect


@pytest.fixture(scope="session", autouse=True)
def _allow_test_socketpairs() -> Iterator[None]:
    with allow_socketpair_connect():
        yield


@pytest.fixture(autouse=True)
def _restore_event_loop_policy():
    yield
    asyncio.set_event_loop_policy(_DEFAULT_EVENT_LOOP_POLICY)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "dsr_gate_default: keep the configured deflated-Sharpe default without a test override",
    )
    config.addinivalue_line(
        "markers",
        "gate_plan_defaults: keep the 2026-10 gate plan's production defaults (research "
        "paper door, sequential live gate, optional paper pool cap)",
    )


# Isolated module-import tests can leave references to earlier policy defaults.
_SEEN_PIPELINE_DEFAULTS: dict[int, dict] = {}


@pytest.fixture(autouse=True)
def _dsr_gate_off_in_tests(request, monkeypatch):
    """Gate tests build minimal fixtures (often no backtest row), and the
    deflated-Sharpe gate, when enabled, would block them with dsr_unavailable before the check under test
    runs. Tests start with it off, as before; tests of the DSR gate enable it
    in their config, and ``@pytest.mark.dsr_gate_default`` keeps the default."""
    if request.node.get_closest_marker("dsr_gate_default"):
        yield
        return
    import sys

    policy_module = sys.modules.get("forven.policy")
    if policy_module is not None:
        defaults = policy_module.DEFAULT_PIPELINE_CONFIG
        _SEEN_PIPELINE_DEFAULTS[id(defaults)] = defaults
    for defaults in _SEEN_PIPELINE_DEFAULTS.values():
        monkeypatch.setitem(defaults["robustness_thresholds"], "deflated_sharpe_gate_enabled", False)
    yield


@pytest.fixture(autouse=True)
def _pre_gate_plan_rules_in_tests(request, monkeypatch):
    """The existing gate tests pin the pre-plan rules: every gauntlet check blocks
    paper (the "Strict paper" door), the live gate uses the fixed forward floors,
    and paper has no pool cap. The 2026-10 gate plan changed all three defaults;
    tests of the new behaviour opt in with ``@pytest.mark.gate_plan_defaults``."""
    if request.node.get_closest_marker("gate_plan_defaults"):
        yield
        return
    import sys

    # Imported here, not looked up: the gauntlet workflow reads the door lazily,
    # so a test may reach it before anything imported forven.policy.
    import forven.policy  # noqa: F401

    defaults = sys.modules["forven.policy"].DEFAULT_PIPELINE_CONFIG
    _SEEN_PIPELINE_DEFAULTS[id(defaults)] = defaults
    for defaults in _SEEN_PIPELINE_DEFAULTS.values():
        if isinstance(defaults.get("paper_door"), dict):
            monkeypatch.setitem(defaults["paper_door"], "mode", "strict")
        if isinstance(defaults.get("paper_trading"), dict):
            monkeypatch.setitem(defaults["paper_trading"], "live_gate_mode", "fixed")
        if isinstance(defaults.get("paper_pool"), dict):
            for key in ("max_strategies", "max_per_market", "max_per_family", "auto_port_max"):
                monkeypatch.setitem(defaults["paper_pool"], key, 0)
    yield


def _clear_data_manager_caches() -> None:
    """Drop the Data Manager's short process-wide caches (consumer index, SLA
    policy, collector snapshot, readiness reports, fingerprints, storage
    inventory) and hand the next test a fresh DataManager singleton. Only
    modules a test already imported are touched.

    The singleton leaks between tests otherwise: its 60 s active-symbol cache
    answers the next test, and monkeypatching it through the ``data_manager``
    proxy leaves the original bound method behind as an instance attribute on
    undo, which shadows every later class-level patch."""
    import sys

    for module_name, clear in (
        ("forven.dataeng.consumers", "clear_consumer_cache"),
        ("forven.dataeng.sla", "clear_policy_cache"),
        ("forven.dataeng.contracts", "clear_caches"),
        ("forven.dataeng.fingerprint", "clear_cache"),
        ("forven.dataeng.storage", "invalidate_inventory"),
    ):
        module = sys.modules.get(module_name)
        if module is not None and hasattr(module, clear):
            getattr(module, clear)()
    collector = sys.modules.get("forven.dataeng.collector")
    if collector is not None and hasattr(collector, "invalidate_snapshot"):
        # No lake writes happened. Broadcasting a cross-worker invalidation
        # creates an empty database before the fixture can publish its image.
        collector.invalidate_snapshot(shared=False)
    manager_module = sys.modules.get("forven.data_manager")
    if manager_module is not None and hasattr(manager_module, "_stats_synced_at"):
        # A test that pins the telemetry in memory (_stats_loaded = True) must
        # not start following the stored snapshot because an earlier test in
        # this worker loaded one.
        manager_module._stats_synced_at = None
    get_manager = getattr(manager_module, "get_data_manager", None)
    if hasattr(get_manager, "cache_clear"):
        get_manager.cache_clear()


@pytest.fixture(autouse=True)
def _reset_data_manager_caches():
    """xdist runs many tests in one worker process: a consumer index or SLA
    snapshot built by one test (60 s / 15 s TTL) must never answer the next."""
    _clear_data_manager_caches()
    yield
    _clear_data_manager_caches()


@pytest.fixture(autouse=True)
def _reset_market_fetch_memos():
    """A shared candle fetch, remembered failure or Binance cooldown left by one
    test must not answer (or block) the next one's fetch."""
    import sys

    def _clear() -> None:
        volume = sys.modules.get("forven.live_liquidity")
        if volume is not None:
            volume._retry_after = 0.0
        scanner = sys.modules.get("forven.scanner")
        if scanner is not None:
            scanner._FETCH_MEMO.clear()
            if hasattr(scanner, "_clear_paper_flat_bar_bucket"):
                scanner._clear_paper_flat_bar_bucket()
        market_data = sys.modules.get("forven.market_data")
        if market_data is not None:
            market_data._BINANCE_COOLDOWN_UNTIL = 0.0

    _clear()
    yield
    _clear()


@pytest.fixture
def liquid_market(monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit, measured volume for tests of subsequent live checks."""
    monkeypatch.setattr("forven.live_liquidity._fetch_ctx", lambda asset: {"dayNtlVlm": "250000000"})


@pytest.fixture(autouse=True)
def _reset_funding_live_empty_memo():
    """A live funding fetch one test left empty must not make the next skip its own."""
    import sys

    module = sys.modules.get("forven.market_data")
    if module is not None:
        module._FUNDING_LIVE_EMPTY_AT.clear()
    yield
    module = sys.modules.get("forven.market_data")
    if module is not None:
        module._FUNDING_LIVE_EMPTY_AT.clear()


@pytest.fixture(autouse=True)
def _reset_kernel_walk_cache():
    """A paper kernel walk one test cached must not be served to the next."""
    import sys

    module = sys.modules.get("forven.scanner")
    if module is not None:
        module._KERNEL_WALK_CACHE.clear()
        module._clear_scanner_settings_memo()
        module._clear_enriched_frame_cache()
    yield
    module = sys.modules.get("forven.scanner")
    if module is not None:
        module._KERNEL_WALK_CACHE.clear()
        module._clear_scanner_settings_memo()
        module._clear_enriched_frame_cache()


@pytest.fixture(autouse=True)
def _preserve_native_duckdb_modules():
    """Re-seed duckdb's native ``sys.modules`` entries after each test.

    Several tests mock a module via ``patch.dict(sys.modules, {...})``. On exit
    ``patch.dict`` clears+restores the ENTIRE ``sys.modules`` to its enter-time
    snapshot — silently evicting any module imported *during* the context,
    including duckdb's native submodules (e.g. ``_duckdb._sqltypes``). ``_duckdb``
    is a single ``.pyd`` (not a package), so once those entries are evicted they
    cannot be re-imported ("'_duckdb' is not a package"), and every later test
    that touches duckdb fails with that error. This was a cross-file,
    order-dependent suite failure. We snapshot the duckdb-family entries before
    the test and restore any that got evicted afterwards.
    """
    import sys

    try:
        import duckdb  # noqa: F401 — registers the native submodules in sys.modules
    except Exception:
        yield
        return

    snapshot = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "duckdb" or name.startswith("duckdb.") or name == "_duckdb" or name.startswith("_duckdb.")
    }
    yield
    for name, mod in snapshot.items():
        sys.modules.setdefault(name, mod)


@pytest.fixture(autouse=True)
def _isolate_forven_home(tmp_path: Path) -> Iterator[Path]:
    with _isolated_profile(tmp_path) as home:
        yield home


@contextmanager
def _isolated_profile(tmp_path: Path) -> Iterator[Path]:
    """Point FORVEN_HOME to a temp dir so tests don't touch ~/.forven.

    Patches both config module AND db module references so get_db()
    connects to the temp DB, not the production one.
    """
    home = tmp_path / ".forven"
    home.mkdir()
    (home / "data").mkdir()
    (home / "workspace").mkdir()
    (home / "workspace" / "memory").mkdir()
    (home / "workspace" / "agents").mkdir()

    db_path = home / "forven.db"
    lab_db_path = home / "forven_lab.db"

    import forven.config as cfg
    import forven.db as db_mod
    import forven.workspace as workspace

    from forven import backups, secret_storage
    from forven.auth import store as auth_store

    # Imported path aliases are independent of cfg. A shared AUTH_FILE or key
    # cache lets one test's encrypted profile affect the next test or reset.
    legacy = tmp_path / "legacy" / "workspace"
    auth_file = home / "auth.json"
    env = {
        "FORVEN_HOME": str(home),
        "FORVEN_REPO_RESULTS_DIR": str(home / "repo-data-results"),
        "XDG_CONFIG_HOME": str(tmp_path / ".config"),
    }
    if os.name == "nt":
        env["LOCALAPPDATA"] = str(tmp_path / "local")
    secret_storage._reset_cache_for_tests()
    with (
        patch.dict(os.environ, env),
        patch.multiple(
            cfg, FORVEN_HOME=home, FORVEN_DB=db_path, FORVEN_LAB_DB=lab_db_path, AUTH_FILE=auth_file,
            CONFIG_FILE=home / "config.json", WORKSPACE_DIR=home / "workspace", LEGACY_WORKSPACE_DIR=legacy,
        ),
        patch.object(cfg, "DATA_DIR", home / "data", create=True),
        patch.multiple(backups, FORVEN_HOME=home, FORVEN_DB=db_path),
        patch.multiple(
            db_mod, FORVEN_DB=db_path, FORVEN_HOME=home, AUTH_FILE=auth_file,
            WORKSPACE_DIR=cfg.WORKSPACE_DIR, LEGACY_WORKSPACE_DIR=legacy,
        ),
        patch.multiple(workspace, WORKSPACE_DIR=cfg.WORKSPACE_DIR, LEGACY_WORKSPACE_DIR=legacy),
        patch.multiple(auth_store, AUTH_FILE=auth_file, LOCK_PATH=auth_file.with_suffix(".lock")),
        pytest.MonkeyPatch.context() as paths,
    ):
        api_core = sys.modules.get("forven.api_core")
        if api_core is not None:
            paths.setattr(api_core, "AUTH_FILE", auth_file)
            paths.setattr(api_core, "FORVEN_HOME", home)
        try:
            yield home
        finally:
            secret_storage._reset_cache_for_tests()


@pytest.fixture(scope="session")
def _empty_db_image(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """Build a verified, immutable starting database once per pytest worker."""
    from forven import db

    with _isolated_profile(tmp_path_factory.mktemp("schema")) as home:
        db.init_runtime_db()
        # Include every committed page before reading the private main file.
        with db.get_db() as conn:
            if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                pytest.fail("Could not checkpoint the test database template")
        return (home / "forven.db").read_bytes()


def _install_db_image(path: Path, image: bytes) -> bool:
    """Publish a private, complete SQLite file without replacing a racing writer."""
    if any(path.with_name(path.name + suffix).exists() for suffix in ("", "-wal", "-shm", "-journal")):
        return False
    # SQLite can initialize the WAL header as soon as it sees an empty file.
    # Stage a new copy per test, then expose it atomically and exclusively.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        staged.write(image)
    try:
        os.link(staged.name, path)
    except OSError:
        # A concurrent connection created the DB, or this filesystem cannot
        # create hard links. Let SQLite initialize the profile in either case.
        return False
    finally:
        Path(staged.name).unlink()
    return True


@pytest.fixture
def forven_db(_isolate_forven_home: Path, _empty_db_image: bytes) -> Path:
    """Give each test its own writable file, WAL, locks and runtime identity."""
    import forven.config as cfg
    import forven.db as db_mod

    db_path = _isolate_forven_home / "forven.db"
    assert db_path == cfg.FORVEN_DB == db_mod.FORVEN_DB
    if not _install_db_image(db_path, _empty_db_image):
        # Earlier fixtures can seed an existing database. Preserve it and run
        # the normal upgrade path, including backups and failure checks.
        db_mod.init_runtime_db()
    else:
        # Match init_runtime_db's per-file cache only for this verified copy.
        identity = db_mod._database_identity()
        assert identity is not None
        db_mod._INITIALIZED_DATABASES.add(identity)

    # Reset the once-per-process scheduler-bootstrap guard so each test's fresh DB
    # is re-seeded by get_scheduler()/_bootstrap_scheduler_jobs(); the module-level
    # flag otherwise persists across tests in the same process and skips seeding.
    try:
        import forven.api_core as _api_core
        _api_core._SCHEDULER_BOOTSTRAP_DONE = False
    except Exception:
        pass

    # The daemon caches the active coin list (read off its event loop).
    try:
        import forven.daemon as _daemon_mod
        _daemon_mod._reset_active_coins_cache()
    except Exception:
        pass

    # Drop the get_active() hydration cache: it is per-process and would
    # otherwise serve strategies hydrated from a PREVIOUS test's database.
    try:
        import forven.strategies.registry as _registry_mod
        _registry_mod.invalidate_active_cache()
    except Exception:
        pass

    return db_path


@pytest.fixture
def probation_context(forven_db, monkeypatch: pytest.MonkeyPatch):
    """Supply consent and passing validation in isolated lifecycle-writer tests."""
    from forven import probation
    from forven.db import get_db
    from tests.gauntlet_artifact_fixtures import seed_venue_comparison

    probation.set_automation({"auto_entry": True}, actor="test", confirm="PROBATION")
    monkeypatch.setattr(
        probation, "robustness_verdicts",
        lambda sid, tests, **kwargs: {name: {"status": "pass"} for name in tests},
    )

    def snapshot(sid: str) -> dict:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
        seed_venue_comparison(row["symbol"], row["timeframe"] or "1h")
        return {"version": probation.admission_version(row), "size": probation.knobs()["start_size_pct"], "bypassed": []}

    return snapshot


@pytest.fixture
def custom_parity_strategy() -> Iterator[tuple[str, type]]:
    """Exercise the real custom-module boundary using trusted, disposable code."""
    import importlib
    import sys
    import uuid
    from pathlib import Path

    from forven.sandbox import strategy_worker
    from forven.strategies import custom, registry

    name = "parity_fixture_" + uuid.uuid4().hex
    source = Path(__file__).parent / "fixtures" / "parity_strategy.py"
    target = Path(custom.__file__).parent / f"{name}.py"
    module_key = f"forven.strategies.custom.{name}"
    text = source.read_text(encoding="utf-8").replace("parity_fixture_type", name)
    with target.open("x", encoding="utf-8") as handle:
        handle.write(text)
    try:
        importlib.invalidate_caches()
        module = importlib.import_module(module_key)
        registry.register_type(name, module.STRATEGY_CLASS)
        strategy_worker._reset_worker()
        yield name, module.STRATEGY_CLASS
    finally:
        strategy_worker._reset_worker()
        registry._TYPE_MAP.pop(name, None)
        sys.modules.pop(module_key, None)
        if hasattr(custom, name):
            delattr(custom, name)
        target.unlink(missing_ok=True)
        Path(importlib.util.cache_from_source(str(target))).unlink(missing_ok=True)
        importlib.invalidate_caches()
