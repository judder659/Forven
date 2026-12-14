"""Shared fixtures for Forven/Forven tests."""

import asyncio
import os
import tempfile
from unittest.mock import patch

# Enable feature-flagged modules for testing (must be set before forven.api import)
os.environ.setdefault("FORVEN_ENABLE_REGIME_LAB", "1")

# COLLECTION-TIME isolation (audit M-5): the per-test fixture below patches
# FORVEN_HOME only while a test runs, but pytest collection imports every test
# module first — and module-level imports (e.g. forven.ai's model-routing
# snapshot) open the DB at import time. Without this, collecting the suite on
# an operator machine connects to (and can create) the LIVE ~/.forven/forven.db
# while the app is trading. Point FORVEN_HOME at a throwaway dir before any
# forven import; an explicit operator-provided FORVEN_HOME is respected.
if not os.environ.get("FORVEN_HOME"):
    os.environ["FORVEN_HOME"] = tempfile.mkdtemp(prefix="forven_pytest_home_")

# Captured before any forven.api import: importing that module on Windows swaps
# the global asyncio policy to the Selector loop (for API socket stability),
# which cannot spawn subprocesses. Hold the process default so we can restore it
# after each test and keep the side effect from leaking into subprocess-based
# asyncio tests (e.g. the MCP client) that run later in the session.
_DEFAULT_EVENT_LOOP_POLICY = asyncio.get_event_loop_policy()

import pytest


@pytest.fixture(autouse=True)
def _restore_event_loop_policy():
    yield
    asyncio.set_event_loop_policy(_DEFAULT_EVENT_LOOP_POLICY)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "dsr_gate_default: keep the deflated-Sharpe gate at its production default (on)",
    )
    config.addinivalue_line(
        "markers",
        "gate_plan_defaults: keep the 2026-10 gate plan's production defaults (research "
        "paper door, sequential live gate, capped paper pool)",
    )


# Every DEFAULT_PIPELINE_CONFIG dict seen so far: one test reloads forven.policy,
# and modules that imported the name earlier keep the pre-reload dict.
_SEEN_PIPELINE_DEFAULTS: dict[int, dict] = {}


@pytest.fixture(autouse=True)
def _dsr_gate_off_in_tests(request, monkeypatch):
    """Gate tests build minimal fixtures (often no backtest row), and the
    deflated-Sharpe gate, on in production since the 2026-10 readiness review,
    would block all of them with dsr_unavailable before the check under test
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
        ("forven.dataeng.collector", "invalidate_snapshot"),
        ("forven.dataeng.contracts", "clear_caches"),
        ("forven.dataeng.fingerprint", "clear_cache"),
        ("forven.dataeng.storage", "invalidate_inventory"),
    ):
        module = sys.modules.get(module_name)
        if module is not None and hasattr(module, clear):
            getattr(module, clear)()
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
        scanner = sys.modules.get("forven.scanner")
        if scanner is not None:
            scanner._FETCH_MEMO.clear()
        market_data = sys.modules.get("forven.market_data")
        if market_data is not None:
            market_data._BINANCE_COOLDOWN_UNTIL = 0.0

    _clear()
    yield
    _clear()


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
def _isolate_forven_home(tmp_path):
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

    orig_home = cfg.FORVEN_HOME
    orig_cfg_db = cfg.FORVEN_DB
    orig_lab_db = cfg.FORVEN_LAB_DB
    orig_config = cfg.CONFIG_FILE
    orig_data = getattr(cfg, "DATA_DIR", None)
    orig_workspace = getattr(cfg, "WORKSPACE_DIR", None)
    orig_db_ref = db_mod.FORVEN_DB

    # The checkout's data/results is real data (saved backtest trade lists).
    # Point it at the temp home too, so no test can write to or empty it.
    repo_results = home / "repo-data-results"
    with patch.dict(
        os.environ,
        {"FORVEN_HOME": str(home), "FORVEN_REPO_RESULTS_DIR": str(repo_results)},
    ):
        cfg.FORVEN_HOME = home
        cfg.FORVEN_DB = db_path
        cfg.FORVEN_LAB_DB = lab_db_path
        cfg.CONFIG_FILE = home / "config.json"
        cfg.DATA_DIR = home / "data"
        cfg.WORKSPACE_DIR = home / "workspace"
        # Critical: patch the db module's own reference too
        db_mod.FORVEN_DB = db_path

        # Reset deletes via db and restores via workspace. Both modules import
        # their own paths, which can otherwise outlive a previous test's home.
        legacy = tmp_path / "legacy" / "workspace"
        with (
            patch.object(cfg, "LEGACY_WORKSPACE_DIR", legacy),
            patch.object(db_mod, "WORKSPACE_DIR", cfg.WORKSPACE_DIR),
            patch.object(db_mod, "LEGACY_WORKSPACE_DIR", legacy),
            patch.object(workspace, "WORKSPACE_DIR", cfg.WORKSPACE_DIR),
            patch.object(workspace, "LEGACY_WORKSPACE_DIR", legacy),
        ):
            yield home

        cfg.FORVEN_HOME = orig_home
        cfg.FORVEN_DB = orig_cfg_db
        cfg.FORVEN_LAB_DB = orig_lab_db
        cfg.CONFIG_FILE = orig_config
        if orig_data is not None:
            cfg.DATA_DIR = orig_data
        if orig_workspace is not None:
            cfg.WORKSPACE_DIR = orig_workspace
        db_mod.FORVEN_DB = orig_db_ref


@pytest.fixture
def forven_db(tmp_path):
    """Initialize the isolated Forven SQLite DB with schema."""
    import forven.config as cfg
    import forven.db as db_mod

    db_path = cfg.FORVEN_DB
    # Ensure db module also points here (should already via _isolate_forven_home)
    db_mod.FORVEN_DB = db_path

    from forven.db import init_db
    init_db()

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
def probation_context(forven_db):
    """Snapshot the paper row for tests that call the lifecycle writer directly."""
    from forven import probation
    from forven.db import get_db

    def snapshot(sid):
        with get_db() as conn:
            row = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
        return {"version": probation.admission_version(row), "size": probation.knobs()["start_size_pct"], "bypassed": []}

    return snapshot
