"""SQLite database — single source of truth for all Forven state."""

import hashlib
import json
import importlib
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from uuid import uuid4

from filelock import FileLock

from forven.util import assert_db_access_allowed as _assert_db_access_allowed
from forven.config import (
    AUTH_FILE,
    FORVEN_DB,
    FORVEN_HOME,
    LEGACY_WORKSPACE_DIR,
    WORKSPACE_DIR,
    ensure_dirs,
)
from forven.roster import (
    DEPRECATED_AGENT_IDS,
    is_experiment_review,
    REVIEW_TASK_TYPE,
    SKEPTIC_ID,
    retired_builtin_identity,
    LEGACY_REVIEW_STAGES,
    RETIRED_OWNER_SUCCESSORS as _RETIRED_OWNER_SUCCESSORS,
    STAGE_OWNER_GUARD as _STAGE_TO_OWNER_FOR_LOCK,
    STAGE_TO_AGENT as _STAGE_TO_AGENT,
    VALID_APPROVAL_OWNERS as _VALID_APPROVAL_OWNERS,
    normalize_agent_id as _normalize_agent_id_for_lock,
    normalize_stage_key as _normalize_stage_for_lock,
)

# Both 0.6 and 0.7 used 28 despite differences in indexes. The GA boundary
# records the first upgrade protected before bulk and named migrations alike.
SCHEMA_VERSION = 29
_REVIEW_REVALIDATION = "Legacy review is not live approval. Revalidate the strategy through Quick Screen."
DEFAULT_ID_WIDTH = 5
ID_WIDTH_BY_PREFIX = {
    "E": 4,
}
log = logging.getLogger("forven.db")
_DB_DIRS_READY: set[tuple[str, str, str]] = set()
_KV_READ_LOCAL = threading.local()
_KV_WRITE_LOCAL = threading.local()
_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DATABASES: set[tuple[str, int, int, int]] = set()


def _database_identity() -> tuple[str, int, int, int] | None:
    try:
        path = Path(FORVEN_DB).resolve()
        stat = path.stat()
    except OSError:
        return None
    return str(path), os.getpid(), stat.st_dev, stat.st_ino


def ensure_db_initialized() -> None:
    """Initialize a runtime's database once; explicit init_db still repairs it.

    Repeating the bulk migration from every scanner pass rewrites historical
    records under SQLite's sole writer lock. File identity detects replacement;
    a fresh process or a failed initialization must initialize again.
    """
    _assert_db_access_allowed()
    identity = _database_identity()
    if identity is not None and identity in _INITIALIZED_DATABASES:
        return
    with _DB_INIT_LOCK:
        identity = _database_identity()
        if identity is None or identity not in _INITIALIZED_DATABASES:
            init_runtime_db()


def _connect_db(timeout: float, isolation_level: str | None = "") -> sqlite3.Connection:
    """Initialize directories once per DB location, not on every KV read."""
    _assert_db_access_allowed()
    key = (str(FORVEN_DB), str(FORVEN_HOME), str(WORKSPACE_DIR))
    if key not in _DB_DIRS_READY:
        ensure_dirs()
    try:
        conn = sqlite3.connect(str(FORVEN_DB), timeout=timeout, isolation_level=isolation_level)
    except sqlite3.OperationalError as exc:
        # Recover if a previously initialized directory was removed externally.
        if "unable to open database file" not in str(exc).lower():
            raise
        ensure_dirs()
        conn = sqlite3.connect(str(FORVEN_DB), timeout=timeout, isolation_level=isolation_level)
    _DB_DIRS_READY.add(key)
    return conn


@contextmanager
def kv_read_scope(*, connection: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
    """Reuse a connection for synchronous KV reads in one diagnostic request.

    This caches no values, opens no explicit read transaction, and never reuses
    the connection for writes. An explicitly supplied connection stays owned
    by its caller. Thread-local storage preserves SQLite affinity.
    """
    _assert_db_access_allowed()
    previous = getattr(_KV_READ_LOCAL, "connection", None)
    if previous is not None and connection is None:
        yield previous
        return
    with (get_db() if connection is None else nullcontext(connection)) as conn:
        _KV_READ_LOCAL.connection = conn
        try:
            yield conn
        finally:
            _KV_READ_LOCAL.connection = previous


FACTORY_RESET_CATEGORIES = {
    "pipeline_data": {
        "label": "Pipeline & Strategies",
        "description": "All strategies, stage transitions, container counters, archived strategies, and approvals",
        "default_keep": False,
        "tables": ["strategies", "strategy_events", "strategy_recovery_state", "strategy_recovery_events", "archived_strategies", "approvals", "strategy_candidates", "backtest_runs", "backtest_results", "backtest_result_trash", "gauntlet_workflows", "gauntlet_steps", "gauntlet_artifacts", "gauntlet_events", "hypotheses", "hypothesis_artifacts", "data_gaps", "data_gap_links"],
        "counter_reset": True,
        "results_dir": True,
    },
    "agent_task_history": {
        "label": "Agent Tasks & Audit",
        "description": "All agent task history, tool call audit logs, and legacy tasks",
        "default_keep": False,
        "tables": ["agent_tasks", "task_audit_log", "tasks"],
    },
    "trade_history": {
        "label": "Trade History",
        "description": "All trade records, portfolio positions, slippage audits, and decay audits",
        "default_keep": False,
        "tables": ["trades", "portfolio_positions", "trade_slippage_audit", "strategy_decay_audit"],
    },
    "activity_log": {
        "label": "Activity Log",
        "description": "System activity and event logs",
        "default_keep": False,
        "tables": ["activity_log", "notifications", "notification_deliveries"],
    },
    "ai_memory": {
        "label": "AI Memory",
        "description": "Workspace memory files (LESSONS.md, evolution_journal.md)",
        "default_keep": False,
        "tables": [],
        "files": True,
    },
    "scheduler_jobs": {
        "label": "Scheduler State",
        "description": "Reset scheduler job timers and error state (keeps job definitions)",
        "default_keep": False,
        "tables": [],
        "scheduler_reset": True,
    },
    "settings": {
        "label": "Settings",
        "description": "All configuration settings (exchange, trading, risk, etc.)",
        "default_keep": False,
        "tables": [],
        "kv_namespaces": ["settings"],
    },
    "credentials": {
        "label": "API Keys & Credentials",
        "description": "Exchange API keys, AI provider tokens, and auth credentials",
        "default_keep": True,
        "tables": [],
        "kv_namespaces": ["secrets", "api-keys"],
        "auth_file": True,
    },
    "system_docs": {
        "label": "Workspace Documents",
        "description": "AI personality, identity, user profile, agent docs, and tool docs",
        "default_keep": False,
        "tables": [],
        "workspace_files": True,
    },
}

_FACTORY_RESET_KV_KEYS = {
    "settings": (
        "forven:settings",
        "forven:pipeline:settings",
        "forven:model-routing",
    ),
    "secrets": (
        "forven:settings:secrets",
    ),
    "api-keys": (
        "forven:settings:api-keys",
    ),
}

_FACTORY_RESET_MEMORY_FILES = ("LESSONS.md", "evolution_journal.md")
_FACTORY_RESET_SYSTEM_DOCS = ("SOUL.md", "IDENTITY.md", "USER.md", "AGENTS.md", "TOOLS.md")

STRATEGY_RECOVERY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS strategy_recovery_state (
    strategy_id TEXT PRIMARY KEY REFERENCES strategies(id) ON DELETE CASCADE,
    recovery_kind TEXT NOT NULL DEFAULT 'phantom_backtest',
    status TEXT NOT NULL DEFAULT 'idle',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    replay_count INTEGER NOT NULL DEFAULT 0,
    repair_count INTEGER NOT NULL DEFAULT 0,
    last_detected_at TEXT,
    last_started_at TEXT,
    last_finished_at TEXT,
    last_error TEXT,
    active_task_id TEXT,
    active_agent_task_id TEXT,
    cooldown_until TEXT,
    healed_result_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS strategy_recovery_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL REFERENCES strategies(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    event_status TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_strategy_recovery_state_status ON strategy_recovery_state (status);
CREATE INDEX IF NOT EXISTS idx_strategy_recovery_events_strategy_id ON strategy_recovery_events (strategy_id);
CREATE INDEX IF NOT EXISTS idx_strategy_recovery_events_created_at ON strategy_recovery_events (created_at);
"""

_PHANTOM_RECOVERY_STATUSES = frozenset(
    {
        "idle",
        "replay_running",
        "repair_pending",
        "repair_running",
        "final_retry_running",
        "exhausted",
        "healed",
    }
)

_PHANTOM_RECOVERY_CLAIM_STATUSES = frozenset(
    {
        "replay_running",
        "repair_pending",
        "repair_running",
        "final_retry_running",
    }
)

_PHANTOM_RECOVERY_TERMINAL_STATUSES = frozenset(
    {
        "healed",
        "exhausted",
    }
)
_PHANTOM_RECOVERY_INLINE_ELIGIBLE_STAGES = frozenset(
    {
        "backtesting",
        "gauntlet",
    }
)


def _normalize_approval_owner(value: str | None) -> str | None:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    # Retired owners (incl. execution-trader) carry forward to their successor.
    normalized = _RETIRED_OWNER_SUCCESSORS.get(normalized, normalized)
    return normalized if normalized in _VALID_APPROVAL_OWNERS else None


def normalize_agent_visibility(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    if normalized == "internal":
        return "internal"
    return "visible"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_prefixed_id(prefix: str, value: int) -> str:
    """Format canonical prefixed IDs with per-prefix zero-padding rules."""
    normalized = str(prefix or "").strip().upper()
    if not normalized:
        raise ValueError("prefix is required")
    numeric = int(value)
    if numeric <= 0:
        raise ValueError(f"value must be positive: {value}")
    width = int(ID_WIDTH_BY_PREFIX.get(normalized, DEFAULT_ID_WIDTH))
    return f"{normalized}{numeric:0{width}d}"


def _extract_numeric_suffix(value: str | None, expected_prefix: str | None = None) -> int | None:
    """Extract trailing digits from IDs like S00012 / B0012 / foo-S0003."""
    text = str(value or "").strip()
    if not text:
        return None
    match = re.search(r"([A-Za-z]+)?(\d+)$", text)
    if not match:
        return None
    prefix = str(match.group(1) or "").upper()
    if expected_prefix:
        normalized_expected = str(expected_prefix).strip().upper()
        if prefix != normalized_expected:
            return None
    try:
        parsed = int(match.group(2))
    except Exception:
        return None
    return parsed if parsed > 0 else None


def _normalize_name_token(value: str | None, fallback: str) -> str:
    token = re.sub(r"[^A-Za-z0-9]+", "_", str(value or "").strip().upper()).strip("_")
    return token or fallback


def _strategy_asset_token(symbol: str | None) -> str:
    raw = str(symbol or "").strip().upper()
    if not raw:
        return "GENERIC"
    parts = re.split(r"[/:\\\s\-_]+", raw)
    for part in parts:
        clean = _normalize_name_token(part, "")
        if clean:
            return clean
    return "GENERIC"


_KNOWN_QUOTE_CURRENCIES = ("USDT", "USDC", "USD", "BUSD", "BTC", "ETH", "DAI", "FDUSD")


def _repair_symbol_format(candidate: str) -> str | None:
    """Repair common symbol corruption patterns; return None if irreparable.

    Delegates to :func:`forven.symbols.normalize_symbol`, the one shared
    normaliser. It handles trailing timeframe suffixes (``ETH/USDT_15M``),
    leaked dataset ids (``DATASET-SUI/USDT``, ``dataset-3-ETH/USDT-4h``) and
    bare bases (``FIL`` -> ``FIL/USDT``), and rejects bases that are not coin
    tickers (``1/USDT``, ``1H``) and unknown quotes.
    """
    text = (candidate or "").strip().upper()
    if not text or text == "GENERIC":
        return None
    from forven.symbols import normalize_symbol

    check = normalize_symbol(text)
    return check.symbol if check.ok else None


def normalize_strategy_symbol_strict(symbol: str | None, params: dict | None = None) -> str | None:
    """Like :func:`_normalize_strategy_symbol` but with NO last-resort default:
    returns None when neither the symbol nor any params fallback repairs into a
    canonical pair. Used by creation paths to REJECT fabricated symbols instead
    of silently rerouting the strategy to BTC/USDT (SYMBOL-1 — a placeholder
    like ``HIP3-WRPROXYPLACEHOLDER`` was accepted, rewritten to BTC/USDT in the
    DB while the API echoed the original, and backtested against a substrate
    the hypothesis explicitly disclaimed)."""
    primary = str(symbol or "").strip().upper()
    if primary and primary != "GENERIC":
        repaired = _repair_symbol_format(primary)
        if repaired:
            return repaired

    payload = params if isinstance(params, dict) else {}
    fallback_keys = ("_asset", "asset", "symbol", "pair")
    for key in fallback_keys:
        value = str(payload.get(key) or "").strip().upper()
        if value and value != "GENERIC":
            repaired = _repair_symbol_format(value)
            if repaired:
                return repaired

    assets = payload.get("assets")
    candidates: list[str] = []
    if isinstance(assets, list):
        candidates = [str(item or "").strip().upper() for item in assets]
    elif isinstance(assets, str):
        candidates = [assets.strip().upper()]
    for value in candidates:
        if value and value != "GENERIC":
            repaired = _repair_symbol_format(value)
            if repaired:
                return repaired
    return None


def _normalize_strategy_symbol(symbol: str | None, params: dict | None = None) -> str:
    """Resolve symbol into a non-empty, non-GENERIC value for container creation.

    Also applies :func:`_repair_symbol_format` to every candidate so corrupt
    formats (timeframe-suffixed pairs, bare base assets) cannot enter the
    strategies table — those propagate into the keepalive collectors and
    produce 0-trade backtests indefinitely.
    """
    strict = normalize_strategy_symbol_strict(symbol, params)
    if strict:
        return strict

    # Deterministic last-resort fallback. Keeps containers from being created
    # with placeholder GENERIC symbols, but emits a debug log so we can spot
    # callers that dropped the symbol entirely.
    log = logging.getLogger(__name__)
    log.debug(
        "_normalize_strategy_symbol: no usable candidate (raw=%r params=%r); using BTC/USDT",
        symbol, params,
    )
    return "BTC/USDT"


def _normalize_strategy_type_token(type_: str | None) -> str:
    token = _normalize_name_token(type_, "STRATEGY")
    if token in {"GENERIC", "BACKTEST", "BACKTESTING"}:
        return "STRATEGY"
    return token


def build_strategy_container_name(symbol: str | None, type_: str | None, strategy_id: str) -> str:
    """Generate canonical container names: {ASSET}-{TYPE}-{ID}."""
    asset_token = _strategy_asset_token(symbol)
    type_token = _normalize_strategy_type_token(type_)
    normalized_id = str(strategy_id or "").strip().upper()
    return f"{asset_token}-{type_token}-{normalized_id}"


def _repair_strategy_generic_placeholders(conn: sqlite3.Connection, now_iso: str) -> None:
    """Normalize legacy strategy rows that still carry generic placeholders."""
    rows = conn.execute(
        """
        SELECT id, name, type, symbol, params
        FROM strategies
        WHERE UPPER(TRIM(COALESCE(name, ''))) LIKE 'GENERIC-%'
           OR TRIM(COALESCE(symbol, '')) = ''
           OR UPPER(TRIM(COALESCE(symbol, ''))) = 'GENERIC'
        """
    ).fetchall()

    for row in rows:
        strategy_id = str(row["id"] or "").strip()
        if not strategy_id:
            continue

        params = _parse_json_value(row["params"])
        if not isinstance(params, dict):
            params = {}

        existing_symbol = str(row["symbol"] or "").strip().upper()
        resolved_symbol = _normalize_strategy_symbol(existing_symbol, params)
        existing_name = str(row["name"] or "").strip()

        if existing_name.upper().startswith("GENERIC-") or not existing_name:
            resolved_name = build_strategy_container_name(
                symbol=resolved_symbol,
                type_=str(row["type"] or ""),
                strategy_id=strategy_id,
            )
        else:
            resolved_name = existing_name

        if resolved_symbol == existing_symbol and resolved_name == existing_name:
            continue

        conn.execute(
            "UPDATE strategies SET symbol = ?, name = ?, updated_at = ? WHERE id = ?",
            (resolved_symbol, resolved_name, now_iso, strategy_id),
        )


@contextmanager
def _configured_db_connection(
    timeout: float, *, immediate: bool = False, best_effort: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Own the handle through setup, transaction completion and failed acquisition."""
    _assert_db_access_allowed()
    isolation = None if immediate else ""
    with closing(_connect_db(timeout=timeout, isolation_level=isolation)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if best_effort:
            conn.execute(f"PRAGMA busy_timeout={max(1, int(timeout * 1000))}")
        # A restore can replace the file or reset its journal mode in place.
        # SQLite preserves WAL on reopen, but a cached path cannot prove it.
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError as exc:
            if "database is locked" not in str(exc).lower() and "database is busy" not in str(exc).lower():
                raise
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA wal_autocheckpoint=1000")
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    """Get a database connection with WAL mode and foreign keys."""
    with _configured_db_connection(60) as conn:
        yield conn


@contextmanager
def get_db_best_effort(timeout_seconds: float = 0.25) -> Iterator[sqlite3.Connection]:
    """Get a short-timeout SQLite connection for non-critical writes.

    Use this only for telemetry/state writes where dropping an update is better
    than blocking an async loop behind SQLite contention.
    """
    with _configured_db_connection(max(float(timeout_seconds), 0.0), best_effort=True) as conn:
        yield conn


@contextmanager
def get_db_immediate(*, timeout_seconds: float = 60.0) -> Iterator[sqlite3.Connection]:
    """Get a DB connection that opens a BEGIN IMMEDIATE transaction upfront.

    H-D4: use for state-machine transitions where a read-then-write pattern
    would otherwise allow two concurrent callers to race the upgrade from
    read to write lock. An IMMEDIATE txn grabs the RESERVED lock on entry
    so the second caller blocks cleanly on busy_timeout rather than
    hitting SQLITE_BUSY after partial reads.

    Use sparingly — an IMMEDIATE txn serializes writers, so it should wrap
    only the critical section that must be atomic. A caller with a shorter
    shutdown deadline can bound its wait without changing other connections.
    """
    with _configured_db_connection(max(float(timeout_seconds), 0.0), immediate=True) as conn:
        yield conn


def checkpoint_wal(mode: str = "TRUNCATE") -> tuple[int, int, int]:
    """Force a WAL checkpoint and return (busy, log_pages, checkpointed_pages).

    Use mode="PASSIVE" for non-blocking checkpoint, "TRUNCATE" for full
    reclamation. Call from a daily maintenance job to keep WAL bounded.
    """
    valid_modes = {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}
    if mode.upper() not in valid_modes:
        raise ValueError(f"checkpoint mode must be one of {valid_modes}")
    with get_db() as conn:
        row = conn.execute(f"PRAGMA wal_checkpoint({mode.upper()})").fetchone()
    busy = int(row[0]) if row else 0
    log_pages = int(row[1]) if row else 0
    checkpointed = int(row[2]) if row else 0
    return busy, log_pages, checkpointed


def backup_db(destination: str | Path) -> Path:
    """Create a consistent backup snapshot of the SQLite database.

    Uses sqlite3's backup API which holds a read-lock during copy and
    handles WAL pages atomically. Safe to call while the app is running.
    """
    _assert_db_access_allowed()
    source = Path(FORVEN_DB).resolve(strict=True)
    target = Path(destination)
    if target.exists() and source.samefile(target):
        raise ValueError("Choose a backup destination different from the source database")
    target.parent.mkdir(parents=True, exist_ok=True)
    # A default connection silently creates an empty source after a move,
    # mount failure or deletion. Never publish it over the last good backup.
    src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        if not src.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
            raise sqlite3.DatabaseError("Backup source contains no tables. Check the active profile.")
        dst = sqlite3.connect(str(target), timeout=30)
        try:
            src.backup(dst)
            # Online backup copies pages. It can succeed with damaged data,
            # so check the copy before managed retention can trust it.
            if dst.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                raise sqlite3.DatabaseError("Backup failed SQLite quick_check. Preserve the source and prior copies.")
        finally:
            dst.close()
    finally:
        src.close()
    return target


def _is_sqlite_lock_error(exc: Exception) -> bool:
    message = str(exc or "").strip().lower()
    return isinstance(exc, sqlite3.OperationalError) and (
        "database is locked" in message or "database is busy" in message
    )


SCHEMA_MIGRATION_FAILED_KV_KEY = "schema_migration_failed"


def _record_schema_migration_failures(
    conn: sqlite3.Connection, failures: list[dict]
) -> None:
    """Persist (or clear) the loud schema-migration failure flag (B-21).

    Written on the caller's open connection because init_db holds the write
    transaction; opening a second writer here would block on the SQLite lock.
    """
    try:
        if failures:
            payload = {"failures": failures, "at": _now()}
            conn.execute(
                "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
                (SCHEMA_MIGRATION_FAILED_KV_KEY, json.dumps(payload), _now()),
            )
            log_activity(
                "error",
                "db.init_db",
                "Schema migration failure(s): "
                + ", ".join(str(f.get("migration")) for f in failures)
                + " — runtime startup requires a successful retry. "
                f"Details in kv key '{SCHEMA_MIGRATION_FAILED_KV_KEY}'.",
                payload,
                conn=conn,
            )
        else:
            conn.execute(
                "DELETE FROM kv WHERE key = ?", (SCHEMA_MIGRATION_FAILED_KV_KEY,)
            )
    except Exception:
        log.exception("Failed to record schema-migration failure flag.")


def _snapshot_before_pending_migrations(path: Path) -> None:
    """Inspect the previous schema without changing journal mode or creating any tables."""
    from forven.migrations import pending_migrations

    if not path.exists():
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=60)) as source:
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables:
            return  # First install. There is no data to preserve yet.
        version = 0
        if "schema_version" in tables:
            version = source.execute("SELECT max(version) FROM schema_version").fetchone()[0]
            if not isinstance(version, int) or version < 0:
                raise RuntimeError("Cannot verify the database version. Restore a compatible backup before retrying.")
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema {version} is newer than supported schema {SCHEMA_VERSION}. "
                    "Use the matching Forven version or restore its earlier backup into a separate profile."
                )
        # An old installation can have retired migration names. Only currently
        # required and unapplied names matter. Do not create the tracker here.
        pending = pending_migrations(source) if "schema_migrations" in tables else ["migration tracking"]
        if version == SCHEMA_VERSION and not pending:
            return

    from forven.backups import InsufficientBackupSpace, RemoteBackupError, create_managed_db_backup

    try:
        target = create_managed_db_backup("pre-migration", backup_root=FORVEN_HOME / "backups" / "database")
    except RemoteBackupError as exc:
        raise RuntimeError(f"Upgrade paused before migration. {exc}") from None
    except InsufficientBackupSpace as exc:
        raise RuntimeError(f"Upgrade paused before migration. Free space for a verified backup. {exc}") from exc
    except Exception as exc:
        raise RuntimeError(
            "Upgrade paused before migration because the database backup failed. "
            "Check disk space, permissions and database integrity, then retry."
        ) from exc
    log.info("Saved database backup %s before upgrading schema %d to %d (%d pending migrations).",
             Path(target).name, version, SCHEMA_VERSION, len(pending))


_NAMED_MIGRATION_BUSY_ATTEMPTS = 4
_NAMED_MIGRATION_BUSY_BACKOFF_SECONDS = 0.25


_WORKER_SCHEMA_KEY = "runtime:verified_schema"


def _schema_receipt(conn: sqlite3.Connection, path: Path) -> str | None:
    """Bind successful migration to this file, the migration code and actual DDL."""
    from forven.migrations import MIGRATIONS

    identity = _database_identity()
    if not identity or identity[0] != str(path) or not identity[-1]:
        return None
    package = Path(__file__).parent
    digest = hashlib.sha256()
    try:
        for filename in ("db.py", "migrations.py", "gauntlet/store.py", "portfolio/schema.py"):
            digest.update((package / filename).read_bytes())
    except OSError:  # A sourceless installation can always run the full checks.
        return None
    ddl = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")
    digest.update(json.dumps([tuple(row) for row in ddl]).encode())
    digest.update(json.dumps([identity[0], *identity[2:], SCHEMA_VERSION, [m.name for m in MIGRATIONS]]).encode())
    return digest.hexdigest()


def _reuse_worker_schema(path: Path, *, worker: bool) -> bool:
    """Called under the migration lock, after the pre-upgrade snapshot check.

    A worker can observe a completed migration without competing for the
    SQLite writer. Invalidate the receipt *before* any repair, including
    explicit initialization, so a crash or busy retry cannot certify it.
    """
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=60)) as conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv'").fetchone():
            return False
        rows = dict(conn.execute("SELECT key,value FROM kv WHERE key IN (?,?)",
                                 (_WORKER_SCHEMA_KEY, SCHEMA_MIGRATION_FAILED_KV_KEY)))
        if _WORKER_SCHEMA_KEY not in rows:
            return False
        if worker and isinstance(rows[_WORKER_SCHEMA_KEY], str) and SCHEMA_MIGRATION_FAILED_KV_KEY not in rows:
            from forven.migrations import is_applied, pending_migrations

            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if ({"schema_version", "schema_migrations"} <= tables
                    and conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == SCHEMA_VERSION
                    and is_applied(conn, f"legacy_bulk_v{SCHEMA_VERSION}")
                    and not pending_migrations(conn)
                    and rows[_WORKER_SCHEMA_KEY] == _schema_receipt(conn, path)):
                return True
    with get_db() as conn:
        conn.execute("DELETE FROM kv WHERE key=?", (_WORKER_SCHEMA_KEY,))
    return False


def init_db(*, reuse_verified: bool = False) -> None:
    """Serialize upgrade checks through migration so processes share one verified snapshot."""
    from forven.backups import MAX_UPGRADE_BACKUP_SECONDS

    _assert_db_access_allowed()
    path = Path(FORVEN_DB).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Allow one sibling to finish the verified snapshot and apply migrations.
    # A worker timing out here stops all workers.
    with FileLock(path.with_name(f".{path.name}.migration.lock"), timeout=MAX_UPGRADE_BACKUP_SECONDS + 180, mode=0o600):
        identity = _database_identity()
        if identity is not None:
            _INITIALIZED_DATABASES.discard(identity)
        _snapshot_before_pending_migrations(path)
        if _reuse_worker_schema(path, worker=reuse_verified) and identity is not None:
            _INITIALIZED_DATABASES.add(identity)
            return
        _initialize_schema(worker=reuse_verified)


def init_runtime_db(*, worker: bool = False) -> None:
    """Run migrations and require completion before launching any workers.

    The diagnostic init_db path records errors and allows inspection of a
    partially upgraded database. Exhausted busy retries do not set a failure
    flag, so require the positive, file-specific completion marker instead.
    """
    if worker:
        init_db(reuse_verified=True)
    else:
        init_db()
    identity = _database_identity()
    if identity is None or identity not in _INITIALIZED_DATABASES:
        raise RuntimeError(
            "Database schema upgrade is incomplete. Stop other Forven writers, "
            "check the migration log and retry startup before running any jobs."
        )


def _initialize_schema(*, worker: bool = False) -> None:
    # B-21: preserve a persistent kv flag and activity log for diagnosis.
    # The named-migration step is additionally wrapped in a SAVEPOINT so
    # a mid-migration failure cannot leave half-applied DML that get_db's
    # clean-exit commit would silently persist.
    failures: list[dict] = []
    ready = True
    with get_db() as conn:
        conn.executescript(SCHEMA_SQL)
        _run_migrations(conn)
        conn.executescript(POST_MIGRATION_INDEXES_SQL)
        _run_post_index_migrations(conn)
        # No SAVEPOINT here: init_gauntlet_schema uses executescript, which
        # commits the pending transaction (destroying any savepoint) and
        # auto-commits each statement. Its DDL is all idempotent
        # CREATE-IF-NOT-EXISTS, so a partial run is retried on the next boot;
        # the kv flag below makes the failure visible in the meantime.
        try:
            from forven.gauntlet.store import init_gauntlet_schema
            init_gauntlet_schema(conn)
        except Exception as exc:
            log.exception("Schema migration failed: gauntlet_schema_init")
            failures.append(
                {
                    "migration": "gauntlet_schema_init",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        # H-D3: record the legacy bulk migration in the named-migrations
        # tracking table so operators can see what's been applied, then run
        # any new-style migrations registered in forven.migrations.
        # A busy error here is usually SQLITE_BUSY_SNAPSHOT: another connection
        # wrote after this one's read snapshot began, so the upgrade to a write
        # lock fails at once whatever the busy timeout. A fresh transaction gets
        # a fresh snapshot, so retry a few times before deferring. Deferring left
        # a new database without the new columns until the next init (the
        # Windows nightly failed on "no column named parent_strategy_id").
        for attempt in range(1, _NAMED_MIGRATION_BUSY_ATTEMPTS + 1):
            conn.execute("SAVEPOINT named_migrations")
            retry = False
            try:
                from forven.migrations import apply_pending, record_applied
                record_applied(conn, f"legacy_bulk_v{SCHEMA_VERSION}")
                apply_pending(conn)
            except Exception as exc:
                # Roll back the failing migration's partial DML (and any
                # migrations applied in this same batch — they re-apply on the
                # next boot; the named-migration design relies on idempotency).
                conn.execute("ROLLBACK TO SAVEPOINT named_migrations")
                busy = isinstance(exc, sqlite3.OperationalError) and (
                    "locked" in str(exc).lower() or "busy" in str(exc).lower()
                )
                if busy and attempt < _NAMED_MIGRATION_BUSY_ATTEMPTS:
                    retry = True
                elif busy:
                    ready = False
                    # Worker subprocesses run init_db concurrently with the main
                    # writer; bookkeeping losing the WAL lock is routine contention,
                    # not a failed migration — it re-applies on the next init. A
                    # full ERROR traceback here was ~26x/day of operator-facing
                    # noise that looked like schema corruption.
                    log.warning(
                        "Named-migration bookkeeping deferred (database busy); re-applies on next init."
                    )
                else:
                    ready = False
                    log.exception(
                        "Named migrations failed; legacy migrations already applied."
                    )
                    failures.append(
                        {
                            "migration": "named_migrations",
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
            finally:
                conn.execute("RELEASE SAVEPOINT named_migrations")
            if not retry:
                break
            # End any outer transaction too, so the next attempt reads a fresh
            # snapshot instead of the one that just lost the race.
            conn.commit()
            time.sleep(_NAMED_MIGRATION_BUSY_BACKOFF_SECONDS * attempt)
        _record_schema_migration_failures(conn, failures)
        if worker and ready and not failures:
            receipt = _schema_receipt(conn, Path(FORVEN_DB).resolve())
            if receipt is not None:
                conn.execute("INSERT OR REPLACE INTO kv(key,value,updated_at) VALUES (?,?,?)",
                             (_WORKER_SCHEMA_KEY, receipt, _now()))

    if ready and not failures:
        identity = _database_identity()
        if identity is not None:
            _INITIALIZED_DATABASES.add(identity)


# Task types that are safe to auto-resume from scratch even WITHOUT a checkpoint:
# they are idempotent / read-mostly research/analysis work with no half-applied
# side effects. Anything that places orders or mutates external/exchange state
# (trade_execution, phantom_repair) is deliberately excluded — those must be
# re-driven by their own reconciliation paths, not blindly re-queued.
_IDEMPOTENT_RESUMABLE_TASK_TYPES = {
    "research",
    "backtest",
    "deepdive",
    "analysis",
    "general",
    "develop_candidate",
}


def is_auto_resumable(task_type: object, checkpoint_count: int) -> bool:
    """True when a task cut off by a restart can be re-run without side effects."""
    normalized = str(task_type or "").strip().lower()
    return checkpoint_count > 0 or normalized in _IDEMPOTENT_RESUMABLE_TASK_TYPES


# A task re-queued by this many restarts in a row is failed instead, so a task
# that crashes the process can't bring it down on every start.
_MAX_RESTART_REQUEUES = 2


def _legacy_order_task(agent_id: object, task_type: object) -> bool:
    return str(agent_id or "").strip().lower() == "execution-trader" and str(task_type or "").strip().lower() == "execution"


def agent_enabled(conn: sqlite3.Connection, agent_id: str) -> bool:
    """Match the run-now/default behavior on installations awaiting initial seeding."""
    if is_experiment_review(agent_id):
        return False
    row = conn.execute("SELECT enabled FROM agents WHERE id=?", (agent_id,)).fetchone()
    return row is None or row["enabled"] == 1


def agent_checkpoint_key(task_id: int) -> str:
    """Brain queue IDs are signed and must stay out of agent-only scans."""
    return f"brain_checkpoint:{-task_id}" if task_id < 0 else f"agent_checkpoint:{task_id}"


QUEUE_REENTRY_PREFIX = "task_queue_reentry:"


def record_queue_reentry(conn: sqlite3.Connection, task_id: int) -> None:
    """Give resumed work its normal pending lifetime without changing its creation time.

    Write with the queue transition. Negative IDs are Brain queue items.
    Managed retries already have retry_at and need no marker.
    """
    conn.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(?, 'true', ?) "
        "ON CONFLICT(key) DO UPDATE SET updated_at=excluded.updated_at",
        (f"{QUEUE_REENTRY_PREFIX}{task_id}", _now()),
    )


def _restart_checkpoint(conn: sqlite3.Connection, task_id: int) -> dict | None:
    """An absent checkpoint is distinct from an interrupted tool or unreadable state."""
    row = conn.execute("SELECT value FROM kv WHERE key=?", (agent_checkpoint_key(task_id),)).fetchone()
    if not row:
        return {}
    try:
        saved = json.loads(row["value"])
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(saved, dict) or saved.get("inflight") or saved.get("intent"):
        return None
    if saved.get("has_tools") and not saved.get("messages"):
        return None
    return saved


def tool_outcome_unknown(conn: sqlite3.Connection, task_id: int) -> bool:
    """Treat an unreadable checkpoint as unsafe to replay."""
    return _restart_checkpoint(conn, task_id) is None


def agent_task_is_retired(conn: sqlite3.Connection, agent_id: object, task_type: object) -> bool:
    """A custom developer can share the former worker's ID, never its orders."""
    return _legacy_order_task(agent_id, task_type) or agent_is_retired(conn, str(agent_id or ""))


# Also fence a partially written/imported row that has lost its attempt link.
# Queries using this predicate must refer to the unaliased agent_tasks table.
MISSION_TASK_SQL = (
    f"(LOWER(TRIM(agent_tasks.type)) IN ('research_comparison','{REVIEW_TASK_TYPE}') "
    f"OR LOWER(TRIM(COALESCE(agent_tasks.agent_id,''))) IN ('{SKEPTIC_ID}','role:skeptic','role:{SKEPTIC_ID}'))"
)

# Some strategy and skill decisions include a task in their audit context.
# They cannot authorize that task. Older task reviews (e.g. code_change)
# sometimes targeted a strategy and identified the work in the payload.
NON_TASK_DECISIONS = (
    "strategy_promotion_approval", "strategy_dethrone_recommendation",
    "skill_update_proposal", "regime_champion_promotion",
)
TASK_REVIEW_SQL = f"""(approvals.approval_type NOT IN {NON_TASK_DECISIONS} AND (
    approvals.target_type='task' OR approvals.approval_type='task_approval'
    OR CASE WHEN json_valid(approvals.payload) THEN
        json_type(approvals.payload,'$.task_id') IS NOT NULL OR
        json_type(approvals.payload,'$.task_display_id') IS NOT NULL END))"""

# Use exactly the same aliases for worker claims, retirement and queue
# diagnostics. An open, conflicting link holds both candidates. Only the
# decision writer can release work, after validating *all* supplied links.
_ID_WHITESPACE = "char(9,10,11,12,13,32)"
TASK_APPROVAL_MATCH_SQL = f"""({TASK_REVIEW_SQL} AND (
    ((approvals.target_type='task' OR approvals.approval_type='task_approval') AND (
        trim(approvals.target_id,{_ID_WHITESPACE})=t.id OR
        trim(approvals.target_id,{_ID_WHITESPACE})=t.display_id))
    OR CASE WHEN json_valid(approvals.payload) THEN
        (json_type(approvals.payload,'$.task_id') IN ('integer','real','text') AND
         json_extract(approvals.payload,'$.task_id')=t.id)
        OR (json_type(approvals.payload,'$.task_display_id')='text' AND
            trim(json_extract(approvals.payload,'$.task_display_id'),{_ID_WHITESPACE})=t.display_id)
    END))"""

# Legacy task reviews used both aliases. Other kinds of request may use
# those states for work that is not waiting for an operator decision.
PENDING_APPROVAL_SQL = (
    "(status='pending_approval' OR (status IN ('pending','in_progress') "
    f"AND {TASK_REVIEW_SQL}))"
)
UNEXPIRED_APPROVAL_SQL = "(expires_at IS NULL OR expires_at='' OR julianday(expires_at)>julianday('now'))"


def agent_task_is_mission(conn: sqlite3.Connection, task_id: int | str | None) -> bool:
    """Keep mission work out of legacy dispatch even if the task is edited or pruned.

    A display ID resolves only by its exact stored value. Its numeric suffix
    can belong to an unrelated task.
    """
    ref = str(task_id or "").strip()
    if not ref:
        return False
    column, linked = ("id", "task_id") if ref.isdecimal() else ("display_id", "task_display_id")
    return conn.execute(
        f"SELECT 1 FROM agent_tasks WHERE {column}=? AND {MISSION_TASK_SQL} "
        f"UNION ALL SELECT 1 FROM research_attempts WHERE {linked}=? LIMIT 1",
        (ref, ref),
    ).fetchone() is not None


def latest_task_approval(conn: sqlite3.Connection, task_id: int, display_id: str | None) -> sqlite3.Row | None:
    """Unresolved reviews take precedence, then the most recent decision."""
    return conn.execute(
        f"""SELECT approvals.id, status, decision FROM approvals
            CROSS JOIN (SELECT CAST(? AS INTEGER) AS id, ? AS display_id) t
            WHERE {TASK_APPROVAL_MATCH_SQL}
            ORDER BY status IN ('pending','pending_approval','in_progress') DESC, approvals.id DESC LIMIT 1""",
        (task_id, display_id or None),
    ).fetchone()


def task_approval_blocks_resume(conn: sqlite3.Connection, task_id: int, display_id: str | None) -> bool:
    """Both numeric and display IDs identified task approvals on older installs."""
    row = latest_task_approval(conn, task_id, display_id)
    # A new explicit approval may supersede a prior denial. An outstanding
    # decision or a task completed manually must never enqueue a new attempt.
    return bool(row and (row["status"] != "approved" or row["decision"] == "completed_by_user"))


def _fail_retired_task(conn: sqlite3.Connection, row: sqlite3.Row, note: str, now: str) -> int:
    """Fail an abandoned worker without treating its order as a venue refusal."""
    changed = conn.execute(
        """UPDATE agent_tasks SET status='failed', error=COALESCE(error, ?), completed_at=COALESCE(completed_at, ?)
           WHERE id=? AND status='running' AND started_at IS ?""",
        (note, now, row["id"], row["started_at"]),
    ).rowcount
    if changed and _legacy_order_task(row["agent_id"], row["type"]):
        conn.execute(
            """INSERT INTO task_audit_log (task_id,agent_id,tool_name,input_json,output_summary,created_at)
               VALUES (?,?,'execution_recovery_pending',?,?,?)""",
            (f"T{row['id']:05d}", row["agent_id"], json.dumps({"previous_status": "running"}),
             "An execution task stopped. Check Live Trades and reconcile the original wallet.", now),
        )
    return changed


# The resume action and both task lists must agree. An uncapped hosted
# request has a NULL maximum. Only an explicit zero is known to be free.
UNRESOLVED_AGENT_CALL_SQL = (
    "(state IN ('held','overrun') OR (state='pending' AND (capped=1 OR max_cost_microusd IS NOT 0)))"
)


def unresolved_agent_call(conn: sqlite3.Connection, task_id: int) -> bool:
    """Never allow a restarted worker to blindly retry a charged or uncertain turn."""
    return conn.execute(
        f"SELECT 1 FROM agent_call_reservations WHERE task_id=? AND {UNRESOLVED_AGENT_CALL_SQL} LIMIT 1",
        (task_id,),
    ).fetchone() is not None


def _hold_brain_call(conn: sqlite3.Connection, task_id: int) -> bool:
    if unresolved_agent_call(conn, -task_id):
        reason = "Reconcile the outstanding Brain provider receipt before retrying."
    elif not agent_enabled(conn, "brain") and tool_outcome_unknown(conn, -task_id):
        reason = "Brain disabled during a tool call. Review the interrupted action before resuming."
    else:
        return False
    conn.execute(
        "UPDATE tasks SET status='blocked',error=?,completed_at=?,retry_at=NULL "
        "WHERE id=? AND type='brain_invoke' AND status IN ('pending','running','failed')",
        (reason, _now(), task_id),
    )
    return True


def preserve_legacy_charge(conn: sqlite3.Connection, task_id: int) -> None:
    """Snapshot task-only usage before a retry clears the original timestamps.

    Copy the raw fields once in the same writer transaction as the queue
    change. A task with receipts is already a projection. The spend readers
    apply legacy pricing to historical token counts with no recorded charge.
    """
    if task_id <= 0:
        return
    conn.execute(
        """INSERT INTO agent_model_calls
           (id,task_id,agent_id,provider,model_id,input_tokens,output_tokens,cost_usd,estimated_cost_usd,created_at)
           SELECT 'legacy-task:' || id,id,COALESCE(agent_id,''),COALESCE(provider,''),COALESCE(model_id,''),
                  COALESCE(input_tokens,0),COALESCE(output_tokens,0),COALESCE(cost_usd,0),0,
                  COALESCE(completed_at,started_at,created_at,'')
             FROM agent_tasks t WHERE id=? AND (cost_usd<>0 OR input_tokens<>0 OR output_tokens<>0)
              AND NOT EXISTS (SELECT 1 FROM agent_model_calls c WHERE c.task_id=t.id)""",
        (task_id,),
    )


def _hold_interrupted_call(conn: sqlite3.Connection, row: sqlite3.Row, now: str) -> bool:
    """Recovery must not requeue a provider request that may already be billed."""
    task_id = int(row["id"])
    preserve_legacy_charge(conn, task_id)
    # A verified free attempt cannot incur a charge, even with no daily cap.
    # Retain its journal entry and let checkpoint and tool checks decide replay.
    # Brain queue claims have a separate recovery path and signed task IDs.
    conn.execute(
        """UPDATE agent_call_reservations SET state='released',reason='interrupted_free_route',updated_at=?
             WHERE task_id=? AND state='pending' AND max_cost_microusd=0
               AND (provider='lmstudio' OR (provider='openrouter' AND model_id GLOB '*:free'))""",
        (now, task_id),
    )
    if not unresolved_agent_call(conn, task_id):
        return False
    changed = conn.execute(
        "UPDATE agent_tasks SET status='blocked', error=?, completed_at=? "
        "WHERE id=? AND status IN ('running','pending','interrupted') AND started_at IS ?",
        ("Reconcile the outstanding provider receipt before resuming this task.", now, row["id"], row["started_at"]),
    ).rowcount
    if changed:
        # The first dispatch may have crashed before any tool checkpoint.
        # Preserve existing messages, handoffs and especially inflight tools.
        conn.execute(
            "INSERT OR IGNORE INTO kv(key,value,updated_at) VALUES(?,?,?)",
            (f"agent_checkpoint:{row['id']}", json.dumps({"billing_preflight": True}), now),
        )
    return True


def _restart_output(value: str | None) -> dict:
    try:
        output = json.loads(value) if value else {}
    except (TypeError, ValueError, RecursionError):
        output = {}
    return output if isinstance(output, dict) else {}


def _can_restart_agent_task(conn: sqlite3.Connection, row: sqlite3.Row, output: dict, saved: dict) -> bool:
    """Check durable progress and replay limits in the same transaction as the restart."""
    task_id = int(row["id"])
    if row["dismissed_at"] or task_approval_blocks_resume(conn, task_id, row["display_id"]):
        return False
    try:
        requeues = int(output.get("restart_requeues", 0))
    except (TypeError, ValueError, OverflowError):
        # A malformed historical counter must not stop startup or reset its budget.
        return False
    if not 0 <= requeues < _MAX_RESTART_REQUEUES:
        return False
    # The model loop restores an entire, completed round on its original route.
    # An incomplete round must not turn into an invocation with a fresh prompt.
    messages = saved.get("messages")
    if messages and not (
        isinstance(messages, list) and all(isinstance(turn, dict) for turn in messages)
        and all(isinstance(saved.get(k), str) and saved[k].strip() for k in ("provider", "model_id"))
    ):
        return False
    if not is_auto_resumable(row["type"], row["checkpoint_count"]):
        if row["type"] != "generate_strategies" or not messages:
            return False
    # An uncapped provider can leave an unverified receipt without a billing
    # hold. Allow an operator to review it, never silently repeat the request.
    if conn.execute(
        "SELECT 1 FROM agent_call_reservations WHERE task_id=? AND state IN ('pending','unverified') LIMIT 1",
        (task_id,),
    ).fetchone():
        return False
    output["restart_requeues"] = requeues + 1
    return True


def _recover_agent_tasks(conn: sqlite3.Connection, status: str, now: str) -> dict[str, int]:
    """Use the same evidence and retry limits after a clean stop or an abrupt exit."""
    recovered = {"agent_completed": 0, "agent_requeued": 0, "agent_failed": 0}
    rows = conn.execute(
        """SELECT t.id, t.agent_id, t.display_id, t.type, t.started_at, t.output_data, t.dismissed_at,
                  t.strategy_id, TRIM(COALESCE(s.hypothesis_id, '')) != '' AS registered,
                  (SELECT COUNT(*) FROM task_checkpoints c WHERE c.task_id=t.id) AS checkpoint_count
             FROM agent_tasks t LEFT JOIN strategies s ON s.id=t.strategy_id
            WHERE t.status=?""",
        (status,),
    ).fetchall()
    note = "Recovered after process restarted; task was previously running."
    for row in rows:
        if agent_task_is_mission(conn, row["id"]):
            continue
        if agent_task_is_retired(conn, row["agent_id"], row["type"]):
            if status == "running":
                recovered["agent_failed"] += _fail_retired_task(conn, row, note, now)
            continue
        output = _restart_output(row["output_data"])
        if row["registered"] and row["type"] in ("generate_strategies", "develop_candidate"):
            output.update({
                "response": "Completed at restart: the task had registered its strategy before the process stopped.",
                "execution": "restart_recovery_after_registration",
                "strategy_id": row["strategy_id"],
            })
            conn.execute(
                "UPDATE agent_tasks SET status='done', error=NULL, completed_at=?, output_data=? WHERE id=?",
                (now, json.dumps(output), row["id"]),
            )
            recovered["agent_completed"] += 1
        elif _hold_interrupted_call(conn, row, now):
            recovered["agent_blocked"] = recovered.get("agent_blocked", 0) + 1
        elif (saved := _restart_checkpoint(conn, int(row["id"]))) is None:
            # Preserve the worker's tool boundary without claiming a new turn
            # just to discover that its outcome still needs reconciliation.
            conn.execute(
                "UPDATE agent_tasks SET status='blocked', error=?, completed_at=?, retry_at=NULL WHERE id=?",
                ("A prior tool was interrupted. Reconcile its outcome before resuming.", now, row["id"]),
            )
            recovered["agent_blocked"] = recovered.get("agent_blocked", 0) + 1
        elif _can_restart_agent_task(conn, row, output, saved):
            conn.execute(
                "UPDATE agent_tasks SET status='pending', started_at=NULL, completed_at=NULL, "
                "error=NULL, retry_at=NULL, output_data=? WHERE id=?",
                (json.dumps(output), row["id"]),
            )
            record_queue_reentry(conn, int(row["id"]))
            recovered["agent_requeued"] += 1
        elif status == "running":
            # Gracefully interrupted work remains available for operator review.
            conn.execute(
                "UPDATE agent_tasks SET status='failed', error=?, completed_at=? WHERE id=?",
                (note, now, row["id"]),
            )
            recovered["agent_failed"] += 1
    return recovered


def recover_interrupted_agent_tasks() -> int:
    """Recover saved work while holding the runtime lock, before workers start."""
    with get_db_immediate() as conn:
        return _recover_agent_tasks(conn, "interrupted", _now())["agent_requeued"]


def resume_interrupted_tasks_on_startup() -> int:
    """Apply the same restart limits and receipt checks used after a crash."""
    try:
        requeued = recover_interrupted_agent_tasks()
    except Exception as exc:
        log.warning("Could not resume interrupted agent tasks: %s", exc)
        return 0
    if requeued:
        log.info("Startup resumed %d interrupted agent task(s)", requeued)
    return requeued


def approval_task_ref(approval: Mapping[str, object]) -> tuple[int | None, str | None]:
    """Read legacy task targets without truncating an ID or discarding a conflicting link."""
    payload = approval.get("payload")
    fields = payload if isinstance(payload, dict) else {}
    raw_id = fields.get("task_id")
    raw_display = fields.get("task_display_id")
    if raw_display is not None and not isinstance(raw_display, str):
        return None, None
    display = (raw_display or "").strip() or None
    target = str(approval.get("target_id") or "").strip() if approval.get("target_type") == "task" else ""
    if target and not re.fullmatch(r"[0-9]+(?:\.0+)?", target):
        if display and display != target:
            return None, None
        display = target
        target = ""
    task_id = None
    for value in (raw_id, target or None):
        if value is None:
            continue
        # SQLite also matched integral numeric strings such as "1.0" in old payloads.
        match = re.fullmatch(r"([0-9]{1,19})(?:\.0+)?", str(value).strip())
        if not match:
            return None, None
        number = int(match[1])
        if not 0 < number < 2**63 or (task_id is not None and task_id != number):
            return None, None
        task_id = number
    return task_id, display


def approval_task_row(conn: sqlite3.Connection, approval: Mapping[str, object]) -> sqlite3.Row | None:
    """Resolve the original task before testing eligibility, even if a namesake finished."""
    task_id, display = approval_task_ref(approval)
    if task_id is None and not display:
        return None
    lookup = "t.id=?" if task_id is not None else "t.display_id=?"
    candidates = conn.execute(
        f"""SELECT t.id, t.display_id, t.agent_id, t.type, t.strategy_id, t.status, t.dismissed_at,
                   t.title, t.retry_at, a.enabled
            FROM agent_tasks t LEFT JOIN agents a ON a.id=t.agent_id WHERE {lookup} LIMIT 2""",
        (task_id or display,),
    ).fetchall()
    if len(candidates) != 1 or (display and candidates[0]["display_id"] != display):
        return None
    task = candidates[0]
    payload = approval.get("payload")
    if isinstance(payload, dict) and any(
        field in payload and payload[field] != task[column]
        for field, column in (("agent_id", "agent_id"), ("task_type", "type"), ("strategy_id", "strategy_id"))
    ):
        return None
    return task


def _restore_task_approval_holds(conn: sqlite3.Connection) -> int:
    """Older profiles can have a never-started task queued behind an open review.

    Restore the blocked state expected by the decision writer before the
    scheduler can age out the task. Never approve or restart a task here.
    """
    held = 0
    for review in conn.execute(
        f"""SELECT target_type, target_id, payload FROM approvals WHERE {TASK_REVIEW_SQL}
            AND status IN ('pending','pending_approval','in_progress') AND {UNEXPIRED_APPROVAL_SQL}"""
    ):
        task = approval_task_row(conn, {**review, "payload": _parse_json_value(review["payload"])})
        if task is None:
            continue
        held += conn.execute(
            f"""UPDATE agent_tasks SET status='blocked'
                WHERE id=? AND status='pending' AND started_at IS NULL AND completed_at IS NULL
                  AND dismissed_at IS NULL AND retry_at IS NULL AND NOT {MISSION_TASK_SQL}
                  AND NOT EXISTS (SELECT 1 FROM research_attempts WHERE task_id=agent_tasks.id)""",
            (task["id"],),
        ).rowcount
    return held


def recover_dangling_runtime_tasks() -> dict[str, int]:
    """Recover queue rows that were marked running in a dead process.

    A strategy-creation task that already registered a strategy for its idea
    has delivered, so it completes. An agent task that can be re-run without
    side effects (it saved a checkpoint, or its type is read-mostly, see
    ``is_auto_resumable``) goes back to ``pending``, at most
    ``_MAX_RESTART_REQUEUES`` times so a task that keeps killing the process
    can't loop. Any other agent task is marked failed: it may have half-applied
    side effects. The launchers stop the backend with a hard kill on Windows
    (and after a short grace on Linux), so the graceful-shutdown hook that marks
    tasks ``interrupted`` often never runs; this is the path that sees them.
    Brain workers verify the saved tool checkpoint before resuming. Manual
    mode re-freezes autonomous work as ``paused_manual``.
    """
    from forven.system_mode_policy import initial_queue_status_for_source, normalize_task_source

    now = datetime.now(timezone.utc).isoformat()
    brain_note = "Recovered after process restarted; queue item was previously running."

    # Keep claim selection and state transition in one writer transaction so
    # fallback/API workers cannot duplicate work under contention.
    with get_db_immediate() as conn:
        recovered = _recover_agent_tasks(conn, "running", now)
        held = _restore_task_approval_holds(conn)
        if held:
            recovered["agent_blocked"] = recovered.get("agent_blocked", 0) + held
        recovered["brain_requeued"] = 0
        brain_rows = conn.execute(
            "SELECT id, source, type FROM tasks WHERE status = 'running'"
        ).fetchall()
        for row in brain_rows:
            if _hold_brain_call(conn, int(row["id"])):
                recovered["brain_blocked"] = recovered.get("brain_blocked", 0) + 1
                continue
            next_status = initial_queue_status_for_source(
                normalize_task_source(row["source"])
            )
            paused = row["type"] == "brain_invoke" and not agent_enabled(conn, "brain")
            conn.execute(
                "UPDATE tasks SET status=?, claimed_at=NULL, completed_at=NULL, error=?, retry_at=NULL WHERE id=?",
                (next_status, "Brain disabled. Waiting for re-enablement." if paused else brain_note, int(row["id"])),
            )
            if next_status == "pending":
                record_queue_reentry(conn, -int(row["id"]))
            recovered["brain_requeued"] += 1

    return recovered


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    display_id TEXT,
    strategy TEXT NOT NULL,
    strategy_name TEXT,
    strategy_id TEXT,
    asset TEXT NOT NULL,
    symbol TEXT,
    direction TEXT NOT NULL,
    entry_price REAL,
    signal_entry_price REAL,
    signal_exit_price REAL,
    fill_entry_price REAL,
    fill_exit_price REAL,
    entry_slippage_bps REAL,
    exit_slippage_bps REAL,
    entry_lag_bps REAL,
    exit_lag_bps REAL,
    exit_price REAL,
    size REAL,
    risk_pct REAL,
    leverage REAL,
    pnl REAL,
    pnl_pct REAL,
    pnl_usd REAL,
    fees_pct REAL,
    net_pnl_pct REAL,
    status TEXT DEFAULT 'OPEN',
    execution_type TEXT DEFAULT 'live',
    book TEXT,
    timeframe TEXT,
    source TEXT,
    regime TEXT,
    signal_data JSON,
    opened_at TEXT,
    closed_at TEXT,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS strategies (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    display_name TEXT,
    type TEXT,
    runtime_type TEXT,
    symbol TEXT,
    timeframe TEXT,
    params JSON,
    metrics JSON,
    verdict JSON,
    status TEXT DEFAULT 'quick_screen',
    owner TEXT DEFAULT 'brain',
    stage TEXT DEFAULT 'quick_screen',
    hypothesis_id TEXT REFERENCES hypotheses(id) ON DELETE SET NULL,
    base_id INTEGER,
    display_id TEXT,
    audit_summary JSON,
    market_pot TEXT,
    last_prefix TEXT,
    notes TEXT,
    model TEXT,
    model_id TEXT,
    origin_crucible_id TEXT,
    origin_agent_id TEXT,
    origin_task_id TEXT,
    origin_model TEXT,
    source TEXT,
    source_ref TEXT,
    stage_changed_at TEXT,
    demotion_count INTEGER DEFAULT 0,
    status_reason TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS hypotheses (
    id TEXT PRIMARY KEY,
    display_id TEXT,
    title TEXT NOT NULL,
    market_thesis TEXT NOT NULL,
    mechanism TEXT NOT NULL,
    why_now TEXT,
    target_assets JSON NOT NULL,
    target_timeframes JSON NOT NULL,
    lane TEXT NOT NULL,
    source_type TEXT NOT NULL,
    origin_agent_id TEXT,
    origin_role TEXT,
    origin_model TEXT,
    origin_model_id TEXT,
    novelty_score REAL NOT NULL DEFAULT 0.0,
    derived_from_hypothesis_id TEXT REFERENCES hypotheses(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    manager_state TEXT NOT NULL DEFAULT 'active',
    archived_at TEXT,
    deleted_at TEXT,
    restored_at TEXT,
    operator_notes TEXT,
    verdict_memo JSON,
    verdict_memo_at TEXT,
    verdict_memo_by TEXT,
    last_dispatched_at TEXT,
    protection_status TEXT NOT NULL DEFAULT 'unprotected',
    protected_at TEXT,
    protected_by TEXT,
    initial_viability_evidence_id TEXT,
    contested_at TEXT,
    archive_reason TEXT,
    feasibility JSON,
    disproof TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS hypothesis_artifacts (
    id TEXT PRIMARY KEY,
    hypothesis_id TEXT NOT NULL REFERENCES hypotheses(id) ON DELETE CASCADE,
    source_type TEXT NOT NULL,
    source_title TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    claimed_edge TEXT NOT NULL,
    implementation_summary TEXT NOT NULL,
    adaptation_notes TEXT,
    caveats TEXT,
    cached_content TEXT,
    cached_content_hash TEXT,
    cached_at TEXT,
    content_bytes INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS data_gaps (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    missing_dataset TEXT NOT NULL,
    missing_fields JSON NOT NULL DEFAULT '[]',
    why_it_matters TEXT,
    request_count INTEGER NOT NULL DEFAULT 1,
    priority_score REAL NOT NULL DEFAULT 0.0,
    dedupe_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS data_gap_links (
    id TEXT PRIMARY KEY,
    data_gap_id TEXT NOT NULL REFERENCES data_gaps(id) ON DELETE CASCADE,
    hypothesis_id TEXT REFERENCES hypotheses(id) ON DELETE CASCADE,
    strategy_id TEXT REFERENCES strategies(id) ON DELETE CASCADE,
    requested_by_agent_id TEXT,
    requested_by_model TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    CHECK (hypothesis_id IS NOT NULL OR strategy_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    payload JSON,
    status TEXT DEFAULT 'pending',
    priority INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    claimed_at TEXT,
    completed_at TEXT,
    result JSON,
    error TEXT,
    retry_at TEXT,
    retry_count INTEGER DEFAULT 0,
    dismissed_at TEXT,
    dismissed_by TEXT,
    dismissed_note TEXT
);

CREATE TABLE IF NOT EXISTS scheduler_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled INTEGER DEFAULT 1,
    schedule_type TEXT NOT NULL,
    schedule_expr TEXT NOT NULL,
    timezone TEXT DEFAULT 'UTC',
    command TEXT NOT NULL,
    payload JSON,
    last_run_at TEXT,
    next_run_at TEXT,
    running_since TEXT,
    last_status TEXT,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    source TEXT,
    message TEXT NOT NULL,
    data JSON,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    source TEXT NOT NULL DEFAULT 'system',
    title TEXT NOT NULL,
    summary TEXT,
    body TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    delivery_mode TEXT NOT NULL DEFAULT 'app_only',
    resolved_channel_name TEXT,
    resolved_channel_id TEXT,
    dedupe_key TEXT,
    metadata JSON,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    delivered_at TEXT,
    acknowledged_at TEXT,
    delivery_error TEXT
);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
    target TEXT NOT NULL,
    delivery_mode TEXT NOT NULL,
    channel_name TEXT,
    channel_id TEXT,
    status TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS portfolio_positions (
    trade_id TEXT PRIMARY KEY,
    asset TEXT NOT NULL,
    direction TEXT NOT NULL,
    strategy TEXT NOT NULL,
    strategy_id TEXT,
    risk_pct REAL NOT NULL,
    entry_price REAL,
    correlation_group TEXT,
    opened_at TEXT,
    execution_type TEXT,
    book TEXT
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value JSON,
    updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    model TEXT DEFAULT 'openai',
    model_id TEXT,
    schedule_type TEXT,
    schedule_expr TEXT,
    enabled INTEGER DEFAULT 1,
    visibility TEXT DEFAULT 'visible',
    instructions TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS trade_slippage_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id TEXT NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    strategy TEXT NOT NULL,
    strategy_id TEXT,
    asset TEXT NOT NULL,
    direction TEXT NOT NULL,
    leg TEXT NOT NULL,
    signal_price REAL NOT NULL,
    fill_price REAL NOT NULL,
    slippage_bps REAL NOT NULL,
    abs_slippage_bps REAL NOT NULL,
    analyzed_at TEXT NOT NULL,
    source TEXT DEFAULT 'slippage_monitor',
    UNIQUE(trade_id, leg)
);

CREATE TABLE IF NOT EXISTS strategy_decay_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL REFERENCES strategies(id) ON DELETE CASCADE,
    status_before TEXT NOT NULL,
    status_after TEXT NOT NULL,
    baseline_sharpe REAL,
    live_sharpe_72h REAL,
    degradation REAL,
    trade_count_72h INTEGER,
    triggered_at TEXT NOT NULL,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS gate_rejections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL,
    gate TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reason_text TEXT,
    strategy_type TEXT,
    regime_context TEXT,
    metrics_snapshot JSON,
    resolved_thresholds JSON,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);
-- Every reader asks for one strategy's rejections (pipeline explainer, gate
-- cooldowns, the paper queue); without this each of them scans the whole table.
CREATE INDEX IF NOT EXISTS idx_gate_rejections_strategy ON gate_rejections(strategy_id);

CREATE TABLE IF NOT EXISTS scanner_signal_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    strategy_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    matched INTEGER NOT NULL DEFAULT 0,
    executed INTEGER NOT NULL DEFAULT 0,
    price REAL,
    adx REAL,
    match_reason TEXT,
    block_reason TEXT,
    metrics_json JSON
);
CREATE INDEX IF NOT EXISTS idx_signal_results_strategy_ts ON scanner_signal_results(strategy_id, ts);
CREATE INDEX IF NOT EXISTS idx_signal_results_symbol_ts ON scanner_signal_results(symbol, ts);
-- Refused signals only (matched but not executed), with every column the fleet
-- scorecards read, so "what was refused for this strategy since X" is answered
-- from the index alone instead of fetching thousands of wide rows per strategy.
CREATE INDEX IF NOT EXISTS idx_signal_results_refused
    ON scanner_signal_results(strategy_id, ts, signal_type, block_reason)
    WHERE matched = 1 AND executed = 0;

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_expires ON webhook_deliveries(expires_at);

CREATE TABLE IF NOT EXISTS strategy_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL REFERENCES strategies(id) ON DELETE CASCADE,
    from_state TEXT,
    to_state TEXT NOT NULL,
    actor TEXT,
    reason TEXT,
    owner_from TEXT,
    owner_to TEXT,
    idempotency_key TEXT,
    details_json JSON,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS container_counters (
    prefix TEXT PRIMARY KEY,
    next_val INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS task_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    agent_id TEXT,
    tool_name TEXT NOT NULL,
    input_json JSON,
    output_summary TEXT,
    duration_ms INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_task_audit_task_id
    ON task_audit_log (task_id);

CREATE TABLE IF NOT EXISTS archived_strategies (
    id TEXT PRIMARY KEY,
    original_data JSON NOT NULL,
    archived_at TEXT NOT NULL,
    archived_by TEXT DEFAULT 'system',
    reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_strategy_events_strategy_id ON strategy_events (strategy_id);
CREATE INDEX IF NOT EXISTS idx_strategy_events_created_at ON strategy_events (created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_strategy_events_idempotency_key
    ON strategy_events (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS agent_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT,
    type TEXT NOT NULL,
    title TEXT,
    description TEXT,
    input_data JSON,
    display_id TEXT,
    strategy_id TEXT,
    output_data JSON,
    audit_log JSON,
    status TEXT DEFAULT 'pending',
    assigned_by TEXT DEFAULT 'brain',
    priority INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    started_at TEXT,
    completed_at TEXT,
    error TEXT,
    feedback TEXT,
    decision TEXT,
    retry_at TEXT,
    dismissed_at TEXT,
    dismissed_by TEXT,
    dismissed_note TEXT
);

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

INSERT OR IGNORE INTO schema_version (version) VALUES (3);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    approval_type TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT 'strategy',
    target_id TEXT,
    requested_status TEXT,
    status TEXT NOT NULL DEFAULT 'pending_approval',
    actor TEXT,
    reason TEXT,
    payload TEXT,
    feedback TEXT,
    decision TEXT,
    error TEXT,
    owner TEXT DEFAULT 'ceo',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals (status);
CREATE INDEX IF NOT EXISTS idx_approvals_target_type_id ON approvals (target_type, target_id);
CREATE INDEX IF NOT EXISTS idx_approvals_owner ON approvals (owner);

-- Phase 5 / P5-T01: Per-agent per-context toolset overrides.
-- Most-specific rule wins: exact tool_name > 'mcp:<server>' > 'category:<cat>' > default.
CREATE TABLE IF NOT EXISTS agent_toolset_overrides (
    agent_id TEXT NOT NULL,
    context TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    updated_by TEXT,
    PRIMARY KEY (agent_id, context, tool_name)
);
CREATE INDEX IF NOT EXISTS idx_agent_toolset_overrides_agent_ctx
    ON agent_toolset_overrides (agent_id, context);

-- Phase 5 / P5-T01: Brain-authored or operator-authored scheduled routines.
CREATE TABLE IF NOT EXISTS brain_routines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    prompt TEXT NOT NULL,
    cron_expr TEXT NOT NULL,
    tools_context TEXT NOT NULL DEFAULT 'scheduled',
    skills_json JSON,
    channel TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    approval_id INTEGER,
    last_run_at TEXT,
    last_status TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_brain_routines_enabled ON brain_routines (enabled);

CREATE TABLE IF NOT EXISTS backtest_results (
    result_id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL REFERENCES strategies(id) ON DELETE CASCADE,
    result_type TEXT NOT NULL DEFAULT 'backtest',
    symbol TEXT NOT NULL DEFAULT '',
    timeframe TEXT NOT NULL DEFAULT '1h',
    start_date TEXT,
    end_date TEXT,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS backtest_result_trash (
    result_id TEXT PRIMARY KEY,
    deleted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_candidates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'user',
    source_ref TEXT,
    definition_json TEXT,
    quick_metrics_json TEXT,
    promoted INTEGER DEFAULT 0,
    promoted_at TEXT,
    archived INTEGER DEFAULT 0,
    tags TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_strategy_candidates_source ON strategy_candidates (source);
CREATE INDEX IF NOT EXISTS idx_strategy_candidates_promoted ON strategy_candidates (promoted);
CREATE INDEX IF NOT EXISTS idx_strategy_candidates_archived ON strategy_candidates (archived);

CREATE TABLE IF NOT EXISTS deepdive_threads (
    id          TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    archived_at TEXT,
    FOREIGN KEY (strategy_id) REFERENCES strategies(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_deepdive_threads_strategy_active
    ON deepdive_threads(strategy_id) WHERE archived_at IS NULL;

CREATE TABLE IF NOT EXISTS deepdive_messages (
    id             TEXT PRIMARY KEY,
    thread_id      TEXT NOT NULL,
    role           TEXT NOT NULL,
    content        TEXT NOT NULL,
    tool_call_json TEXT,
    created_at     TEXT NOT NULL,
    cost_usd       REAL,
    model          TEXT,
    FOREIGN KEY (thread_id) REFERENCES deepdive_threads(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_deepdive_messages_thread
    ON deepdive_messages(thread_id, created_at);

-- Unified in-app assistant (page-aware chat). Generalizes the deepdive thread
-- model: scope is OPTIONAL and polymorphic (strategy | page | global) rather
-- than a mandatory strategy_id, and messages carry an explicit monotonic `seq`
-- so tool_use/tool_result ordering survives reload regardless of timestamp ties.
CREATE TABLE IF NOT EXISTS assistant_threads (
    id          TEXT PRIMARY KEY,
    scope_kind  TEXT,
    scope_id    TEXT,
    page_route  TEXT,
    title       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    archived_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_assistant_threads_scope_active
    ON assistant_threads(scope_kind, scope_id) WHERE archived_at IS NULL;

CREATE TABLE IF NOT EXISTS assistant_messages (
    id             TEXT PRIMARY KEY,
    thread_id      TEXT NOT NULL,
    seq            INTEGER NOT NULL,
    role           TEXT NOT NULL,
    content        TEXT NOT NULL,
    tool_call_json TEXT,
    status         TEXT,
    created_at     TEXT NOT NULL,
    cost_usd       REAL,
    model          TEXT,
    FOREIGN KEY (thread_id) REFERENCES assistant_threads(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_assistant_messages_thread
    ON assistant_messages(thread_id, seq);

-- Live probation (forven.probation): a live_graduated strategy trading at a
-- fraction of normal size while its live record builds. One row per strategy;
-- it outlives the probation (graduated/demoted) for the cooldown and history.
CREATE TABLE IF NOT EXISTS strategy_probation (
    strategy_id     TEXT PRIMARY KEY,
    state           TEXT NOT NULL,
    size_pct        REAL NOT NULL,
    size_locked     INTEGER NOT NULL DEFAULT 0,
    entered_at      TEXT,
    entered_by      TEXT,
    bypassed_json   TEXT,
    history_json    TEXT,
    demotion_count  INTEGER NOT NULL DEFAULT 0,
    last_demoted_at TEXT,
    status_reason   TEXT,
    last_check_json TEXT,
    updated_at      TEXT
);
"""

# Indexes that depend on columns added by migrations — run AFTER _run_migrations.
POST_MIGRATION_INDEXES_SQL = """
-- Shared by validation candidate selection and per-market OI discovery.
CREATE INDEX IF NOT EXISTS idx_strategies_stage_market
    ON strategies (LOWER(TRIM(COALESCE(stage, ''))), symbol, timeframe);
CREATE INDEX IF NOT EXISTS idx_strategies_deployed
    ON strategies (status, updated_at DESC) WHERE status='deployed';
CREATE INDEX IF NOT EXISTS idx_trades_strategy_id ON trades (strategy_id);
CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades (strategy);
CREATE INDEX IF NOT EXISTS idx_trades_effective_strategy ON trades (COALESCE(strategy_id, strategy));
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades (status);
-- The ledger falls back to the import date and breaks ties by ID. The
-- recent activity feed intentionally keeps unstamped rows last, in row order.
CREATE INDEX IF NOT EXISTS idx_trades_ledger_page ON trades (COALESCE(opened_at, created_at) DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_trades_recent ON trades (opened_at DESC);
-- Partial composite index for _has_open_book_routed_trades(), which runs on
-- every settings mutation: SELECT 1 FROM trades WHERE status = 'OPEN' AND book
-- IS NOT NULL AND book != '' AND book != 'main'. idx_trades_status alone forces
-- a scan of all OPEN rows; this partial index restricts to OPEN rows and orders
-- them by book so the residual book filters resolve without a full-open scan.
CREATE INDEX IF NOT EXISTS idx_trades_open_book ON trades (status, book) WHERE status = 'OPEN';
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks (status);
CREATE INDEX IF NOT EXISTS idx_tasks_type_status ON tasks (type, status);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks (status);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_agent_status ON agent_tasks (agent_id, status);
CREATE INDEX IF NOT EXISTS idx_scheduler_jobs_last_status ON scheduler_jobs (last_status);
CREATE INDEX IF NOT EXISTS idx_portfolio_positions_strategy_id ON portfolio_positions (strategy_id);
CREATE INDEX IF NOT EXISTS idx_portfolio_positions_strategy ON portfolio_positions (strategy);
CREATE INDEX IF NOT EXISTS idx_trade_slippage_audit_strategy_id ON trade_slippage_audit (strategy_id);
CREATE INDEX IF NOT EXISTS idx_trade_slippage_audit_strategy ON trade_slippage_audit (strategy);
CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_tasks_active_dedup
ON agent_tasks (strategy_id, type)
WHERE strategy_id IS NOT NULL
  AND TRIM(strategy_id) <> ''
  AND status IN ('pending', 'running');

CREATE TABLE IF NOT EXISTS backtest_runs (
    run_id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    is_metrics_json TEXT,
    oos_metrics_json TEXT,
    robustness_score REAL,
    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_backtest_results_strategy_id ON backtest_results (strategy_id);
CREATE INDEX IF NOT EXISTS idx_backtest_results_result_type ON backtest_results (result_type);
CREATE INDEX IF NOT EXISTS idx_backtest_results_created_at ON backtest_results (created_at);
CREATE INDEX IF NOT EXISTS idx_backtest_results_deleted_at ON backtest_results (deleted_at);

-- ── Bot Factory ────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS bot_configs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    model TEXT NOT NULL,
    soul TEXT,
    context TEXT,
    strategy TEXT,
    guardrails TEXT,
    capital_allocation REAL DEFAULT 100000,
    max_position_pct REAL DEFAULT 10.0,
    max_concurrent_positions INTEGER DEFAULT 5,
    max_drawdown_pct REAL DEFAULT 3.0,
    stop_loss_pct REAL,
    take_profit_pct REAL,
    taker_fee_bps REAL DEFAULT 0,
    slippage_bps REAL DEFAULT 0,
    funding_rate_bps_per_day REAL DEFAULT 0,
    cooldown_seconds INTEGER DEFAULT 60,
    session_hours TEXT,
    reasoning_verbosity TEXT DEFAULT 'standard',
    asset_mode TEXT DEFAULT 'free_roam',
    locked_pairs TEXT,
    execution_mode TEXT NOT NULL DEFAULT 'paper',
    live_wallet TEXT,
    tools TEXT,
    web_allowlist TEXT,
    web_rate_limit INTEGER DEFAULT 10,
    data_sources TEXT,
    max_llm_calls_per_day INTEGER DEFAULT 200,
    max_consecutive_errors INTEGER DEFAULT 5,
    max_llm_cost_per_day REAL,
    decision_cadence TEXT DEFAULT 'interval',
    timeframe TEXT DEFAULT '1h',
    bot_type TEXT DEFAULT 'ai',
    rule_params TEXT,
    template_id TEXT,
    status TEXT DEFAULT 'stopped',
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS bot_config_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL REFERENCES bot_configs(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    config_snapshot TEXT NOT NULL,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS bot_status (
    bot_id TEXT PRIMARY KEY REFERENCES bot_configs(id) ON DELETE CASCADE,
    pid INTEGER,
    status TEXT DEFAULT 'stopped',
    last_heartbeat TEXT,
    started_at TEXT,
    error_message TEXT,
    llm_calls_today INTEGER DEFAULT 0,
    llm_calls_reset_date TEXT,
    consecutive_errors INTEGER DEFAULT 0,
    realized_pnl REAL DEFAULT 0,
    funding_accrued REAL DEFAULT 0,
    peak_equity REAL,
    equity_state_started_at TEXT,
    run_id TEXT,
    llm_cost_today REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bot_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL REFERENCES bot_configs(id) ON DELETE CASCADE,
    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    event_trigger TEXT,
    reasoning TEXT,
    action_type TEXT,
    action_data TEXT,
    verbosity_level TEXT,
    run_id TEXT,
    cost_usd REAL,
    tokens_in INTEGER,
    tokens_out INTEGER
);

CREATE TABLE IF NOT EXISTS bot_templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    is_builtin INTEGER DEFAULT 0,
    config_snapshot TEXT NOT NULL,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

-- What a decision was shown and answered (prompt, raw reply, risk check), for
-- the decision inspector. Pruned to the newest BOT_DECISION_DETAILS_KEEP per bot.
CREATE TABLE IF NOT EXISTS bot_decision_details (
    decision_id INTEGER PRIMARY KEY REFERENCES bot_decisions(id) ON DELETE CASCADE,
    bot_id TEXT NOT NULL,
    model TEXT,
    prompt TEXT,
    response TEXT,
    parsed TEXT,
    risk_check TEXT,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_bot_decision_details_bot ON bot_decision_details (bot_id, decision_id);

-- Replays: a bot run over past candles (Bot Factory phase 4). bot_id is NULL
-- for a template replay; template_id names it instead.
CREATE TABLE IF NOT EXISTS bot_replays (
    id TEXT PRIMARY KEY,
    bot_id TEXT,
    template_id TEXT,
    arena_id TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT,
    config TEXT,
    window_start TEXT,
    window_end TEXT,
    summary TEXT,
    curve TEXT,
    benchmark TEXT,
    trades TEXT,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_bot_replays_bot ON bot_replays (bot_id, created_at);
CREATE INDEX IF NOT EXISTS idx_bot_replays_arena ON bot_replays (arena_id);

-- A model's answer to one replay prompt, so a re-run of the same bot on the
-- same bars costs nothing.
CREATE TABLE IF NOT EXISTS bot_replay_cache (
    prompt_hash TEXT PRIMARY KEY,
    model TEXT,
    response TEXT,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_bot_decisions_bot_id ON bot_decisions (bot_id);
CREATE INDEX IF NOT EXISTS idx_bot_decisions_timestamp ON bot_decisions (timestamp);
CREATE INDEX IF NOT EXISTS idx_bot_config_versions_bot_id ON bot_config_versions (bot_id);

CREATE TABLE IF NOT EXISTS hypothesis_verdict_memos (
    id TEXT PRIMARY KEY,
    hypothesis_id TEXT NOT NULL REFERENCES hypotheses(id) ON DELETE CASCADE,
    payload JSON NOT NULL,
    written_at TEXT NOT NULL,
    written_by TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hypothesis_verdict_memos_hypothesis
    ON hypothesis_verdict_memos (hypothesis_id);
"""


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _create_backtest_results_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS backtest_results (
            result_id TEXT PRIMARY KEY,
            strategy_id TEXT NOT NULL REFERENCES strategies(id) ON DELETE CASCADE,
            result_type TEXT NOT NULL DEFAULT 'backtest',
            symbol TEXT NOT NULL DEFAULT '',
            timeframe TEXT NOT NULL DEFAULT '1h',
            start_date TEXT,
            end_date TEXT,
            metrics_json TEXT NOT NULL DEFAULT '{}',
            config_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            deleted_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS backtest_result_trash (
            result_id TEXT PRIMARY KEY,
            deleted_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_backtest_results_strategy_id ON backtest_results (strategy_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_backtest_results_result_type ON backtest_results (result_type)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_backtest_results_created_at ON backtest_results (created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_backtest_results_deleted_at ON backtest_results (deleted_at)"
    )


def _ensure_backtest_results_table(conn: sqlite3.Connection, now_iso: str) -> None:
    required_columns = {
        "result_id",
        "strategy_id",
        "result_type",
        "symbol",
        "timeframe",
        "start_date",
        "end_date",
        "metrics_json",
        "config_json",
        "created_at",
        "deleted_at",
    }
    recreate_table = False
    if _table_exists(conn, "backtest_results"):
        columns = {
            str(col["name"])
            for col in conn.execute("PRAGMA table_info(backtest_results)").fetchall()
        }
        fk_rows = conn.execute("PRAGMA foreign_key_list(backtest_results)").fetchall()
        has_strategy_fk = any(
            str(row["table"]) == "strategies"
            and str(row["from"]) == "strategy_id"
            and str(row["to"]) == "id"
            for row in fk_rows
        )
        if not required_columns.issubset(columns) or not has_strategy_fk:
            recreate_table = True

    if recreate_table:
        legacy_table = f"backtest_results_legacy_v{SCHEMA_VERSION}"
        # B-22: never silently destroy rows. A legacy table left over from a
        # prior rebuild is only kept when it still held unrescued rows, so
        # move it aside to a timestamped name instead of dropping it.
        if _table_exists(conn, legacy_table):
            leftover = conn.execute(
                f"SELECT COUNT(*) AS c FROM {legacy_table}"
            ).fetchone()["c"]
            if leftover:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
                stashed = f"{legacy_table}_{stamp}"
                suffix = 0
                while _table_exists(conn, stashed):
                    suffix += 1
                    stashed = f"{legacy_table}_{stamp}_{suffix}"
                conn.execute(f"ALTER TABLE {legacy_table} RENAME TO {stashed}")
                log.error(
                    "Preserved %d unrescued legacy backtest rows from a prior "
                    "rebuild as %s before rebuilding backtest_results again.",
                    leftover,
                    stashed,
                )
            else:
                conn.execute(f"DROP TABLE {legacy_table}")
        conn.execute(f"ALTER TABLE backtest_results RENAME TO {legacy_table}")
        # Indexes rename along with the table and keep their canonical names;
        # drop them so the rebuilt table's CREATE INDEX IF NOT EXISTS calls
        # are not silently satisfied by indexes attached to the legacy table
        # (which may be kept — see the unrescued-rows guard below).
        for idx_row in conn.execute(
            f"PRAGMA index_list({legacy_table})"
        ).fetchall():
            if str(idx_row["origin"]) == "c":
                idx_name = str(idx_row["name"]).replace('"', '""')
                conn.execute(f'DROP INDEX IF EXISTS "{idx_name}"')
        _create_backtest_results_table(conn)
        legacy_columns = {
            str(col["name"])
            for col in conn.execute(f"PRAGMA table_info({legacy_table})").fetchall()
        }
        result_id_expr = (
            "NULLIF(TRIM(l.result_id), '')"
            if "result_id" in legacy_columns
            else "NULLIF(TRIM(l.id), '')"
            if "id" in legacy_columns
            else "NULLIF(TRIM(l.run_id), '')"
            if "run_id" in legacy_columns
            else None
        )
        strategy_id_expr = (
            "NULLIF(TRIM(l.strategy_id), '')"
            if "strategy_id" in legacy_columns
            else None
        )
        rescue_ran = bool(result_id_expr and strategy_id_expr)
        if result_id_expr and strategy_id_expr:
            result_type_expr = (
                "COALESCE(NULLIF(TRIM(l.result_type), ''), 'backtest')"
                if "result_type" in legacy_columns
                else "'backtest'"
            )
            symbol_expr = (
                "COALESCE(NULLIF(TRIM(l.symbol), ''), '')"
                if "symbol" in legacy_columns
                else "COALESCE(NULLIF(TRIM(l.asset), ''), '')"
                if "asset" in legacy_columns
                else "''"
            )
            timeframe_expr = (
                "COALESCE(NULLIF(TRIM(l.timeframe), ''), '1h')"
                if "timeframe" in legacy_columns
                else "'1h'"
            )
            start_expr = (
                "NULLIF(TRIM(l.start_date), '')"
                if "start_date" in legacy_columns
                else "NULLIF(TRIM(l.start), '')"
                if "start" in legacy_columns
                else "NULL"
            )
            end_expr = (
                "NULLIF(TRIM(l.end_date), '')"
                if "end_date" in legacy_columns
                else "NULLIF(TRIM(l.end), '')"
                if "end" in legacy_columns
                else "NULL"
            )
            metrics_expr = (
                "COALESCE(NULLIF(TRIM(l.metrics_json), ''), '{}')"
                if "metrics_json" in legacy_columns
                else "COALESCE(NULLIF(TRIM(l.is_metrics_json), ''), '{}')"
                if "is_metrics_json" in legacy_columns
                else "'{}'"
            )
            config_expr = (
                "COALESCE(NULLIF(TRIM(l.config_json), ''), '{}')"
                if "config_json" in legacy_columns
                else "'{}'"
            )
            created_expr = (
                "COALESCE(NULLIF(TRIM(l.created_at), ''), ?)"
                if "created_at" in legacy_columns
                else "COALESCE(NULLIF(TRIM(l.timestamp), ''), ?)"
                if "timestamp" in legacy_columns
                else "?"
            )
            deleted_expr = (
                "NULLIF(TRIM(l.deleted_at), '')"
                if "deleted_at" in legacy_columns
                else "NULL"
            )
            conn.execute(
                f"""
                INSERT OR IGNORE INTO backtest_results (
                    result_id,
                    strategy_id,
                    result_type,
                    symbol,
                    timeframe,
                    start_date,
                    end_date,
                    metrics_json,
                    config_json,
                    created_at,
                    deleted_at
                )
                SELECT
                    {result_id_expr},
                    {strategy_id_expr},
                    {result_type_expr},
                    {symbol_expr},
                    {timeframe_expr},
                    {start_expr},
                    {end_expr},
                    {metrics_expr},
                    {config_expr},
                    {created_expr},
                    {deleted_expr}
                FROM {legacy_table} l
                JOIN strategies s ON s.id = {strategy_id_expr}
                WHERE {result_id_expr} IS NOT NULL
                  AND {strategy_id_expr} IS NOT NULL
                """,
                (now_iso,),
            )
        # B-22: only drop the renamed legacy table when every row made it
        # into the rebuilt table. Rows the rescue could not carry over
        # (unrecognizable legacy schema, blank ids, orphaned strategy_id)
        # must survive for manual recovery — this is a maximize-data project.
        legacy_total = conn.execute(
            f"SELECT COUNT(*) AS c FROM {legacy_table}"
        ).fetchone()["c"]
        unrescued = legacy_total
        if rescue_ran and legacy_total:
            unrescued = conn.execute(
                f"""
                SELECT COUNT(*) AS c
                FROM {legacy_table} l
                LEFT JOIN backtest_results b ON b.result_id = {result_id_expr}
                WHERE b.result_id IS NULL
                """
            ).fetchone()["c"]
        if unrescued == 0:
            conn.execute(f"DROP TABLE IF EXISTS {legacy_table}")
        else:
            message = (
                f"backtest_results rebuild could not rescue {unrescued} of "
                f"{legacy_total} legacy rows"
                + ("" if rescue_ran else " (legacy schema unrecognizable)")
                + f"; the originals are preserved in table {legacy_table} "
                "for manual recovery."
            )
            log.error(message)
            log_activity(
                "error",
                "db.backtest_results_rebuild",
                message,
                {
                    "legacy_table": legacy_table,
                    "legacy_total": legacy_total,
                    "unrescued": unrescued,
                    "rescue_ran": rescue_ran,
                },
                conn=conn,
            )
    else:
        _create_backtest_results_table(conn)

    if _table_exists(conn, "backtest_runs"):
        conn.execute(
            """
            INSERT OR IGNORE INTO backtest_results (
                result_id,
                strategy_id,
                result_type,
                symbol,
                timeframe,
                start_date,
                end_date,
                metrics_json,
                config_json,
                created_at,
                deleted_at
            )
            SELECT
                TRIM(r.run_id),
                TRIM(r.strategy_id),
                'backtest',
                COALESCE(NULLIF(TRIM(s.symbol), ''), ''),
                COALESCE(NULLIF(TRIM(s.timeframe), ''), '1h'),
                NULL,
                NULL,
                COALESCE(NULLIF(TRIM(r.is_metrics_json), ''), '{}'),
                '{}',
                COALESCE(NULLIF(TRIM(r.timestamp), ''), ?),
                NULL
            FROM backtest_runs r
            JOIN strategies s ON s.id = r.strategy_id
            WHERE TRIM(COALESCE(r.run_id, '')) <> ''
              AND TRIM(COALESCE(r.strategy_id, '')) <> ''
            """,
            (now_iso,),
        )

    if _table_exists(conn, "backtest_result_trash"):
        conn.execute(
            """
            UPDATE backtest_results
            SET deleted_at = (
                SELECT t.deleted_at
                FROM backtest_result_trash t
                WHERE t.result_id = backtest_results.result_id
                LIMIT 1
            )
            WHERE result_id IN (SELECT result_id FROM backtest_result_trash)
            """
        )


def _ensure_strategy_recovery_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(STRATEGY_RECOVERY_SCHEMA_SQL)


def _normalize_strategy_identifiers(conn: sqlite3.Connection) -> None:
    """Keep durable strategy owners immutable, even if their original key was not numeric.

    Generated containers use S numbers. An older strategy's actual ID also
    owns signed execution records, historical settings, lab observations and
    probation sizing. A copy/delete rename would cascade through its evidence
    and strand those non-FK references. Only standalone system templates have
    a separate verified alias resolver.
    """
    from forven.config import FORVEN_LAB_DB
    from forven.migrations import normalize_report_references

    rows = conn.execute(
        """SELECT id,base_id,display_id,stage,status,owner,source
           FROM strategies ORDER BY created_at,id"""
    ).fetchall()
    if not rows:
        return
    counter = conn.execute("SELECT next_val FROM container_counters WHERE prefix='S'").fetchone()[0]
    # Reserve real S numbers before considering a legacy base_id or display
    # label. A template inserted first must never take a later owner's ID.
    canonical = {
        row["id"]: int(row["id"][1:]) for row in rows
        if isinstance(row["id"], str) and re.fullmatch(r"[Ss][0-9]{1,18}", row["id"])
        and int(row["id"][1:]) > 0
    }
    reserved = set(canonical.values())
    # An old S1 can coexist with S00001. Let the canonical spelling keep 1.
    rows.sort(key=lambda r: r["id"] not in canonical or
              r["id"] != format_prefixed_id("S", canonical[r["id"]]))
    assigned: set[int] = set()
    next_base = max(counter, max(reserved, default=0) + 1)
    templates: dict[str, str] = {}
    for row in rows:
        sid = row["id"]
        base = canonical.get(sid)
        if base is None or base in assigned:
            base = row["base_id"]
            if not isinstance(base, int) or base <= 0:
                base = _extract_numeric_suffix(row["display_id"], expected_prefix="S")
            if not base or base in reserved or base >= 2**63 - 1:
                base = None
        if base is None or base in assigned:
            while next_base in assigned:
                next_base += 1
            base = next_base
            next_base += 1
        assigned.add(base)
        if (row["owner"] == "system" and row["source"] in {"prebuilt", "manual_adhoc"}
                and row["stage"] == row["status"] == "prebuilt" and sid not in canonical
                and isinstance(sid, str)):
            templates[sid] = format_prefixed_id("S", base)
        conn.execute(
            "UPDATE strategies SET base_id=?,display_id=id,last_prefix='S' WHERE id=? "
            "AND (base_id IS NOT ? OR display_id IS NOT id OR last_prefix IS NOT 'S')", (base, sid, base),
        )
    conn.execute(
        "UPDATE container_counters SET next_val=MAX(next_val,?) WHERE prefix='S'", (max(assigned) + 1,),
    )
    normalize_report_references(conn, templates, FORVEN_LAB_DB)


def _task_history_labels(conn: sqlite3.Connection, candidates: set[str]) -> set[str]:
    """Keep the original labels of runs cited by records with no safe relinking path."""
    wanted = json.dumps(sorted(candidates))
    reserved: set[str] = set()
    for table, column in (
        ("task_audit_log", "task_id"),
        ("agent_task_messages", "task_display_id"),
        ("tool_truncations", "task_display_id"),
        ("strategies", "origin_task_id"),
        ("quant_skills_history", "evidence_task_id"),
        ("skill_outcome_events", "evidence_task_id"),
        ("research_attempts", "task_display_id"),
        ("research_handoffs", "origin_task_id"),
    ):
        # This runs before all versions have installed the optional tables.
        if not any(row["name"] == column for row in conn.execute(f"PRAGMA table_info({table})")):
            continue
        reserved.update(row[0] for row in conn.execute(
            f"SELECT DISTINCT {column} FROM {table} WHERE {column} IN (SELECT value FROM json_each(?))",
            (wanted,),
        ))
    return reserved


def _task_display_id_updates(conn: sqlite3.Connection) -> dict[int, str]:
    """Move approval references with their original tasks in the migration transaction."""
    previous = {
        row["id"]: str(row["display_id"] or "").strip()
        for row in conn.execute("SELECT id, display_id FROM agent_tasks ORDER BY id")
    }
    moves: dict[int, str] = {}
    for task_id, old in previous.items():
        new = format_prefixed_id("T", task_id)
        if old != new:
            moves[task_id] = new
    if not moves:
        return {}

    # An older T counter could lag the rowid. Resolve against the entire old
    # table, including finished and archived tasks, before changing any label.
    owners: dict[str, int | None] = {}
    for task_id, display in previous.items():
        if display:
            owners[display] = None if display in owners else task_id
    reserved = _task_history_labels(conn, set(moves.values()) | {previous[key] for key in moves if previous[key]})
    repairs: list[tuple[int, sqlite3.Row, dict]] = []
    for row in conn.execute("SELECT id, approval_type, target_type, target_id, payload FROM approvals"):
        payload = _parse_json_value(row["payload"]) if row["payload"] else {}
        link = str(payload.get("task_display_id") or "").strip() if isinstance(payload, dict) else ""
        if row["target_type"] != "task" and row["approval_type"] != "task_approval":
            # Other reviews can show a linked task in their audit context.
            if link:
                reserved.add(link)
            continue
        target = str(row["target_id"] or "").strip()
        labels = {link, target if not target.isdecimal() else ""} - {""}
        if not labels:
            continue
        numeric, display = approval_task_ref({**row, "payload": payload})
        owner = owners.get(display) if display else None
        if (owner is None or numeric not in (None, owner) or labels != {display}
                or not isinstance(payload, dict) or "_legacy_task_link" in payload):
            reserved.update(labels)
        elif owner in moves:
            repairs.append((owner, row, payload))

    # Keeping an ambiguous or missing label also prevents a different task
    # taking it. Follow that task's old label until the collision chain ends.
    incoming = {new: previous[task_id] for task_id, new in moves.items()}
    pending = list(reserved)
    while pending:
        old = incoming.get(pending.pop())
        if old and old not in reserved:
            reserved.add(old)
            pending.append(old)
    moves = {
        task_id: new for task_id, new in moves.items()
        if new not in reserved and previous[task_id] not in reserved
    }
    for owner, row, payload in repairs:
        if owner not in moves:
            continue
        target = row["target_id"]
        payload["_legacy_task_link"] = {"target_id": target, "task_display_id": payload.get("task_display_id")}
        if str(target or "").strip() == previous[owner] and not previous[owner].isdecimal():
            target = moves[owner]
        if payload.get("task_display_id"):
            payload["task_display_id"] = moves[owner]
        conn.execute(
            "UPDATE approvals SET target_id=?,payload=? WHERE id=?",
            (target, json.dumps(payload), row["id"]),
        )
    return moves


def _run_migrations(conn: sqlite3.Connection):
    """Run additive schema migrations for existing databases."""
    version_row = conn.execute("SELECT MAX(version) AS version FROM schema_version").fetchone()
    current_version = int(version_row["version"] or 0) if version_row else 0
    # The retired schema-v10 reset deleted every strategy, cascading through
    # its evidence. Preserve research histories. A pre-v10 execution book
    # needs explicit reconciliation before any newer worker can start it.
    if current_version < 10:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(strategies)")}
        live = any(conn.execute(
            f"SELECT 1 FROM strategies WHERE lower(trim({field})) IN "
            "('live','deployed','live_graduated','graduated','probation') LIMIT 1"
        ).fetchone() for field in ("stage", "status") if field in columns)
        if live or conn.execute("SELECT 1 FROM portfolio_positions LIMIT 1").fetchone() or conn.execute(
            "SELECT 1 FROM trades WHERE upper(trim(status))='OPEN' LIMIT 1"
        ).fetchone():
            raise RuntimeError(
                "Upgrade paused. Reconcile the pre-v10 execution book with the original account and "
                "use the matching application and profile backup before retrying."
            )
    now_iso = _now()

    _ensure_column(conn, "agents", "discord_token", "TEXT")
    _ensure_column(conn, "agents", "visibility", "TEXT DEFAULT 'visible'")
    _ensure_column(conn, "trades", "signal_entry_price", "REAL")
    _ensure_column(conn, "strategies", "runtime_type", "TEXT")
    _ensure_column(conn, "trades", "signal_exit_price", "REAL")
    _ensure_column(conn, "trades", "fill_entry_price", "REAL")
    _ensure_column(conn, "trades", "fill_exit_price", "REAL")
    _ensure_column(conn, "trades", "execution_type", "TEXT DEFAULT 'live'")
    _ensure_column(conn, "trades", "entry_slippage_bps", "REAL")
    _ensure_column(conn, "trades", "exit_slippage_bps", "REAL")
    # Execution-quality watchdog: decision-lag component of the expected-vs-actual
    # fill skew (expected -> mark-at-execution, adverse-positive bps); the remainder
    # of entry/exit_slippage_bps is venue slippage (mark -> fill).
    _ensure_column(conn, "trades", "entry_lag_bps", "REAL")
    _ensure_column(conn, "trades", "exit_lag_bps", "REAL")
    # Fee-net PnL so the paper gate rehearses live economics. Paper fills already
    # carry realized slippage (entry/exit_slippage_bps), so only exchange fees are
    # deducted here; gross pnl_pct/pnl_usd are left untouched for other consumers.
    _ensure_column(conn, "trades", "fees_pct", "REAL")
    _ensure_column(conn, "trades", "net_pnl_pct", "REAL")
    _ensure_column(conn, "trades", "strategy_id", "TEXT")
    _ensure_column(conn, "trades", "display_id", "TEXT")
    _ensure_column(conn, "trades", "strategy_name", "TEXT")
    _ensure_column(conn, "trades", "symbol", "TEXT")
    _ensure_column(conn, "trades", "pnl", "REAL")
    _ensure_column(conn, "trades", "timeframe", "TEXT")
    _ensure_column(conn, "trades", "source", "TEXT")
    _ensure_column(conn, "trades", "created_at", "TEXT")
    # RETRY-STORM-1: first-class exchange rejection reason for FAILED opens (was
    # buried in the signal_data blob) — read by the failed-open retry brake and
    # queryable for storm diagnosis.
    _ensure_column(conn, "trades", "failure_reason", "TEXT")
    _ensure_column(conn, "agent_tasks", "strategy_id", "TEXT")
    _ensure_column(conn, "agent_tasks", "display_id", "TEXT")
    _ensure_column(conn, "agent_tasks", "audit_log", "JSON DEFAULT '[]'")
    _ensure_column(conn, "agent_tasks", "retry_at", "TEXT")
    _ensure_column(conn, "agent_tasks", "feedback", "TEXT")
    _ensure_column(conn, "agent_tasks", "decision", "TEXT")
    # Token/cost tracking (Phase 4 of agent upgrade)
    _ensure_column(conn, "agent_tasks", "input_tokens", "INTEGER DEFAULT 0")
    _ensure_column(conn, "agent_tasks", "output_tokens", "INTEGER DEFAULT 0")
    _ensure_column(conn, "agent_tasks", "total_tokens", "INTEGER DEFAULT 0")
    _ensure_column(conn, "agent_tasks", "provider", "TEXT")
    _ensure_column(conn, "agent_tasks", "model_id", "TEXT")
    # Hermes-inspired Phase 0: USD cost rollup per agent task
    _ensure_column(conn, "agent_tasks", "cost_usd", "REAL DEFAULT 0")
    # Hermes-inspired Phase 1: link agent_task back to the Brain decision
    # that originated it. Used by outcome backfill (P1-T07) to map terminal
    # strategy transitions back to the decision and update outcome_observed.
    _ensure_column(conn, "agent_tasks", "brain_decision_id", "INTEGER")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_brain_decision "
        "ON agent_tasks(brain_decision_id) WHERE brain_decision_id IS NOT NULL"
    )
    _ensure_column(conn, "agent_tasks", "dismissed_at", "TEXT")
    _ensure_column(conn, "agent_tasks", "dismissed_by", "TEXT")
    _ensure_column(conn, "agent_tasks", "dismissed_note", "TEXT")
    # Agent context persistence (Phase 5 of agent upgrade)
    _ensure_column(conn, "agents", "conversation_state", "JSON DEFAULT '[]'")
    _ensure_column(conn, "strategies", "owner", "TEXT DEFAULT 'brain'")
    _ensure_column(conn, "strategies", "stage", "TEXT DEFAULT 'quick_screen'")
    _ensure_column(conn, "strategies", "base_id", "INTEGER")
    _ensure_column(conn, "strategies", "display_id", "TEXT")
    # Operator-editable friendly name that overrides the canonical {ASSET}-{TYPE}-{ID}
    # name in the UI. NULL = fall back to the canonical name. Kept separate from `name`
    # so the placeholder-repair pass and naming convention never clobber operator intent.
    _ensure_column(conn, "strategies", "display_name", "TEXT")
    _ensure_column(conn, "strategies", "audit_summary", "JSON")
    _ensure_column(conn, "strategies", "market_pot", "TEXT")
    _ensure_column(conn, "strategies", "last_prefix", "TEXT")
    _ensure_column(conn, "tasks", "retry_at", "TEXT")
    _ensure_column(conn, "tasks", "retry_count", "INTEGER DEFAULT 0")
    _ensure_column(conn, "tasks", "dismissed_at", "TEXT")
    _ensure_column(conn, "tasks", "dismissed_by", "TEXT")
    _ensure_column(conn, "tasks", "dismissed_note", "TEXT")
    _ensure_column(conn, "portfolio_positions", "strategy_id", "TEXT")
    _ensure_column(conn, "trade_slippage_audit", "strategy_id", "TEXT")
    _ensure_column(conn, "approvals", "owner", "TEXT DEFAULT 'ceo'")
    # Phase 5 / P5-T01: smart-approval columns
    _ensure_column(conn, "approvals", "expires_at", "TEXT")
    _ensure_column(conn, "approvals", "classifier_recommendation", "TEXT")
    _ensure_column(conn, "approvals", "classifier_reasoning", "TEXT")
    _ensure_column(conn, "approvals", "classifier_model", "TEXT")
    _ensure_column(conn, "approvals", "classifier_at", "TEXT")
    _ensure_column(conn, "approvals", "auto_approved", "INTEGER DEFAULT 0")
    _ensure_column(conn, "approvals", "escalated_at", "TEXT")
    _ensure_column(conn, "approvals", "escalated_to", "TEXT")
    # Phase 5 / P5-T01: ensure new tables exist on upgraded dbs
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_toolset_overrides (
            agent_id TEXT NOT NULL,
            context TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_by TEXT,
            PRIMARY KEY (agent_id, context, tool_name)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_toolset_overrides_agent_ctx "
        "ON agent_toolset_overrides (agent_id, context)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS brain_routines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            prompt TEXT NOT NULL,
            cron_expr TEXT NOT NULL,
            tools_context TEXT NOT NULL DEFAULT 'scheduled',
            skills_json JSON,
            channel TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_by TEXT,
            approval_id INTEGER,
            last_run_at TEXT,
            last_status TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_brain_routines_enabled ON brain_routines (enabled)"
    )
    _ensure_column(conn, "brain_routines", "channel", "TEXT")
    _ensure_column(conn, "strategies", "model", "TEXT")
    _ensure_column(conn, "strategies", "model_id", "TEXT")
    _ensure_column(conn, "strategies", "source", "TEXT")
    _ensure_column(conn, "strategies", "source_ref", "TEXT")
    _ensure_column(conn, "strategies", "stage_changed_at", "TEXT")
    _ensure_column(conn, "strategies", "compatible_regimes", "JSON")
    _ensure_column(conn, "strategies", "hypothesis_id", "TEXT")
    # Write-through snapshot of the last computed Deflated Sharpe (advisory;
    # list views display it without paying the per-strategy computation).
    _ensure_column(conn, "strategies", "deflated_sharpe", "REAL")
    _ensure_column(conn, "strategies", "deflated_sharpe_at", "TEXT")
    _ensure_column(conn, "hypotheses", "display_id", "TEXT")
    _ensure_column(conn, "hypotheses", "manager_state", "TEXT NOT NULL DEFAULT 'active'")
    _ensure_column(conn, "hypotheses", "archived_at", "TEXT")
    _ensure_column(conn, "hypotheses", "deleted_at", "TEXT")
    _ensure_column(conn, "hypotheses", "restored_at", "TEXT")
    _ensure_column(conn, "hypothesis_artifacts", "cached_content", "TEXT")
    _ensure_column(conn, "hypothesis_artifacts", "cached_content_hash", "TEXT")
    _ensure_column(conn, "hypothesis_artifacts", "cached_at", "TEXT")
    _ensure_column(conn, "hypothesis_artifacts", "content_bytes", "INTEGER")
    _ensure_column(conn, "hypotheses", "operator_notes", "TEXT")
    _ensure_column(conn, "hypotheses", "verdict_memo", "JSON")
    _ensure_column(conn, "hypotheses", "verdict_memo_at", "TEXT")
    _ensure_column(conn, "hypotheses", "verdict_memo_by", "TEXT")
    _ensure_column(conn, "hypotheses", "last_dispatched_at", "TEXT")
    _ensure_column(conn, "hypotheses", "protection_status", "TEXT NOT NULL DEFAULT 'unprotected'")
    _ensure_column(conn, "hypotheses", "protected_at", "TEXT")
    _ensure_column(conn, "hypotheses", "protected_by", "TEXT")
    _ensure_column(conn, "hypotheses", "initial_viability_evidence_id", "TEXT")
    _ensure_column(conn, "hypotheses", "contested_at", "TEXT")
    _ensure_column(conn, "hypotheses", "archive_reason", "TEXT")
    # What the thesis needs from the runtime (cross-asset / multi-timeframe
    # joins, external inputs), declared at create/refine; readiness enforces it.
    _ensure_column(conn, "hypotheses", "feasibility", "JSON")
    # The result that would show the idea is wrong, written with the idea.
    _ensure_column(conn, "hypotheses", "disproof", "TEXT")
    _ensure_column(conn, "strategies", "origin_crucible_id", "TEXT")
    _ensure_column(conn, "strategies", "origin_agent_id", "TEXT")
    _ensure_column(conn, "strategies", "origin_task_id", "TEXT")
    _ensure_column(conn, "strategies", "origin_model", "TEXT")
    # Pipeline inflation fix: demotion tracking + failure reason
    _ensure_column(conn, "strategies", "demotion_count", "INTEGER DEFAULT 0")
    _ensure_column(conn, "strategies", "status_reason", "TEXT")
    # P3-3: Strategy archetype fingerprint
    _ensure_column(conn, "strategies", "archetype_fingerprint", "JSON")
    _ensure_column(conn, "scheduler_jobs", "running_since", "TEXT")
    _ensure_column(conn, "agent_tasks", "retry_count", "INTEGER DEFAULT 0")
    _ensure_column(conn, "agent_tasks", "source", "TEXT DEFAULT 'system'")
    _ensure_column(conn, "tasks", "source", "TEXT DEFAULT 'system'")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS hypotheses (
            id TEXT PRIMARY KEY,
            display_id TEXT,
            title TEXT NOT NULL,
            market_thesis TEXT NOT NULL,
            mechanism TEXT NOT NULL,
            why_now TEXT,
            target_assets JSON NOT NULL,
            target_timeframes JSON NOT NULL,
            lane TEXT NOT NULL,
            source_type TEXT NOT NULL,
            origin_agent_id TEXT,
            origin_role TEXT,
            origin_model TEXT,
            origin_model_id TEXT,
            novelty_score REAL NOT NULL DEFAULT 0.0,
            derived_from_hypothesis_id TEXT REFERENCES hypotheses(id) ON DELETE SET NULL,
            status TEXT NOT NULL DEFAULT 'proposed',
            manager_state TEXT NOT NULL DEFAULT 'active',
            archived_at TEXT,
            deleted_at TEXT,
            restored_at TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS hypothesis_artifacts (
            id TEXT PRIMARY KEY,
            hypothesis_id TEXT NOT NULL REFERENCES hypotheses(id) ON DELETE CASCADE,
            source_type TEXT NOT NULL,
            source_title TEXT NOT NULL,
            source_ref TEXT NOT NULL,
            claimed_edge TEXT NOT NULL,
            implementation_summary TEXT NOT NULL,
            adaptation_notes TEXT,
            caveats TEXT,
            cached_content TEXT,
            cached_content_hash TEXT,
            cached_at TEXT,
            content_bytes INTEGER,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS data_gaps (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            missing_dataset TEXT NOT NULL,
            missing_fields JSON NOT NULL DEFAULT '[]',
            why_it_matters TEXT,
            request_count INTEGER NOT NULL DEFAULT 1,
            priority_score REAL NOT NULL DEFAULT 0.0,
            dedupe_key TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS data_gap_links (
            id TEXT PRIMARY KEY,
            data_gap_id TEXT NOT NULL REFERENCES data_gaps(id) ON DELETE CASCADE,
            hypothesis_id TEXT REFERENCES hypotheses(id) ON DELETE CASCADE,
            strategy_id TEXT REFERENCES strategies(id) ON DELETE CASCADE,
            requested_by_agent_id TEXT,
            requested_by_model TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            CHECK (hypothesis_id IS NOT NULL OR strategy_id IS NOT NULL)
        )"""
    )
    conn.executescript(
        """
        CREATE TRIGGER IF NOT EXISTS trg_strategies_hypothesis_insert
        BEFORE INSERT ON strategies
        FOR EACH ROW
        WHEN NEW.hypothesis_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM hypotheses WHERE id = NEW.hypothesis_id)
        BEGIN
            SELECT RAISE(ABORT, 'invalid hypothesis_id');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_strategies_hypothesis_update
        BEFORE UPDATE OF hypothesis_id ON strategies
        FOR EACH ROW
        WHEN NEW.hypothesis_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM hypotheses WHERE id = NEW.hypothesis_id)
        BEGIN
            SELECT RAISE(ABORT, 'invalid hypothesis_id');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_hypotheses_parent_insert
        BEFORE INSERT ON hypotheses
        FOR EACH ROW
        WHEN NEW.derived_from_hypothesis_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM hypotheses WHERE id = NEW.derived_from_hypothesis_id)
        BEGIN
            SELECT RAISE(ABORT, 'invalid derived_from_hypothesis_id');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_hypotheses_parent_update
        BEFORE UPDATE OF derived_from_hypothesis_id ON hypotheses
        FOR EACH ROW
        WHEN NEW.derived_from_hypothesis_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM hypotheses WHERE id = NEW.derived_from_hypothesis_id)
        BEGIN
            SELECT RAISE(ABORT, 'invalid derived_from_hypothesis_id');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_hypotheses_delete_cleanup
        BEFORE DELETE ON hypotheses
        FOR EACH ROW
        BEGIN
            UPDATE strategies SET hypothesis_id = NULL WHERE hypothesis_id = OLD.id;
            UPDATE hypotheses SET derived_from_hypothesis_id = NULL WHERE derived_from_hypothesis_id = OLD.id;
        END;
        CREATE TRIGGER IF NOT EXISTS trg_data_gap_links_parent_insert
        BEFORE INSERT ON data_gap_links
        FOR EACH ROW
        WHEN NEW.hypothesis_id IS NULL AND NEW.strategy_id IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'data_gap_links requires hypothesis_id or strategy_id');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_data_gap_links_parent_update
        BEFORE UPDATE OF hypothesis_id, strategy_id ON data_gap_links
        FOR EACH ROW
        WHEN NEW.hypothesis_id IS NULL AND NEW.strategy_id IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'data_gap_links requires hypothesis_id or strategy_id');
        END;
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_strategies_hypothesis_id ON strategies (hypothesis_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hypotheses_lane ON hypotheses (lane)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hypotheses_status ON hypotheses (status)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_hypotheses_display_id ON hypotheses (display_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hypothesis_artifacts_hypothesis_id ON hypothesis_artifacts (hypothesis_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_data_gaps_rank "
        "ON data_gaps (priority_score DESC, request_count DESC, updated_at DESC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_data_gap_links_gap_id ON data_gap_links (data_gap_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_data_gap_links_hypothesis_id ON data_gap_links (hypothesis_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_data_gap_links_strategy_id ON data_gap_links (strategy_id)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS container_counters (prefix TEXT PRIMARY KEY, next_val INTEGER NOT NULL DEFAULT 1)"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS task_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            agent_id TEXT,
            tool_name TEXT NOT NULL,
            input_json JSON,
            output_summary TEXT,
            duration_ms INTEGER,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_audit_task_id ON task_audit_log (task_id)"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS archived_strategies (
            id TEXT PRIMARY KEY,
            original_data JSON NOT NULL,
            archived_at TEXT NOT NULL,
            archived_by TEXT DEFAULT 'system',
            reason TEXT
        )"""
    )

    # Pipeline inflation fix: migration snapshots for rollback safety
    conn.execute(
        """CREATE TABLE IF NOT EXISTS migration_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_id TEXT NOT NULL UNIQUE,
            strategy_id TEXT NOT NULL,
            snapshot_json JSON NOT NULL,
            reason TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_migration_snapshots_strategy ON migration_snapshots (strategy_id)"
    )
    # Pipeline inflation fix: mutation audit log for agent param changes
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mutation_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            field_name TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mutation_audit_strategy ON mutation_audit_log (strategy_id)"
    )

    conn.execute("INSERT OR IGNORE INTO container_counters (prefix, next_val) VALUES ('S', 1)")
    conn.execute("INSERT OR IGNORE INTO container_counters (prefix, next_val) VALUES ('H', 1)")
    conn.execute("INSERT OR IGNORE INTO container_counters (prefix, next_val) VALUES ('B', 1)")
    conn.execute("INSERT OR IGNORE INTO container_counters (prefix, next_val) VALUES ('T', 1)")
    conn.execute("INSERT OR IGNORE INTO container_counters (prefix, next_val) VALUES ('E', 1)")
    _ensure_backtest_results_table(conn, now_iso)
    _ensure_strategy_recovery_tables(conn)
    conn.execute(
        """
        UPDATE agents
        SET visibility = 'visible'
        WHERE NULLIF(TRIM(COALESCE(visibility, '')), '') IS NULL
        """
    )

    # An old review request never granted permission to deploy. Preserve a
    # real stage if only its status alias is stale. Keep operator evidence and
    # decisions intact, including approvals that have not yet been reviewed.
    review_params = tuple(sorted(LEGACY_REVIEW_STAGES))
    review_slots = ",".join("?" for _ in review_params)
    conn.execute(
        "UPDATE strategies SET stage='quick_screen', status='quick_screen', owner='simulation-agent', "
        "status_reason=COALESCE(NULLIF(TRIM(status_reason), ''), ?) "
        f"WHERE LOWER(TRIM(COALESCE(NULLIF(TRIM(stage), ''), status, ''))) IN ({review_slots})",
        (_REVIEW_REVALIDATION, *review_params),
    )
    conn.execute(
        f"UPDATE strategies SET status=stage WHERE LOWER(TRIM(status)) IN ({review_slots})",
        review_params,
    )

    conn.execute(
        "UPDATE strategies "
        "SET stage = CASE "
        "WHEN NULLIF(TRIM(stage), '') IS NULL THEN CASE LOWER(TRIM(COALESCE(status, ''))) "
        "    WHEN 'researching' THEN 'quick_screen' "
        "    WHEN 'developing' THEN 'quick_screen' "
        "    WHEN 'backtesting' THEN 'gauntlet' "
        "    WHEN 'gauntlet' THEN 'gauntlet' "
        "    WHEN 'research_only' THEN 'archived' "
        "    WHEN 'backtest_failed' THEN 'backtest_failed' "
        "    WHEN 'rejected' THEN 'rejected' "
        "    WHEN 'archived' THEN 'archived' "
        "    WHEN 'retired' THEN 'archived' "
        "    WHEN 'trash' THEN 'archived' "
        "    WHEN 'killed' THEN 'archived' "
        "    ELSE 'quick_screen' "
        "END "
        "ELSE TRIM(stage) "
        "END WHERE NULLIF(TRIM(stage), '') IS NULL OR stage <> TRIM(stage)"
    )
    conn.execute(
        "UPDATE strategies "
        "SET status = CASE "
        "WHEN NULLIF(TRIM(status), '') IS NULL THEN COALESCE(NULLIF(TRIM(stage), ''), 'quick_screen') "
        "WHEN LOWER(TRIM(status)) = 'quick_screen' "
        "AND NULLIF(TRIM(stage), '') IS NOT NULL "
        "AND LOWER(TRIM(stage)) <> 'quick_screen' "
        "THEN TRIM(stage) "
        "ELSE TRIM(status) "
        "END WHERE NULLIF(TRIM(status), '') IS NULL OR status <> TRIM(status) "
        "OR (LOWER(TRIM(status))='quick_screen' AND LOWER(TRIM(stage)) <> 'quick_screen')"
    )
    conn.execute(
        "UPDATE strategies "
        "SET stage = CASE LOWER(TRIM(COALESCE(stage, ''))) "
        "WHEN 'researching' THEN 'quick_screen' "
        "WHEN 'developing' THEN 'quick_screen' "
        "WHEN 'backtesting' THEN 'gauntlet' "
        "WHEN 'paper' THEN 'paper' "
        "WHEN 'papertrading' THEN 'paper' "
        "WHEN 'paper-trading' THEN 'paper' "
        "WHEN 'paper_trading' THEN 'paper' "
        "WHEN 'deployed' THEN 'live_graduated' "
        "WHEN 'retired' THEN 'archived' "
        "WHEN 'trash' THEN 'archived' "
        "WHEN 'killed' THEN 'archived' "
        "ELSE stage END "
        "WHERE LOWER(stage) IN ('researching','developing','backtesting','papertrading',"
        "'paper-trading','paper_trading','deployed','retired','trash','killed') "
        "OR (LOWER(stage)='paper' AND stage<>'paper')"
    )
    conn.execute(
        "UPDATE strategies "
        "SET status = CASE LOWER(TRIM(COALESCE(status, ''))) "
        "WHEN 'researching' THEN 'quick_screen' "
        "WHEN 'developing' THEN 'quick_screen' "
        "WHEN 'backtesting' THEN 'gauntlet' "
        "WHEN 'paper' THEN 'paper' "
        "WHEN 'papertrading' THEN 'paper' "
        "WHEN 'paper-trading' THEN 'paper' "
        "WHEN 'paper_trading' THEN 'paper' "
        "WHEN 'deployed' THEN 'live_graduated' "
        "WHEN 'retired' THEN 'archived' "
        "WHEN 'trash' THEN 'archived' "
        "WHEN 'killed' THEN 'archived' "
        "ELSE status END "
        "WHERE LOWER(status) IN ('researching','developing','backtesting','papertrading',"
        "'paper-trading','paper_trading','deployed','retired','trash','killed') "
        "OR (LOWER(status)='paper' AND status<>'paper')"
    )
    conn.execute(
        "UPDATE strategies "
        "SET stage_changed_at = ("
        "    SELECT MAX(created_at) FROM strategy_events "
        "    WHERE strategy_events.strategy_id = strategies.id "
        "      AND LOWER(TRIM(COALESCE(strategy_events.to_state, ''))) = "
        "          LOWER(TRIM(COALESCE(strategies.stage, strategies.status, 'quick_screen')))"
        ") "
        "WHERE stage_changed_at IS NULL OR TRIM(stage_changed_at) = ''"
    )
    conn.execute(
        "UPDATE strategies "
        "SET stage_changed_at = COALESCE(NULLIF(TRIM(created_at), ''), updated_at, ?) "
        "WHERE stage_changed_at IS NULL OR TRIM(stage_changed_at) = ''",
        (now_iso,),
    )
    conn.execute(
        "UPDATE strategies "
        "SET runtime_type = TRIM(COALESCE(type, '')) "
        "WHERE runtime_type IS NULL OR TRIM(runtime_type) = ''",
    )
    _repair_strategy_generic_placeholders(conn, now_iso)
    conn.execute(
        "UPDATE agent_tasks SET audit_log = '[]' WHERE audit_log IS NULL OR TRIM(audit_log) = ''"
    )

    # Normalize task IDs only when the original approval links remain intact.
    for task_id, expected_display_id in _task_display_id_updates(conn).items():
        conn.execute(
            "UPDATE agent_tasks SET display_id = ? WHERE id = ?",
            (expected_display_id, task_id),
        )
    max_task_row = conn.execute("SELECT MAX(id) AS max_id FROM agent_tasks").fetchone()
    max_task_id = int(max_task_row["max_id"] or 0) if max_task_row else 0
    conn.execute(
        "UPDATE container_counters SET next_val = ? WHERE prefix = 'T'",
        (max_task_id + 1,),
    )

    duplicate_rows = conn.execute(
        "SELECT strategy_id, type, GROUP_CONCAT(id) AS ids "
        "FROM agent_tasks "
        "WHERE status IN ('pending', 'running') "
        "AND strategy_id IS NOT NULL AND TRIM(strategy_id) <> '' "
        "GROUP BY strategy_id, type HAVING COUNT(*) > 1"
    ).fetchall()
    for row in duplicate_rows:
        ids_raw = str(row["ids"] or "").split(",")
        task_ids = sorted({int(v) for v in ids_raw if str(v).strip().isdigit()})
        if len(task_ids) <= 1:
            continue
        stale_ids = task_ids[:-1]
        placeholders = ",".join("?" for _ in stale_ids)
        conn.execute(
            f"UPDATE agent_tasks SET status='failed', error=?, completed_at=?, retry_at=NULL "
            f"WHERE id IN ({placeholders}) AND status IN ('pending', 'running')",
            (
                "Superseded by newer duplicate task for same strategy/type",
                now_iso,
                *stale_ids,
            ),
        )
    _normalize_strategy_identifiers(conn)

    hypothesis_rows = conn.execute(
        "SELECT id, display_id FROM hypotheses ORDER BY datetime(created_at) ASC, id ASC"
    ).fetchall()
    # Reserve every existing canonical number before filling gaps. An older
    # unnumbered record can precede a valid H00001 in creation order.
    used_hypothesis_numbers = {
        number for row in hypothesis_rows
        if (number := _extract_numeric_suffix(row["display_id"], expected_prefix="H")) is not None
        and row["display_id"] == format_prefixed_id("H", number)
    }
    next_hypothesis_number = 1
    for hypothesis_row in hypothesis_rows:
        hypothesis_internal_id = str(hypothesis_row["id"] or "").strip()
        if not hypothesis_internal_id:
            continue
        current_display_id = str(hypothesis_row["display_id"] or "").strip()
        if hypothesis_internal_id == "HYP-LEGACY" and current_display_id == "H000":
            # The archived legacy bucket has a reserved zero ID. It must never
            # take the first real developer hypothesis's display number.
            continue
        parsed_number = _extract_numeric_suffix(current_display_id, expected_prefix="H")
        if parsed_number is not None and hypothesis_row["display_id"] == format_prefixed_id("H", parsed_number):
            continue
        if parsed_number is None or parsed_number in used_hypothesis_numbers:
            while next_hypothesis_number in used_hypothesis_numbers:
                next_hypothesis_number += 1
            parsed_number = next_hypothesis_number
        used_hypothesis_numbers.add(parsed_number)
        next_hypothesis_number = max(next_hypothesis_number, parsed_number + 1)
        normalized_display_id = format_prefixed_id("H", parsed_number)
        if current_display_id != normalized_display_id:
            conn.execute(
                "UPDATE hypotheses SET display_id = ? WHERE id = ?",
                (normalized_display_id, hypothesis_internal_id),
            )

    conn.execute(
        "UPDATE container_counters SET next_val = ? WHERE prefix = 'H'",
        ((max(used_hypothesis_numbers) + 1) if used_hypothesis_numbers else 1,),
    )

    # Ensure table exists before normalizing backtest run IDs on clean installs.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS backtest_runs (
            run_id TEXT PRIMARY KEY,
            strategy_id TEXT NOT NULL,
            is_metrics_json TEXT,
            oos_metrics_json TEXT,
            robustness_score REAL,
            timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )"""
    )

    # Normalize backtest run IDs to canonical B00001 format.
    run_rows = conn.execute(
        "SELECT run_id FROM backtest_runs ORDER BY run_id"
    ).fetchall()
    used_backtest_numbers: set[int] = set()
    next_backtest_number = 1
    backtest_id_map: list[tuple[str, str]] = []
    for run_row in run_rows:
        old_run_id = str(run_row["run_id"] or "").strip()
        if not old_run_id:
            continue
        parsed = _extract_numeric_suffix(old_run_id, expected_prefix="B")
        if parsed is not None and parsed not in used_backtest_numbers:
            run_number = parsed
        else:
            while next_backtest_number in used_backtest_numbers:
                next_backtest_number += 1
            run_number = next_backtest_number
            next_backtest_number += 1
        used_backtest_numbers.add(run_number)
        new_run_id = format_prefixed_id("B", run_number)
        if new_run_id != old_run_id:
            backtest_id_map.append((old_run_id, new_run_id))
    if backtest_id_map:
        backtest_columns = [
            str(col["name"])
            for col in conn.execute("PRAGMA table_info(backtest_runs)").fetchall()
            if str(col["name"]) != "run_id"
        ]
        backtest_column_sql = ", ".join(backtest_columns)
        backtest_placeholder_sql = ", ".join("?" for _ in backtest_columns)
        for old_run_id, new_run_id in backtest_id_map:
            if conn.execute(
                "SELECT 1 FROM backtest_runs WHERE run_id = ?",
                (new_run_id,),
            ).fetchone():
                continue
            row = conn.execute(
                f"SELECT {backtest_column_sql} FROM backtest_runs WHERE run_id = ?",
                (old_run_id,),
            ).fetchone()
            if not row:
                continue
            conn.execute(
                f"INSERT INTO backtest_runs (run_id, {backtest_column_sql}) VALUES (?, {backtest_placeholder_sql})",
                (new_run_id, *[row[col] for col in backtest_columns]),
            )
            conn.execute(
                "DELETE FROM backtest_runs WHERE run_id = ?",
                (old_run_id,),
            )
    max_backtest_number = max(used_backtest_numbers) if used_backtest_numbers else 0
    conn.execute(
        "UPDATE container_counters SET next_val = ? WHERE prefix = 'B'",
        (max_backtest_number + 1,),
    )

    # Execution keys are immutable. Renumbering a closed row by its place in
    # history would break recovery links, logs and external audit references.
    # Honor every historical decimal E key and any already-reserved counter.
    # SQLite saturates an overflowing CAST at INT64_MAX. Such imported labels
    # (and labels with a suffix, e.g. E0042-partial) are opaque, not counters.
    conn.execute("""
        UPDATE container_counters SET next_val = MAX(next_val, (
            SELECT COALESCE(MAX(CAST(SUBSTR(id, 2) AS INTEGER)), 0) + 1
            FROM trades
            WHERE id GLOB 'E[0-9]*'
              AND SUBSTR(id, 2) NOT GLOB '*[^0-9]*'
              AND CAST(SUBSTR(id, 2) AS INTEGER) < 9223372036854775807
        )) WHERE prefix = 'E'
    """)

    conn.execute("UPDATE approvals SET owner = 'ceo' WHERE owner IS NULL OR TRIM(owner) = ''")
    for row in conn.execute(
        "SELECT id, owner FROM approvals WHERE owner IS NOT NULL"
    ).fetchall():
        if _normalize_approval_owner(row["owner"]) is None:
            conn.execute("UPDATE approvals SET owner = 'ceo' WHERE id = ?", (row["id"],))

    # Transfer oversight only. A historical owner is neither a promotion
    # nor a deployment decision, even on a genuinely live strategy.
    conn.execute(
        "UPDATE strategies SET owner = CASE "
        "WHEN LOWER(TRIM(stage)) IN ('quick_screen','gauntlet') THEN 'simulation-agent' "
        "WHEN LOWER(TRIM(stage)) IN ('paper','live','live_graduated') THEN 'risk-manager' "
        "ELSE owner END WHERE LOWER(TRIM(COALESCE(owner, ''))) = 'ceo'"
    )
    conn.execute(
        "UPDATE trades SET strategy_id = COALESCE(strategy_id, strategy) "
        "WHERE (strategy_id IS NULL OR strategy_id = '') AND strategy IS NOT NULL AND strategy <> ''"
    )
    conn.execute(
        "UPDATE trades SET display_id = COALESCE(NULLIF(TRIM(display_id), ''), id) "
        "WHERE display_id IS NULL OR TRIM(display_id) = ''"
    )
    conn.execute(
        "UPDATE trades SET strategy_name = COALESCE(NULLIF(TRIM(strategy_name), ''), strategy) "
        "WHERE strategy_name IS NULL OR TRIM(strategy_name) = ''"
    )
    conn.execute(
        "UPDATE trades SET symbol = COALESCE(NULLIF(TRIM(symbol), ''), NULLIF(TRIM(asset), '')) "
        "WHERE symbol IS NULL OR TRIM(symbol) = ''"
    )
    conn.execute(
        "UPDATE trades SET symbol = ("
        "    SELECT NULLIF(TRIM(s.symbol), '') "
        "    FROM strategies s "
        "    WHERE s.id = trades.strategy_id "
        "    LIMIT 1"
        ") "
        "WHERE (symbol IS NULL OR TRIM(symbol) = '') AND strategy_id IS NOT NULL AND TRIM(strategy_id) <> ''"
    )
    conn.execute(
        "UPDATE trades SET timeframe = ("
        "    SELECT NULLIF(TRIM(s.timeframe), '') "
        "    FROM strategies s "
        "    WHERE s.id = trades.strategy_id "
        "    LIMIT 1"
        ") "
        "WHERE (timeframe IS NULL OR TRIM(timeframe) = '') AND strategy_id IS NOT NULL AND TRIM(strategy_id) <> ''"
    )
    conn.execute(
        "UPDATE trades SET pnl = COALESCE(pnl, pnl_usd, 0) "
        "WHERE pnl IS NULL"
    )
    conn.execute(
        "UPDATE trades SET source = COALESCE(NULLIF(TRIM(source), ''), NULLIF(TRIM(execution_type), ''), 'live') "
        "WHERE source IS NULL OR TRIM(source) = ''"
    )
    conn.execute(
        "UPDATE trades SET created_at = COALESCE(NULLIF(TRIM(created_at), ''), NULLIF(TRIM(opened_at), ''), ?) "
        "WHERE created_at IS NULL OR TRIM(created_at) = ''",
        (now_iso,),
    )
    conn.execute(
        "UPDATE portfolio_positions SET strategy_id = COALESCE(strategy_id, strategy) "
        "WHERE (strategy_id IS NULL OR strategy_id = '') AND strategy IS NOT NULL AND strategy <> ''"
    )
    conn.execute(
        "UPDATE trade_slippage_audit SET strategy_id = COALESCE(strategy_id, strategy) "
        "WHERE (strategy_id IS NULL OR strategy_id = '') AND strategy IS NOT NULL AND strategy <> ''"
    )

    conn.execute("""
    CREATE TABLE IF NOT EXISTS market_data_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        asset TEXT NOT NULL,
        metric_type TEXT NOT NULL,
        value REAL NOT NULL,
        timestamp TEXT NOT NULL,
        timestamp_ms INTEGER NOT NULL,
        source TEXT DEFAULT 'hyperliquid',
        extra JSON,
        UNIQUE(asset, metric_type, timestamp_ms)
    )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_market_data_lookup "
        "ON market_data_history (asset, metric_type, timestamp_ms)"
    )
    conn.execute("""
    CREATE TABLE IF NOT EXISTS gate_rejections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id TEXT NOT NULL,
        gate TEXT NOT NULL,
        reason_code TEXT NOT NULL,
        reason_text TEXT,
        metrics_snapshot JSON,
        resolved_thresholds JSON,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
    )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_gate_rejections_strategy ON gate_rejections(strategy_id)")
    conn.execute("""
    CREATE TABLE IF NOT EXISTS scanner_signal_results (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
        strategy_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        signal_type TEXT NOT NULL,
        matched INTEGER NOT NULL DEFAULT 0,
        executed INTEGER NOT NULL DEFAULT 0,
        price REAL,
        adx REAL,
        match_reason TEXT,
        block_reason TEXT,
        metrics_json JSON
    )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_results_strategy_ts ON scanner_signal_results(strategy_id, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_results_symbol_ts ON scanner_signal_results(symbol, ts)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_signal_results_refused "
        "ON scanner_signal_results(strategy_id, ts, signal_type, block_reason) "
        "WHERE matched = 1 AND executed = 0"
    )
    conn.execute("""
    CREATE TABLE IF NOT EXISTS webhook_deliveries (
        delivery_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        received_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
        expires_at TEXT NOT NULL
    )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_expires ON webhook_deliveries(expires_at)")
    conn.execute("""
    CREATE TABLE IF NOT EXISTS strategy_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id TEXT NOT NULL REFERENCES strategies(id) ON DELETE CASCADE,
        from_state TEXT,
        to_state TEXT NOT NULL,
        actor TEXT,
        reason TEXT,
        owner_from TEXT,
        owner_to TEXT,
        idempotency_key TEXT,
        details_json JSON,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
    )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_strategy_events_strategy_id ON strategy_events (strategy_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_strategy_events_created_at ON strategy_events (created_at)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_strategy_events_idempotency_key \n"
        "ON strategy_events (idempotency_key)\n"
        "WHERE idempotency_key IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trades_strategy_id ON trades (strategy_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades (strategy)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trades_status ON trades (status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks (status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_type_status ON tasks (type, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_portfolio_positions_strategy_id ON portfolio_positions (strategy_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_portfolio_positions_strategy ON portfolio_positions (strategy)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trade_slippage_audit_strategy_id ON trade_slippage_audit (strategy_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trade_slippage_audit_strategy ON trade_slippage_audit (strategy)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_strategy_id ON agent_tasks (strategy_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks (status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_agent_status ON agent_tasks (agent_id, status)"
    )
    # The task-manager/queue list endpoints ORDER BY created_at DESC LIMIT n;
    # without these the query scans every (blob-heavy) row on each page load.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_created_at ON agent_tasks (created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks (created_at DESC)"
    )
    conn.execute("DROP INDEX IF EXISTS idx_agent_tasks_active_dedup")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_tasks_active_dedup "
        "ON agent_tasks (strategy_id, type) "
        "WHERE strategy_id IS NOT NULL "
        "AND TRIM(strategy_id) <> '' "
        "AND status IN ('pending', 'running')"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scheduler_jobs_last_status ON scheduler_jobs (last_status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notifications_created_at ON notifications (created_at)"
    )
    # DB-1: dashboard/analytics/ops read activity_log with ORDER BY created_at
    # DESC LIMIT, and the daily heartbeat prune filters level + created_at. Over a
    # week-long soak this table is one of the largest; without an index those
    # reads degrade to full scans. (level, created_at) serves both access paths.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_activity_log_level_created_at ON activity_log (level, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications (status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notifications_event_type ON notifications (event_type)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notifications_dedupe_key ON notifications (dedupe_key)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notification_deliveries_notification_id ON notification_deliveries (notification_id)"
    )
    # Ensure strategy_candidates table exists for existing databases.
    #
    # ARCH-07 (2026-07-25): the strategy_candidates CRUD block in this module was
    # deleted as verified-dead code — nothing in forven/, tests/, scripts/ or the
    # frontend read or wrote this table, and it holds 0 rows in the live DB. The
    # DDL is DELIBERATELY retained: the backup/restore domain map at the top of
    # this file still lists `strategy_candidates` among the "strategies" domain
    # tables, so dropping it here would make domain backups reference a table that
    # does not exist on fresh databases. Dropping the table is a separate,
    # data-affecting decision — do not fold it into a refactor.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS strategy_candidates (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'user',
            source_ref TEXT,
            definition_json TEXT,
            quick_metrics_json TEXT,
            promoted INTEGER DEFAULT 0,
            promoted_at TEXT,
            archived INTEGER DEFAULT 0,
            tags TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_strategy_candidates_source ON strategy_candidates (source)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_strategy_candidates_promoted ON strategy_candidates (promoted)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_strategy_candidates_archived ON strategy_candidates (archived)")
    
    conn.execute("""
        CREATE TABLE IF NOT EXISTS backtest_runs (
            run_id TEXT PRIMARY KEY,
            strategy_id TEXT NOT NULL,
            is_metrics_json TEXT,
            oos_metrics_json TEXT,
            robustness_score REAL,
            timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
    """)
    
    # Hermes-inspired Phase 0: tool-output truncation ledger.
    # Stores gzip-compressed full output for any tool call that exceeded
    # the 50KB / 2000-line / 2000-chars-per-line caps applied by
    # tool_registry.execute_tool. The truncated text returned to the agent
    # has a footer pointing at this row's id for "expand from DB" UI.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tool_truncations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_display_id TEXT,
            agent_id TEXT,
            tool_name TEXT NOT NULL,
            original_bytes INTEGER NOT NULL,
            truncated_bytes INTEGER NOT NULL,
            original_lines INTEGER NOT NULL,
            truncated_lines INTEGER NOT NULL,
            redaction_count INTEGER NOT NULL DEFAULT 0,
            cap_fired TEXT,
            full_output BLOB,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tool_truncations_task ON tool_truncations (task_display_id)"
    )

    # Hermes-inspired Phase 0: resumable long-running task checkpoints.
    # Long jobs (backtest sweeps, evolution cycles) write progress at
    # natural boundaries so a kill-mid-run can resume from the latest
    # checkpoint on next app launch.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_checkpoints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            checkpoint_key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            UNIQUE (task_id, checkpoint_key)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_checkpoints_task ON task_checkpoints (task_id)"
    )

    # Agent run transcript: one row per conversation turn (assistant text +
    # reasoning, tool calls with args/results) written by the runner AS EACH
    # ROUND COMPLETES, so a crashed/timed-out run still has its partial
    # transcript. This is the ground truth for "what was the agent thinking" —
    # before this table only the initial prompt + final response survived.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_task_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_display_id TEXT NOT NULL,
            agent_id TEXT,
            seq INTEGER NOT NULL,
            tool_round INTEGER,
            role TEXT NOT NULL,
            content TEXT,
            reasoning TEXT,
            tool_name TEXT,
            tool_call_id TEXT,
            tool_args TEXT,
            tool_result TEXT,
            provider TEXT,
            model_id TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_task_messages_task ON agent_task_messages (task_display_id, seq)"
    )

    # Per-agent daily spend rollup. agent_tasks rows are pruned after the
    # retention window; this tiny table is what keeps cost history durable
    # (and powers per-agent spend views) after the runs themselves are gone.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_spend_daily (
            day TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            tasks INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            PRIMARY KEY (day, agent_id)
        )
    """)

    # Hermes-inspired Phase 1: Brain memory + decisions + FTS5 recall.
    # Brain-only: these tables back the Brain agent's persistent operational
    # memory and decision log. Quant agents (task workers) stay stateless.
    # Bot Factory's BotMemory is a separate system and is NOT touched here.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS brain_memory (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            body TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_by TEXT
        )
    """)
    # Seed the single row so callers can always UPDATE without first INSERTing.
    conn.execute(
        "INSERT OR IGNORE INTO brain_memory (id, body, updated_by) VALUES (1, '', 'migration')"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS brain_memory_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mutation_type TEXT NOT NULL,
            before_excerpt TEXT,
            after_excerpt TEXT,
            mutated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            mutated_by TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_brain_memory_history_mutated_at "
        "ON brain_memory_history (mutated_at DESC)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS brain_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_id TEXT,
            situation_summary TEXT,
            decision_json TEXT,
            action_taken TEXT,
            outcome_observed TEXT,
            outcome_at TEXT,
            prompt_hash TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_brain_decisions_cycle "
        "ON brain_decisions (cycle_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_brain_decisions_prompt_hash "
        "ON brain_decisions (prompt_hash)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_brain_decisions_outcome "
        "ON brain_decisions (outcome_observed, created_at)"
    )

    # FTS5 contentless virtual tables for cross-source recall. INSERT/UPDATE/
    # DELETE triggers below keep them in sync with the source tables. Use
    # `INSERT INTO <name>(<name>) VALUES('rebuild')` to repair on drift.
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS brain_decisions_fts USING fts5(
            situation_summary, action_taken, outcome_observed,
            content='brain_decisions', content_rowid='id'
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS brain_decisions_ai AFTER INSERT ON brain_decisions BEGIN
            INSERT INTO brain_decisions_fts(rowid, situation_summary, action_taken, outcome_observed)
            VALUES (new.id, new.situation_summary, new.action_taken, new.outcome_observed);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS brain_decisions_ad AFTER DELETE ON brain_decisions BEGIN
            INSERT INTO brain_decisions_fts(brain_decisions_fts, rowid, situation_summary, action_taken, outcome_observed)
            VALUES ('delete', old.id, old.situation_summary, old.action_taken, old.outcome_observed);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS brain_decisions_au AFTER UPDATE ON brain_decisions BEGIN
            INSERT INTO brain_decisions_fts(brain_decisions_fts, rowid, situation_summary, action_taken, outcome_observed)
            VALUES ('delete', old.id, old.situation_summary, old.action_taken, old.outcome_observed);
            INSERT INTO brain_decisions_fts(rowid, situation_summary, action_taken, outcome_observed)
            VALUES (new.id, new.situation_summary, new.action_taken, new.outcome_observed);
        END
    """)

    # agent_tasks_fts indexes title + description + output_data. The actual
    # column names on agent_tasks are `title` (TEXT), `description` (TEXT),
    # `output_data` (JSON). FTS5 happily tokenizes JSON-as-text — stringy
    # field names inside the JSON become searchable too.
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS agent_tasks_fts USING fts5(
            title, description, output_data,
            content='agent_tasks', content_rowid='id'
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS agent_tasks_ai AFTER INSERT ON agent_tasks BEGIN
            INSERT INTO agent_tasks_fts(rowid, title, description, output_data)
            VALUES (new.id, new.title, new.description, new.output_data);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS agent_tasks_ad AFTER DELETE ON agent_tasks BEGIN
            INSERT INTO agent_tasks_fts(agent_tasks_fts, rowid, title, description, output_data)
            VALUES ('delete', old.id, old.title, old.description, old.output_data);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS agent_tasks_au AFTER UPDATE ON agent_tasks BEGIN
            INSERT INTO agent_tasks_fts(agent_tasks_fts, rowid, title, description, output_data)
            VALUES ('delete', old.id, old.title, old.description, old.output_data);
            INSERT INTO agent_tasks_fts(rowid, title, description, output_data)
            VALUES (new.id, new.title, new.description, new.output_data);
        END
    """)

    # task_audit_log_fts indexes tool_name + input_json + output_summary.
    # The audit row carries the most signal in `output_summary` (model
    # responses, tool error text); `tool_name` makes scope filtering easy.
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS task_audit_log_fts USING fts5(
            tool_name, input_json, output_summary,
            content='task_audit_log', content_rowid='id'
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS task_audit_log_ai AFTER INSERT ON task_audit_log BEGIN
            INSERT INTO task_audit_log_fts(rowid, tool_name, input_json, output_summary)
            VALUES (new.id, new.tool_name, new.input_json, new.output_summary);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS task_audit_log_ad AFTER DELETE ON task_audit_log BEGIN
            INSERT INTO task_audit_log_fts(task_audit_log_fts, rowid, tool_name, input_json, output_summary)
            VALUES ('delete', old.id, old.tool_name, old.input_json, old.output_summary);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS task_audit_log_au AFTER UPDATE ON task_audit_log BEGIN
            INSERT INTO task_audit_log_fts(task_audit_log_fts, rowid, tool_name, input_json, output_summary)
            VALUES ('delete', old.id, old.tool_name, old.input_json, old.output_summary);
            INSERT INTO task_audit_log_fts(rowid, tool_name, input_json, output_summary)
            VALUES (new.id, new.tool_name, new.input_json, new.output_summary);
        END
    """)

    # Hermes-inspired Phase 3 (P3-T01): quant skill versioning + outcome closure.
    #
    # quant_skills_history captures every write to a SKILL.md as a row, so we
    # can answer "what changed in v3?" without re-reading the disk file. Skills
    # live on disk (SKILLS_DIR/<name>/SKILL.md) so skill_name is just text — no
    # FK enforcement.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS quant_skills_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_name TEXT NOT NULL,
            version INTEGER NOT NULL,
            parent_version INTEGER,
            body_diff TEXT NOT NULL,
            change_summary TEXT NOT NULL DEFAULT '',
            evidence_task_id TEXT,
            created_by TEXT NOT NULL DEFAULT 'system',
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            UNIQUE (skill_name, version)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quant_skills_history_skill_version "
        "ON quant_skills_history (skill_name, version DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quant_skills_history_evidence_task "
        "ON quant_skills_history (evidence_task_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quant_skills_history_created_at "
        "ON quant_skills_history (created_at DESC)"
    )

    # skill_outcome_events records the confidence delta applied to a skill when
    # a strategy that cited it transitions to a terminal state. Idempotent on
    # (skill_name, strategy_id, triggered_by).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS skill_outcome_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_name TEXT NOT NULL,
            strategy_id TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('positive','negative','neutral')),
            confidence_delta REAL NOT NULL,
            confidence_before REAL NOT NULL,
            confidence_after REAL NOT NULL,
            evidence_task_id TEXT,
            triggered_by TEXT NOT NULL,
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_skill_outcome_events_skill "
        "ON skill_outcome_events (skill_name, created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_skill_outcome_events_strategy "
        "ON skill_outcome_events (strategy_id, created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_skill_outcome_events_outcome "
        "ON skill_outcome_events (outcome, created_at DESC)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uniq_skill_outcome_events_skill_strategy_trigger "
        "ON skill_outcome_events (skill_name, strategy_id, triggered_by)"
    )

    # The retired memory overlays and lessons are no longer created or
    # queried. Leave operator-authored rows, FTS indexes and triggers in place
    # on existing profiles. They may still be needed for recovery or export.

    # Hermes-inspired Phase 4 (P4-T01): MCP client server registry + per-agent
    # grants. Operational state, separate from brain_* memory tables.
    #
    # mcp_servers — config for each external MCP server Forven can connect to
    # (stdio subprocess or HTTP endpoint). last_status / last_status_at are
    # populated by /api/mcp/servers/{name}/test and the doctor command.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mcp_servers (
            name TEXT PRIMARY KEY,
            transport TEXT NOT NULL CHECK (transport IN ('stdio', 'http')),
            command TEXT,
            args_json TEXT NOT NULL DEFAULT '[]',
            env_json TEXT NOT NULL DEFAULT '{}',
            url TEXT,
            headers_json TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            tools_include_json TEXT,
            tools_exclude_json TEXT NOT NULL DEFAULT '[]',
            last_status TEXT,
            last_status_at TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
    """)

    # agent_mcp_grants — explicit per-agent grants for MCP server tools.
    # Without a row here, an agent does NOT see any tool from that server,
    # even if other tools share the agent's role permissions. Cascade delete
    # so removing an mcp_servers row also clears its grants.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_mcp_grants (
            agent_id TEXT NOT NULL,
            server_name TEXT NOT NULL REFERENCES mcp_servers(name) ON DELETE CASCADE,
            granted_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            granted_by TEXT,
            PRIMARY KEY (agent_id, server_name)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_mcp_grants_server "
        "ON agent_mcp_grants (server_name)"
    )

    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))


# Names of FTS5 virtual tables created above. Listed centrally so the rebuild
# helper and any future maintenance code share one source of truth.
FTS5_TABLES: tuple[str, ...] = (
    "brain_decisions_fts",
    "agent_tasks_fts",
    "task_audit_log_fts",
)


def rebuild_fts5_indices() -> dict[str, int]:
    """Repair the FTS5 contentless indices by replaying every source row.

    SQLite's `INSERT INTO <fts>(<fts>) VALUES('rebuild')` recipe drops the FTS
    contents and reinserts from the linked content table. Useful as a recovery
    knob if triggers are ever bypassed (e.g. bulk imports via `INSERT OR
    REPLACE` paths that skip the trigger). Returns row counts per index after
    the rebuild for caller-side reporting.
    """
    counts: dict[str, int] = {}
    # Keep claim selection and state transition in one writer transaction so
    # fallback/API workers cannot duplicate work under contention.
    with get_db_immediate() as conn:
        for fts in FTS5_TABLES:
            conn.execute(f"INSERT INTO {fts}({fts}) VALUES('rebuild')")
            row = conn.execute(f"SELECT COUNT(*) FROM {fts}").fetchone()
            counts[fts] = int(row[0]) if row else 0
    return counts


def _run_post_index_migrations(conn: sqlite3.Connection):
    """Column migrations for tables created in POST_MIGRATION_INDEXES_SQL.

    Runs after POST_MIGRATION_INDEXES_SQL so the tables exist before we try
    to ALTER them. Fresh DBs are no-ops (columns already present in schema).
    """
    # Bot Factory: SL/TP + cost model fields + equity persistence
    _ensure_column(conn, "bot_configs", "stop_loss_pct", "REAL")
    _ensure_column(conn, "bot_configs", "take_profit_pct", "REAL")
    _ensure_column(conn, "bot_configs", "taker_fee_bps", "REAL DEFAULT 0")
    _ensure_column(conn, "bot_configs", "slippage_bps", "REAL DEFAULT 0")
    _ensure_column(conn, "bot_configs", "funding_rate_bps_per_day", "REAL DEFAULT 0")
    _ensure_column(conn, "bot_status", "realized_pnl", "REAL DEFAULT 0")
    _ensure_column(conn, "bot_status", "funding_accrued", "REAL DEFAULT 0")
    _ensure_column(conn, "bot_status", "peak_equity", "REAL")
    _ensure_column(conn, "bot_status", "equity_state_started_at", "TEXT")
    # Bot Factory Phase 1: run identity, AI spend, decision cadence. Existing
    # bots keep the 'interval' cadence they ran with; new bots are created with
    # 'candle_close' (see create_bot).
    _ensure_column(conn, "bot_status", "run_id", "TEXT")
    _ensure_column(conn, "bot_status", "llm_cost_today", "REAL DEFAULT 0")
    _ensure_column(conn, "bot_configs", "max_llm_cost_per_day", "REAL")
    _ensure_column(conn, "bot_configs", "decision_cadence", "TEXT DEFAULT 'interval'")
    _ensure_column(conn, "bot_configs", "timeframe", "TEXT DEFAULT '1h'")
    # Bot Factory Phase 3: rule bots (grid, dca, signal) decide in code.
    _ensure_column(conn, "bot_configs", "bot_type", "TEXT DEFAULT 'ai'")
    _ensure_column(conn, "bot_configs", "rule_params", "TEXT")
    _ensure_column(conn, "bot_decisions", "run_id", "TEXT")
    _ensure_column(conn, "bot_decisions", "cost_usd", "REAL")
    _ensure_column(conn, "bot_decisions", "tokens_in", "INTEGER")
    _ensure_column(conn, "bot_decisions", "tokens_out", "INTEGER")

    # Bot Factory indexes. idx_trades_source speeds the source='bot:%' reads at
    # bot startup / UI refresh / reconcile. The unique version index is guarded
    # because legacy rows could (in theory) already violate (bot_id, version).
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_source ON trades (source)")
    except Exception:
        pass
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_bot_config_versions_unique "
            "ON bot_config_versions (bot_id, version)"
        )
    except Exception:
        pass


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_type: str):
    """Add a column if it does not already exist. No-op if the table itself
    doesn't exist yet — some tables (bot_configs, bot_status, backtest_runs)
    live in POST_MIGRATION_INDEXES_SQL which runs AFTER _run_migrations. On
    fresh DBs those tables land later with their full modern schema already
    containing the columns these migrations would add, so skipping here is safe.
    """
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if not table_exists:
        return
    existing = {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


# --- Gate rejection logging (P0-2) ---

def log_gate_rejection(
    strategy_id: str,
    gate: str,
    reason_code: str,
    reason_text: str = "",
    metrics_snapshot: dict | None = None,
    resolved_thresholds: dict | None = None,
    strategy_type: str | None = None,
    regime_context: str | None = None,
):
    """Persist structured gate rejection record for funnel diagnosis.

    P3-1: Includes strategy_type and regime_context for failure taxonomy queries.

    Best-effort: callers (e.g. the promotion gate inside transition_stage's open
    write transaction) must never stall on SQLite contention for telemetry. Under
    a held write lock this drops the record rather than blocking on busy_timeout.
    """
    try:
        with get_db_best_effort() as conn:
            conn.execute(
                """INSERT INTO gate_rejections
                   (strategy_id, gate, reason_code, reason_text, strategy_type,
                    regime_context, metrics_snapshot, resolved_thresholds)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(strategy_id),
                    str(gate),
                    str(reason_code),
                    str(reason_text),
                    str(strategy_type) if strategy_type else None,
                    str(regime_context) if regime_context else None,
                    json.dumps(metrics_snapshot, default=str) if metrics_snapshot else None,
                    json.dumps(resolved_thresholds, default=str) if resolved_thresholds else None,
                ),
            )
    except Exception:
        pass  # Non-critical — never block pipeline on telemetry


def log_regime_gate_event(
    strategy_id: str,
    asset: str,
    direction: str,
    regime: str,
    confidence: float | None,
    mode: str,
    decision: str,
    execution_type: str | None = None,
    ref_price: float | None = None,
):
    """Persist one direction×regime gate decision to the gate ledger.

    decision: 'blocked' (enforce veto) or 'would_block' (observe shadow-log).
    Allows are never recorded — the ledger answers "what did the gate stop",
    and the follow-up job later stamps mtm_pct with the return the blocked
    entry would have made. Best-effort: sits on the entry hot path, so under
    SQLite write contention it drops the record rather than stalling an open.
    """
    try:
        with get_db_best_effort() as conn:
            conn.execute(
                """INSERT INTO regime_gate_events
                   (strategy_id, asset, direction, regime, confidence, mode,
                    decision, execution_type, ref_price)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(strategy_id),
                    str(asset),
                    str(direction),
                    str(regime),
                    float(confidence) if confidence is not None else None,
                    str(mode),
                    str(decision),
                    str(execution_type) if execution_type else None,
                    float(ref_price) if ref_price not in (None, "") else None,
                ),
            )
    except Exception:
        pass  # Non-critical — never block an open on gate telemetry


def record_signal_result(
    strategy_id: str,
    symbol: str,
    signal_type: str,
    *,
    matched: bool,
    executed: bool = False,
    price: float | None = None,
    adx: float | None = None,
    match_reason: str | None = None,
    block_reason: str | None = None,
    metrics: dict | None = None,
) -> int | None:
    """C14: Persist every scanner signal evaluation to a queryable table.

    Operators can answer 'why didn't strategy X enter on BTC at 04:00?'
    by querying scanner_signal_results instead of grepping the scanner log.
    Telemetry must NEVER block the scanning pipeline — best-effort write that
    drops the record under SQLite contention rather than stalling on the busy
    timeout, and silently swallows errors after a single warning log.
    """
    return record_signal_results([{
        "strategy_id": strategy_id, "symbol": symbol, "signal_type": signal_type,
        "matched": matched, "executed": executed, "price": price, "adx": adx,
        "match_reason": match_reason, "block_reason": block_reason, "metrics": metrics,
    }], timeout_seconds=0.25)[0]


def record_signal_results(records: list[dict], *, timeout_seconds: float = 0.025) -> list[int | None]:
    """Best-effort scanner telemetry, with one ID per input in the original order.

    Keep transactions short and never hand out an ID before commit. A later
    execution update could otherwise overwrite a different row after rollback.
    """
    ids: list[int | None] = [None] * len(records)
    batch_size = 64
    for start in range(0, len(records), batch_size):
        values = []
        for index, row in enumerate(records[start:start + batch_size], start):
            # Convert metrics outside the writer lock. Malformed telemetry
            # from one strategy must not discard any other strategy's result.
            try:
                values.append((index, (
                    str(row["strategy_id"]), str(row["symbol"]), str(row["signal_type"]),
                    1 if row["matched"] else 0, 1 if row.get("executed") else 0,
                    float(row["price"]) if row.get("price") is not None else None,
                    float(row["adx"]) if row.get("adx") is not None else None,
                    str(row["match_reason"])[:500] if row.get("match_reason") else None,
                    str(row["block_reason"])[:500] if row.get("block_reason") else None,
                    json.dumps(row["metrics"], default=str) if row.get("metrics") else None,
                )))
            except Exception:
                continue
        if not values:
            continue
        committed = {}
        try:
            with get_db_best_effort(timeout_seconds=timeout_seconds) as conn:
                for index, params in values:
                    try:
                        cursor = conn.execute(
                            """INSERT INTO scanner_signal_results
                               (strategy_id, symbol, signal_type, matched, executed,
                                price, adx, match_reason, block_reason, metrics_json)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            params,
                        )
                        if cursor.rowcount == 1:
                            committed[index] = int(cursor.lastrowid)
                    except (sqlite3.IntegrityError, sqlite3.DataError, UnicodeError):
                        if not conn.in_transaction:
                            raise
        except Exception:
            continue  # Busy, unavailable or rolled back. Leave these IDs unset.
        for index, result_id in committed.items():
            ids[index] = result_id
    return ids


def query_failure_taxonomy(
    days: int = 30,
    gate: str | None = None,
    strategy_type: str | None = None,
    *,
    summary_limit: int | None = None,
) -> list[dict]:
    """Aggregate gate checks, or summarize distinct ideas for a bounded discovery prompt."""
    try:
        conditions = ["datetime(g.created_at) BETWEEN datetime('now', ? || ' days') AND datetime('now')"]
        params: list = [str(-abs(days))]
        if gate:
            conditions.append("gate = ?")
            params.append(gate)
        if strategy_type:
            conditions.append("strategy_type = ?")
            params.append(strategy_type)
        measure = "COUNT(*) AS count, GROUP_CONCAT(DISTINCT g.strategy_id) AS strategy_ids"
        join = limit = ""
        if summary_limit is not None:
            # One idea may have many variants, each with many repeated checks.
            # Never surface the result of a sealed draw to the idea generator.
            join = "LEFT JOIN strategies s ON s.id = g.strategy_id"
            measure = "COUNT(DISTINCT COALESCE(NULLIF(s.hypothesis_id, ''), g.strategy_id)) AS count"
            conditions.extend((
                "LOWER(TRIM(g.reason_code)) NOT LIKE 'holdout%'",
                "LOWER(TRIM(g.gate)) NOT LIKE '%holdout%'",
                "LOWER(TRIM(COALESCE(s.status_reason, ''))) NOT LIKE 'untestable:%'",
            ))
            limit = "LIMIT ?"
            params.append(max(1, min(24, int(summary_limit))))
        where = " AND ".join(conditions)

        with get_db() as conn:
            rows = conn.execute(
                f"""SELECT gate, reason_code, strategy_type, regime_context, {measure}
                    FROM gate_rejections g {join}
                    WHERE {where}
                    GROUP BY gate, reason_code, strategy_type, regime_context
                    ORDER BY count DESC, gate, reason_code, strategy_type, regime_context {limit}""",
                params,
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


# --- CRUD helpers ---

def kv_get(key: str, default=None):
    """Get a value from the key-value store."""
    try:
        _assert_db_access_allowed()
        scoped_conn = getattr(_KV_READ_LOCAL, "connection", None)
        if scoped_conn is not None:
            row = scoped_conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        else:
            with get_db() as conn:
                row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: kv" in str(exc).lower():
            return default
        raise
    if row:
        raw_value = row["value"]
        if isinstance(raw_value, (str, bytes, bytearray)):
            payload = json.loads(raw_value)
        else:
            payload = raw_value
        if key == "forven:settings:secrets" and isinstance(payload, dict):
            try:
                from forven.secret_storage import decrypt_secret
            except Exception:
                return payload
            return {
                secret_key: decrypt_secret(secret_value) if isinstance(secret_value, str) else secret_value
                for secret_key, secret_value in payload.items()
            }
        return payload
    return default


# Bumped on every KV write from this process, so a reader's short-lived memo
# (the scanner's settings read) notices its own process's changes at once.
_KV_WRITE_GENERATION = 0


def kv_write_generation() -> int:
    return _KV_WRITE_GENERATION


def _bump_kv_write_generation() -> None:
    global _KV_WRITE_GENERATION
    _KV_WRITE_GENERATION += 1


@contextmanager
def kv_write_scope(*, timeout_seconds: float | None = None) -> Iterator[sqlite3.Connection]:
    """Serialize a short synchronous KV decision from its first read to commit.

    Normal kv_get/set/set_many/delete calls join this writer on the same thread.
    A read scope alone never enlists writes. Keep external I/O and post-commit
    hooks outside the scope, and let failures propagate to roll back the group.
    """
    if getattr(_KV_WRITE_LOCAL, "connection", None) is not None:
        raise RuntimeError("A nested KV transaction cannot acquire a second SQLite writer")
    writer = get_db_immediate() if timeout_seconds is None else get_db_immediate(timeout_seconds=timeout_seconds)
    with writer as conn, kv_read_scope(connection=conn):
        _KV_WRITE_LOCAL.connection = conn
        try:
            yield conn
            changed = conn.total_changes > 0
        finally:
            _KV_WRITE_LOCAL.connection = None
    if changed:
        _bump_kv_write_generation()


@contextmanager
def _kv_writer(*, timeout_seconds: float | None = None) -> Iterator[sqlite3.Connection]:
    writer = getattr(_KV_WRITE_LOCAL, "connection", None)
    if writer is not None and timeout_seconds is None:
        yield writer
        return
    context = get_db() if timeout_seconds is None else get_db_best_effort(timeout_seconds=timeout_seconds)
    with context as conn:
        yield conn
    _bump_kv_write_generation()


def kv_set(key: str, value: object) -> None:
    """Set a value in the key-value store."""
    with _kv_writer() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
            (key, json.dumps(value), _now()),
        )


def kv_replace_if_unchanged(key: str, expected: object, value: object) -> bool:
    """Repair a JSON setting only if its original value still wins.

    Compare JSON types and content independently of object order or indentation.
    The conditional UPDATE also checks the exact bytes read, so a concurrent
    change between SELECT and UPDATE cannot be lost. Join a caller's KV writer.
    """
    original = json.dumps(expected, sort_keys=True)
    replacement = json.dumps(value)
    with _kv_writer() as conn:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        if not row or json.dumps(json.loads(row["value"]), sort_keys=True) != original:
            return False
        changed = conn.execute(
            "UPDATE kv SET value = ?, updated_at = ? WHERE key = ? AND value = ?",
            (replacement, _now(), key, row["value"]),
        )
        return changed.rowcount == 1


def kv_delete(key: str) -> None:
    """Remove a key from the key-value store (a later kv_get returns its default)."""
    with _kv_writer() as conn:
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))


def kv_set_many(items: dict) -> None:
    """Write several KV keys inside ONE transaction (all-or-nothing).

    A settings mutation touches multiple KV keys (the main settings blob plus
    the encrypted-secrets blob, or the pipeline payload plus its WIP-cap
    mirrors). Persisting them via separate ``kv_set`` calls leaves a window
    where a crash or lock failure between writes diverges enforcement from
    display. Committing every touched key on a single connection closes that
    window: either the whole logical mutation lands or none of it does.

    Values are already-final Python objects (JSON-serializable). Callers that
    encrypt secrets must pass the ENCRYPTED value here — this helper does not
    transform values, it only serializes and writes them atomically.
    """
    _write_kv_items(items, timeout_seconds=None)


def _write_kv_items(items: dict, *, timeout_seconds: float | None) -> None:
    if not items:
        return
    # Serialize before acquiring SQLite's only writer, even for large settings.
    now = _now()
    rows = [(str(key), json.dumps(value), now) for key, value in items.items()]
    with _kv_writer(timeout_seconds=timeout_seconds) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
            rows,
        )


def kv_set_many_best_effort(items: dict, *, timeout_seconds: float = 0.25) -> bool:
    """Give a complete telemetry sample one lock wait and one commit."""
    try:
        _write_kv_items(items, timeout_seconds=timeout_seconds)
        return True
    except sqlite3.OperationalError as exc:
        if not _is_sqlite_lock_error(exc):
            raise
        # Multiple unrelated writers persist two-key samples. Identify the
        # affected loop without exposing arbitrary keys or replaying stale data.
        source = "other"
        if "api:task_worker:last_seen" in items:
            source = "task-worker heartbeat"
        elif "scheduler:last_progress_at" in items:
            source = "scheduler heartbeat"
        elif "risk_state" in items and "daily_risk" in items:
            source = "equity and daily risk"
        log.warning(
            "Skipping %d KV updates due to SQLite lock contention (sample=%s, wait=%.3fs)",
            len(items), source, timeout_seconds,
        )
        return False


def live_equity_baseline_kv_key(strategy_id: str) -> str:
    """KV key holding a live strategy's go-live account equity baseline.

    Stamped (by brain.transition_stage) with the REAL Hyperliquid account equity
    at the moment a strategy graduates to live_graduated, so the live "Capital"
    card can report a true return % against the equity it deployed against instead
    of a fabricated $10k sandbox base. Read by api_domains.paper when building the
    live session view.
    """
    return f"live_baseline:{str(strategy_id or '').strip()}"


def kv_set_best_effort(key: str, value, *, timeout_seconds: float = 0.25) -> bool:
    """Set a KV value without blocking critical loops on SQLite contention."""
    try:
        with get_db_best_effort(timeout_seconds=timeout_seconds) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
                (key, json.dumps(value), _now()),
            )
        _bump_kv_write_generation()
        return True
    except Exception as exc:
        if _is_sqlite_lock_error(exc):
            log.warning("Skipping KV write for %s due to SQLite lock contention", key)
            return False
        raise


_USER_ACTIVE_KEY = "forven:user_active"
_USER_ACTIVE_WINDOW_SECONDS = 300  # 5 minutes


def set_user_active():
    """Signal that a user-initiated action is happening now."""
    kv_set(_USER_ACTIVE_KEY, _now())


def is_user_active(window_seconds: int | None = None) -> bool:
    """Return True if a user action occurred within the recent window."""
    window = window_seconds or _USER_ACTIVE_WINDOW_SECONDS
    ts = kv_get(_USER_ACTIVE_KEY)
    if not ts or not isinstance(ts, str):
        return False
    try:
        last = datetime.fromisoformat(ts)
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - last).total_seconds() < window
    except (ValueError, TypeError):
        return False


def _parse_json_value(value):
    """Normalize JSON string values from sqlite rows."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def _is_likely_rate_limit_error(value: str | None) -> bool:
    """Best-effort check for rate-limit errors persisted in task rows."""
    if not value:
        return False
    normalized = str(value).lower()
    if "429" in normalized:
        return True
    if "too many requests" in normalized:
        return True
    if "rate limit" in normalized:
        return True
    if "rate-limit" in normalized:
        return True
    if "ratelimit" in normalized:
        return True
    if "quota" in normalized:
        return True
    return False


def _is_likely_transient_provider_error(value: str | None) -> bool:
    """Best-effort check for persisted upstream/network failures worth retrying."""
    if not value:
        return False
    normalized = str(value).lower()
    transient_hints = (
        "connecttimeout",
        "readtimeout",
        "timeouterror",
        "transporterror",
        "provider unavailable",
        "deadline exceeded",
        "server error",
        "500 internal server error",
        "502",
        "503",
        "504",
        "connection reset",
        # Transient SQLite contention: a lock-wait that exceeded busy_timeout is
        # not evidence of a bad task. Let the self-heal sweep requeue it instead
        # of leaving it permanently failed (and the strategy metric-less).
        "database is locked",
        "database is busy",
    )
    return any(hint in normalized for hint in transient_hints)


def _estimate_rate_limit_retry_seconds(error: str | None, default_seconds: int = 60) -> int:
    """Best-effort retry window (seconds) for a rate-limit failure."""
    if not error:
        return default_seconds
    normalized = str(error).lower()
    try:
        tokens = [tok for tok in normalized.replace(",", " ").split() if tok.isdigit()]
        for token in tokens:
            value = int(token)
            if 1 <= value <= 3600:
                return min(300, value)
    except Exception:
        pass
    return default_seconds


def _next_retry_at(now: datetime, error: str | None, default_seconds: int = 60) -> str:
    delay = _estimate_rate_limit_retry_seconds(error, default_seconds)
    return (now + timedelta(seconds=delay)).isoformat()


def task_retry_count(value: object, limit: int) -> int:
    """Treat an unreadable retry history as spent without stopping the queue."""
    if value is None:
        return 0
    try:
        count = int(str(value))
    except ValueError:
        return limit
    return count if count >= 0 else limit


def requeue_brain_task(
    task_id: int,
    detail: str,
    *,
    claimed_at: str | None,
    backoff_seconds: tuple[int, ...],
    max_retries: int,
    exhausted_label: str,
) -> bool:
    """Requeue a brain task with bounded retries. Returns False when exhausted."""
    with get_db_immediate() as conn:
        row = conn.execute(
            "SELECT retry_count FROM tasks WHERE id=? AND type='brain_invoke' "
            "AND status='running' AND claimed_at IS ? AND dismissed_at IS NULL",
            (task_id, claimed_at),
        ).fetchone()
        if row is None:
            # No failure outcome should be written against the new owner's cycle.
            return True
        if _hold_brain_call(conn, task_id):
            return False
        retry_count = task_retry_count(row["retry_count"], max_retries)
        if retry_count >= max_retries:
            conn.execute(
                "UPDATE tasks SET status='failed', error=?, completed_at=?, retry_at=NULL WHERE id=?",
                (
                    f"{exhausted_label} ({retry_count}/{max_retries}): {detail[:400]}",
                    datetime.now(timezone.utc).isoformat(),
                    task_id,
                ),
            )
            return False

        idx = min(retry_count, len(backoff_seconds) - 1)
        retry_after = datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds[idx])
        conn.execute(
            "UPDATE tasks SET status='pending', claimed_at=NULL, completed_at=NULL, retry_at=?, retry_count=?, error=? WHERE id=?",
            (
                retry_after.isoformat(),
                retry_count + 1,
                f"{detail}; retry {retry_count + 1}/{max_retries} at {retry_after.isoformat()}",
                task_id,
            ),
        )
    return True


STALE_RECOVERY_FAIL_AGENTS: tuple[str, ...] = ("execution-trader",)


def _serialize_json_value(value) -> str | None:
    """Serialize values to JSON for sqlite text columns."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value)
    except Exception:
        return None


def log_activity(
    level: str,
    source: str,
    message: str,
    data: dict | None = None,
    conn: sqlite3.Connection | None = None,
):
    """Write to the activity log.

    Reuse an existing sqlite connection when the caller already holds an open
    write transaction. Opening a second writer connection from the same code
    path can block on SQLite's database lock and stall the scheduler thread.
    """

    # C13: thread the active request_id into every activity row so a single
    # operator action can be reconstructed across log streams.
    enriched = dict(data) if isinstance(data, dict) else ({} if data is None else {"data": data})
    try:
        from forven.correlation import get_request_id
        rid = get_request_id()
        if rid and "request_id" not in enriched:
            enriched["request_id"] = rid
    except Exception:
        pass

    serialized = json.dumps(enriched) if enriched else None
    if conn is not None:
        conn.execute(
            "INSERT INTO activity_log (level, source, message, data) VALUES (?, ?, ?, ?)",
            (level, source, message, serialized),
        )
        return True

    try:
        with get_db_best_effort() as conn:
            conn.execute(
                "INSERT INTO activity_log (level, source, message, data) VALUES (?, ?, ?, ?)",
                (level, source, message, serialized),
            )
        return True
    except Exception as exc:
        if _is_sqlite_lock_error(exc):
            logger = logging.getLogger("forven.db")
            logger.warning(
                "Skipping activity log write for %s due to SQLite lock contention",
                source,
            )
            return False
        raise


def log_mutation_audit(conn: sqlite3.Connection, strategy_id: str, actor: str, field_name: str, old_value, new_value):
    """Record a param mutation in the audit log."""
    conn.execute(
        "INSERT INTO mutation_audit_log (strategy_id, actor, field_name, old_value, new_value, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (strategy_id, actor, field_name, str(old_value), str(new_value), _now()),
    )


def save_migration_snapshot(conn: sqlite3.Connection, strategy_id: str, reason: str) -> str:
    """Serialize the full strategy row into migration_snapshots for rollback safety."""
    row = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
    if not row:
        raise ValueError(f"Strategy not found: {strategy_id}")
    snapshot_id = f"snap-{strategy_id}-{uuid4().hex[:8]}"
    snapshot_json = json.dumps(dict(row))
    conn.execute(
        "INSERT INTO migration_snapshots (snapshot_id, strategy_id, snapshot_json, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (snapshot_id, strategy_id, snapshot_json, reason, _now()),
    )
    return snapshot_id


def _snapshot_research_stage(strategy: dict) -> str:
    """A single-row migration snapshot contains no admission or position state."""
    stage = str(strategy.get("stage") or "").strip().lower()
    status = str(strategy.get("status") or stage).strip().lower()
    if (stage in LEGACY_REVIEW_STAGES or status in LEGACY_REVIEW_STAGES
            or _normalize_stage_for_lock(stage) not in {"quick_screen", "gauntlet"}
            or _normalize_stage_for_lock(status) != _normalize_stage_for_lock(stage)):
        raise ValueError(
            "A strategy snapshot can only restore matching research stages. "
            "Use the pipeline for admission and the live desk to reconcile positions."
        )
    return _normalize_stage_for_lock(stage)


def _snapshot_matches_strategy(snapshot: dict, current: dict) -> bool:
    """Compare the saved identity, accepting only the matching startup repairs."""
    identity = ("created_at", "type", "timeframe", "params", "source_ref")
    if not str(snapshot.get("created_at") or "").strip() or any(
        snapshot.get(key) != current[key] for key in identity
    ):
        return False
    saved_type = snapshot.get("runtime_type")
    if saved_type != current["runtime_type"]:
        if str(saved_type or "").strip() or current["runtime_type"] != str(snapshot.get("type") or "").strip():
            return False
    if snapshot.get("symbol") == current["symbol"]:
        return True
    # Only the generic-placeholder migration can repair this field. Never
    # accept its last-resort default as evidence for the original market.
    market = str(snapshot.get("symbol") or "").strip().upper()
    if market not in {"", "GENERIC"} and not str(snapshot.get("name") or "").strip().upper().startswith("GENERIC-"):
        return False
    params = _parse_json_value(snapshot.get("params"))
    repaired = normalize_strategy_symbol_strict(market, params if isinstance(params, dict) else None)
    return repaired is not None and repaired == current["symbol"]


def restore_migration_snapshot(snapshot_id: str) -> dict:
    """Restore one research-stage migration, capturing an undo point in the same transaction."""
    with get_db_immediate() as conn:
        row = conn.execute(
            "SELECT strategy_id, snapshot_json FROM migration_snapshots WHERE snapshot_id = ?", (snapshot_id,)
        ).fetchone()
        if not row:
            raise ValueError("Snapshot not found. Check the ID in the active profile.")
        try:
            snap = json.loads(row["snapshot_json"])
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid strategy snapshot. Check the original profile backup.") from exc
        strategy_id = row["strategy_id"]
        if not isinstance(snap, dict) or not strategy_id or snap.get("id") != strategy_id:
            raise ValueError("Snapshot identity mismatch. Check the original strategy and profile.")
        stored = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if not stored:
            raise ValueError("Strategy no longer exists. Check the original profile backup.")
        current = dict(stored)
        # Local IDs can repeat after a reset or across profiles. A snapshot is
        # not evidence for a replacement strategy or an edited configuration.
        if not _snapshot_matches_strategy(snap, current):
            raise ValueError(
                "Snapshot no longer matches the strategy. Check the original profile or rerun Quick Screen."
            )
        target = _snapshot_research_stage(snap)
        original = _snapshot_research_stage(current)
        active = conn.execute(
            """SELECT 1 FROM trades WHERE status = 'OPEN' AND COALESCE(NULLIF(strategy_id,''),strategy) = ?
               UNION ALL SELECT 1 FROM portfolio_positions WHERE COALESCE(NULLIF(strategy_id,''),strategy) = ?
               UNION ALL SELECT 1 FROM strategy_probation WHERE strategy_id = ? AND state != 'demoted'
               LIMIT 1""",
            (strategy_id, strategy_id, strategy_id),
        ).fetchone()
        if active:
            raise ValueError("Strategy has an open position or live allocation. Reconcile it before restoring.")
        recovery = save_migration_snapshot(conn, strategy_id, f"Before restoring {snapshot_id}")
        now = _now()
        conn.execute(
            "UPDATE strategies SET stage = ?, status = ?, stage_changed_at = ?, updated_at = ? WHERE id = ?",
            (target, target, now, now, strategy_id),
        )
        conn.execute(
            "INSERT INTO strategy_events "
            "(strategy_id, from_state, to_state, actor, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (strategy_id, original, target, "operator", f"Restored {snapshot_id}. Undo with {recovery}", now),
        )
    return {"ok": True, "strategy_id": strategy_id, "restored_stage": target, "recovery_snapshot_id": recovery}


def get_session_trades(limit: int = 5000) -> list[dict]:
    """Read bounded history and every open leg in the same SQLite snapshot."""
    source = f"""
        WITH recent AS (
            SELECT rowid FROM trades ORDER BY opened_at DESC, rowid DESC LIMIT ?
        )
        SELECT {_ALL_TRADE_COLUMNS} FROM trades
        WHERE rowid IN (SELECT rowid FROM recent UNION SELECT rowid FROM trades WHERE status = 'OPEN')
        ORDER BY opened_at DESC, rowid DESC
    """
    reports = _trade_accounting().reported_trades_sql("*", "", source=f"({source})", preserve_tests=True)
    with get_db() as conn:
        _trade_accounting().install_report_clock(conn)
        rows = conn.execute(
            f"SELECT {_ALL_TRADE_COLUMNS}, net AS net_pnl_usd, measurement_status, "
            "fraction AS measured_return, gross AS gross_pnl_usd, "
            "CASE WHEN net IS NOT NULL THEN fee_dollars END AS measured_fees_usd, "
            "CASE WHEN net IS NOT NULL THEN funding END AS measured_funding_usd, "
            "CASE WHEN net IS NOT NULL THEN slippage END AS measured_slippage_usd, "
            "CASE WHEN fraction IS NULL THEN NULL WHEN equity THEN 'equity' ELSE 'margin' END AS return_basis "
            f"FROM ({reports})",
            (limit,),
        )
        return [dict(row) for row in rows]


def _trade_accounting() -> ModuleType:
    return importlib.import_module("forven.trade_accounting")


def get_recent_trades(limit: int = 20) -> list[dict]:
    """Get recent trades with separate raw and measured net dollars."""
    source = f"SELECT {_ALL_TRADE_COLUMNS} FROM trades ORDER BY opened_at DESC, rowid ASC LIMIT ?"
    sql = _trade_accounting().ledger_page_sql(source, _ALL_TRADE_COLUMNS)
    with get_db() as conn:
        _trade_accounting().install_report_clock(conn)
        return [dict(r) for r in conn.execute(sql, (limit,))]


_ALL_TRADE_COLUMNS = (
    "id, display_id, strategy, strategy_id, strategy_name, asset, symbol, direction, "
    "size, risk_pct, leverage, entry_price, signal_entry_price, fill_entry_price, "
    "exit_price, signal_exit_price, fill_exit_price, entry_slippage_bps, exit_slippage_bps, "
    "status, execution_type, pnl, pnl_pct, pnl_usd, net_pnl_pct, fees_pct, book, "
    "regime, signal_data, opened_at, closed_at, timeframe, source, created_at"
)

# Whitelisted ledger sort columns (request key -> SQL expression). A request sort
# that is not on this list falls back to opened_at, so a crafted ``?sort=`` can
# never inject SQL — only these expressions ever reach ORDER BY.
_TRADE_SORT_COLUMNS = {
    "opened_at": "COALESCE(opened_at, created_at)",
    "closed_at": "closed_at",
    "pnl_usd": "COALESCE(pnl_usd, pnl)",
    "pnl_pct": "COALESCE(net_pnl_pct, pnl_pct)",
    "asset": "UPPER(COALESCE(asset, symbol, ''))",
    "strategy": "UPPER(COALESCE(strategy_id, strategy, ''))",
    "status": "UPPER(COALESCE(status, ''))",
    "size": "size",
    "leverage": "leverage",
    "duration": "(julianday(COALESCE(closed_at, created_at)) - julianday(COALESCE(opened_at, created_at)))",
}


def _build_trade_filters(
    *,
    status: str | None = None,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
    opened_from: str | None = None,
    opened_to: str | None = None,
    search: str | None = None,
) -> tuple[str, list]:
    """Build a parameterized WHERE clause shared by the ledger list, count, and
    stats so all three apply IDENTICAL filtering. Every value is bound, never
    interpolated."""
    clauses: list[str] = []
    params: list = []

    norm_status = str(status or "").strip().upper()
    if norm_status:
        clauses.append("UPPER(COALESCE(status, '')) = ?")
        params.append(norm_status)

    norm_asset = str(asset or "").strip().upper()
    if norm_asset:
        clauses.append("UPPER(COALESCE(asset, symbol, '')) = ?")
        params.append(norm_asset)

    norm_dir = str(direction or "").strip().lower()
    if norm_dir in ("long", "short"):
        clauses.append("LOWER(COALESCE(direction, '')) = ?")
        params.append(norm_dir)

    norm_exec = str(execution_type or "").strip().lower()
    if norm_exec:
        # `paper` and `paper_challenger` are one simulated stage on two execution
        # engines (kernel vs legacy per-bar); the blotter shows both as "Paper", so
        # filtering "Paper" must match either — otherwise the label and the filter
        # disagree and challenger rows silently vanish from the Paper view.
        if norm_exec == "paper":
            clauses.append("LOWER(COALESCE(execution_type, '')) IN ('paper', 'paper_challenger')")
        else:
            clauses.append("LOWER(COALESCE(execution_type, '')) = ?")
            params.append(norm_exec)

    strat = str(strategy or "").strip()
    if strat:
        like = f"%{strat}%"
        clauses.append(
            "(strategy_id = ? OR strategy = ? OR display_id = ? "
            "OR strategy_name LIKE ? OR strategy_id LIKE ? OR strategy LIKE ?)"
        )
        params.extend([strat, strat, strat, like, like, like])

    dfrom = str(opened_from or "").strip()
    if dfrom:
        clauses.append("report_utc(COALESCE(opened_at, created_at)) >= report_utc(?)")
        params.append(dfrom)
    dto = str(opened_to or "").strip()
    if dto:
        clauses.append("report_utc(COALESCE(opened_at, created_at)) <= report_utc(?)")
        params.append(dto + "T23:59:59.999999Z" if len(dto) == 10 else dto)

    q = str(search or "").strip()
    if q:
        like = f"%{q}%"
        clauses.append(
            "(id LIKE ? OR display_id LIKE ? OR asset LIKE ? OR symbol LIKE ? "
            "OR strategy LIKE ? OR strategy_id LIKE ? OR strategy_name LIKE ?)"
        )
        params.extend([like] * 7)

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def get_all_trades(
    status: str | None = None,
    limit: int = 200,
    offset: int = 0,
    *,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
    opened_from: str | None = None,
    opened_to: str | None = None,
    search: str | None = None,
    sort: str | None = None,
    sort_dir: str | None = None,
) -> list[dict]:
    """List trades across ALL statuses with ledger filtering + whitelisted sort.

    Powers the operator trade-ledger blotter. ``get_open_trades`` only returns OPEN
    and ``get_recent_trades`` has no filter/sort/pagination — this is the full ledger.
    """
    filters = dict(
        status=status, asset=asset, strategy=strategy, direction=direction,
        execution_type=execution_type, opened_from=opened_from, opened_to=opened_to, search=search,
    )
    return get_trade_ledger_page(
        filters, limit=limit, offset=offset, sort=sort, sort_dir=sort_dir, include_total=False,
    )[0]


def get_trade_ledger_page(
    filters: dict[str, str | None], *, limit: int, offset: int, sort: str | None,
    sort_dir: str | None, include_total: bool = True,
) -> tuple[list[dict], int | None]:
    """Read the page and its optional filtered count from the same snapshot."""
    safe_limit = max(1, min(int(limit or 200), 1000))
    safe_offset = max(0, int(offset or 0))
    where, params = _build_trade_filters(**filters)
    sort_expr = _TRADE_SORT_COLUMNS.get(
        str(sort or "").strip().lower(), _TRADE_SORT_COLUMNS["opened_at"]
    )
    sort_sql = "ASC" if str(sort_dir or "").strip().lower() == "asc" else "DESC"
    accounting = _trade_accounting()
    query_params = list(params) + [safe_limit, safe_offset]
    if str(sort or "").strip().lower() == "net_pnl_usd":
        # Net order needs the measured amounts for every match. Sort compact
        # keys and fetch the full raw row only for the requested page.
        matches = accounting.reported_trades_sql("id", where, preserve_tests=True)
        sql = f"""
            WITH priced AS (
                SELECT id, net, measurement_status FROM ({matches}) LIMIT -1 OFFSET 0
            ), selected AS (
                SELECT * FROM priced ORDER BY net IS NULL, net {sort_sql}, id DESC LIMIT ? OFFSET ?
            )
            SELECT totals.n, {','.join('t.' + k.strip() for k in _ALL_TRADE_COLUMNS.split(','))},
                   selected.net AS net_pnl_usd, selected.measurement_status
            FROM (SELECT COUNT(*) AS n FROM priced) totals
            LEFT JOIN selected ON 1 LEFT JOIN trades t ON t.id = selected.id
            ORDER BY selected.net IS NULL, selected.net {sort_sql}, selected.id DESC
        """
        with get_db() as conn:
            accounting.install_report_clock(conn)
            rows = conn.execute(sql, query_params).fetchall()
        return [
            {k: row[k] for k in row.keys() if k != "n"} for row in rows if row["id"] is not None
        ], int(rows[0]["n"]) if include_total else None
    order = f"{sort_expr} {sort_sql}, id DESC"
    if include_total and (filters.get("search") or filters.get("strategy")):
        # Substring matches require a scan. Reuse just the matching keys for
        # both count and pagination, reading signal payloads only on this page.
        # The outer join retains the total even for an out-of-range offset.
        sql = f"""
            WITH matched AS (
                SELECT rowid AS rid, {sort_expr} AS sort_key, id AS trade_id FROM trades {where}
                LIMIT -1 OFFSET 0
            )
            SELECT totals.n, selected.rid, {_ALL_TRADE_COLUMNS}
            FROM (SELECT COUNT(*) AS n FROM matched) totals
            LEFT JOIN (
                SELECT rid FROM matched ORDER BY sort_key {sort_sql}, trade_id DESC LIMIT ? OFFSET ?
            ) selected ON 1
            LEFT JOIN trades ON trades.rowid = selected.rid
            ORDER BY {order}
        """
        sql = accounting.ledger_page_sql(sql, "n,rid," + _ALL_TRADE_COLUMNS)
        with get_db() as conn:
            accounting.install_report_clock(conn)
            rows = conn.execute(sql, query_params).fetchall()
        trades = []
        for row in rows:
            if row["rid"] is not None:
                data = dict(row)
                del data["n"], data["rid"]
                trades.append(data)
        return trades, int(rows[0]["n"])
    page = f"FROM trades {where} ORDER BY {order} LIMIT ? OFFSET ?"
    if sort_expr == _TRADE_SORT_COLUMNS["opened_at"] and sort_sql == "DESC":
        # The time index supplies the complete order, even for a deep offset.
        sql = f"SELECT {_ALL_TRADE_COLUMNS} {page}"
    else:
        # Sort compact integer keys, never the entire history of signal JSON.
        # IN does not preserve order, so repeat it on the bounded final page.
        sql = (f"SELECT {_ALL_TRADE_COLUMNS} FROM trades "
               f"WHERE rowid IN (SELECT rowid {page}) ORDER BY {order}")
    sql = accounting.ledger_page_sql(sql, _ALL_TRADE_COLUMNS)
    with get_db() as conn:
        accounting.install_report_clock(conn)
        if include_total:
            conn.execute("BEGIN")
        trades = [dict(row) for row in conn.execute(sql, tuple(query_params))]
        total = None
        if include_total:
            total = int(conn.execute(f"SELECT COUNT(*) FROM trades {where}", params).fetchone()[0])
        return trades, total


def count_trades(
    status: str | None = None,
    *,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
    opened_from: str | None = None,
    opened_to: str | None = None,
    search: str | None = None,
) -> int:
    """Count trades matching the ledger filters (for pagination totals)."""
    where, params = _build_trade_filters(
        status=status, asset=asset, strategy=strategy, direction=direction,
        execution_type=execution_type, opened_from=opened_from, opened_to=opened_to,
        search=search,
    )
    with get_db() as conn:
        _trade_accounting().install_report_clock(conn)
        row = conn.execute(f"SELECT COUNT(*) AS n FROM trades {where}", tuple(params)).fetchone()
        return int(row["n"] if row else 0)


def get_trades_stats(
    status: str | None = None,
    *,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
    opened_from: str | None = None,
    opened_to: str | None = None,
    search: str | None = None,
) -> dict:
    """Aggregate blotter stats over the FULL filtered set (not just one page).

    Realized metrics use net DOLLAR P&L from each row's recorded cost basis over
    CLOSED trades. Kernel paper dollars are already net; live margin returns include
    their separately recorded costs. Open exposure is the sum of open
    notional (size * entry price). Computed entirely in SQL so a large ledger never
    streams every row into the API process.
    """
    where, params = _build_trade_filters(
        status=status, asset=asset, strategy=strategy, direction=direction,
        execution_type=execution_type, opened_from=opened_from, opened_to=opened_to,
        search=search,
    )
    accounting = _trade_accounting()
    notional = "ABS(COALESCE(size, 0) * COALESCE(fill_entry_price, entry_price, signal_entry_price, 0))"
    reports = accounting.reported_trades_sql(
        f"CASE WHEN UPPER(status)='OPEN' THEN {notional} ELSE 0 END AS exposure",
        f"{where} ORDER BY rowid",
    )
    sql = f"""
        SELECT
          COUNT(*) AS total,
          SUM(state = 'OPEN') AS open_count,
          SUM(state = 'CLOSED') AS closed_count,
          SUM(state = 'FAILED') AS failed_count,
          SUM(exposure) AS open_exposure,
          COUNT(net) AS measured_count, SUM(net) AS net_pnl,
          SUM(CASE WHEN net > 0 THEN net ELSE 0 END) AS gross_profit,
          SUM(CASE WHEN net < 0 THEN net ELSE 0 END) AS gross_loss,
          SUM(CASE WHEN net > 0 THEN 1 ELSE 0 END) AS wins,
          SUM(CASE WHEN net < 0 THEN 1 ELSE 0 END) AS losses,
          MAX(net) AS best,
          MIN(net) AS worst
        FROM ({reports})
    """
    with get_db() as conn:
        accounting.install_report_clock(conn)
        row = conn.execute(sql, tuple(params)).fetchone()
    r = dict(row) if row else {}

    wins = int(r.get("wins") or 0)
    losses = int(r.get("losses") or 0)
    decided = wins + losses
    gross_profit = float(r.get("gross_profit") or 0.0)
    gross_loss = float(r.get("gross_loss") or 0.0)  # <= 0
    coverage = accounting.report_totals(
        int(r.get("closed_count") or 0), int(r.get("measured_count") or 0), r.get("net_pnl"),
    )
    net_pnl = coverage.pop("net_pnl_usd")
    return {
        "total": int(r.get("total") or 0),
        "open_count": int(r.get("open_count") or 0),
        "closed_count": int(r.get("closed_count") or 0),
        "failed_count": int(r.get("failed_count") or 0),
        "open_exposure": float(r.get("open_exposure") or 0.0),
        "net_pnl": net_pnl,
        **coverage,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "wins": wins,
        "losses": losses,
        "decided": decided,
        # win_rate / profit_factor / expectancy are None when undefined (no decided
        # trades / no losses) so the UI renders "—"/"∞" instead of a misleading 0.
        "win_rate": (wins / decided) if decided else None,
        "profit_factor": (gross_profit / abs(gross_loss)) if gross_loss < 0 else None,
        "avg_win": (gross_profit / wins) if wins else None,
        "avg_loss": (gross_loss / losses) if losses else None,  # <= 0
        "expectancy": (net_pnl / decided) if decided and net_pnl is not None else None,
        "best": (float(r["best"]) if r.get("best") is not None else None),
        "worst": (float(r["worst"]) if r.get("worst") is not None else None),
    }


def get_daily_pnl(
    closed_from: str,
    closed_to_exclusive: str,
    *,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
) -> list[dict]:
    """Aggregate realized net and gross P&L per UTC calendar day of ``closed_at``.

    Uses the half-open UTC interval ``[closed_from, closed_to_exclusive)`` and
    the measured cost projection over CLOSED trades so totals match
    ``get_trades_stats`` and the trading desk fills.
    """
    where, params = _build_trade_filters(
        status="CLOSED",
        asset=asset,
        strategy=strategy,
        direction=direction,
        execution_type=execution_type,
    )
    accounting = _trade_accounting()
    reports = accounting.reported_trades_sql(
        "substr(report_utc(closed_at),1,10) AS day",
        f"{where} AND report_utc(closed_at)>=report_utc(?) AND report_utc(closed_at)<report_utc(?) ORDER BY rowid",
    )
    sql = f"""
        SELECT day, COUNT(*) AS trades, COUNT(net) AS measured_count, SUM(net) AS measured_net_pnl_usd,
               CASE WHEN COUNT(gross) = COUNT(*) THEN SUM(gross) END AS gross_pnl,
               COUNT(*) FILTER (WHERE net > 0) AS wins,
               COUNT(*) FILTER (WHERE net < 0) AS losses,
               COUNT(*) FILTER (WHERE net = 0) AS breakeven,
               MAX(net) AS best, MIN(net) AS worst
          FROM ({reports}) GROUP BY day ORDER BY day ASC
    """
    with get_db() as conn:
        accounting.install_report_clock(conn)
        rows = conn.execute(sql, tuple(params) + (closed_from, closed_to_exclusive)).fetchall()
    result = []
    for row in rows:
        coverage = accounting.report_totals(row["trades"], row["measured_count"], row["measured_net_pnl_usd"])
        result.append({**dict(row), "net_pnl": coverage.pop("net_pnl_usd"), **coverage})
    return result


def get_daily_pnl_trades(
    closed_from: str,
    closed_to_exclusive: str,
    *,
    asset: str | None = None,
    strategy: str | None = None,
    direction: str | None = None,
    execution_type: str | None = None,
    limit: int = 200,
) -> tuple[list[dict], int]:
    """List closed trades in a UTC ``closed_at`` window with canonical net P&L."""
    safe_limit = max(1, min(int(limit or 200), 1000))
    where, params = _build_trade_filters(
        status="CLOSED",
        asset=asset,
        strategy=strategy,
        direction=direction,
        execution_type=execution_type,
    )
    accounting = _trade_accounting()
    reports = accounting.reported_trades_sql(
        "id,display_id,strategy_id,strategy,strategy_name,asset,symbol,direction,status,execution_type,"
        "entry_price,fill_entry_price,exit_price,fill_exit_price,opened_at,closed_at,signal_data",
        f"{where} AND report_utc(closed_at)>=report_utc(?) AND report_utc(closed_at)<report_utc(?)",
    )
    sql = f"""
        SELECT id,display_id,strategy_id,strategy,strategy_name,asset,symbol,direction,status,execution_type,
               size,leverage,entry_price,fill_entry_price,exit_price,fill_exit_price,opened_at,closed_at,signal_data,
               gross AS gross_pnl_usd, net AS net_pnl_usd, measurement_status,
               CASE WHEN net IS NOT NULL THEN fee_dollars END AS fees_usd,
               CASE WHEN net IS NOT NULL THEN funding END AS funding_usd, COUNT(*) OVER () AS total
          FROM ({reports})
         ORDER BY report_utc(closed_at) DESC,id DESC LIMIT ?
    """
    with get_db() as conn:
        accounting.install_report_clock(conn)
        rows = [dict(row) for row in conn.execute(sql, (*params, closed_from, closed_to_exclusive, safe_limit))]
    total = int(rows[0]["total"]) if rows else 0
    for row in rows:
        row.pop("total")
    return rows, total


def get_open_trades(exclude_bots: bool = False) -> list[dict]:
    """Get all open trades.

    When ``exclude_bots`` is True, Bot Factory PAPER trades (source='bot:{id}')
    are omitted so live/strategy risk-reasoning contexts never count them as
    real exposure. A live-armed bot's LIVE rows are real exchange exposure and
    stay visible. Defaults False to preserve every existing caller.
    """
    bot_filter = (
        " AND NOT (COALESCE(source, '') LIKE 'bot:%'"
        " AND LOWER(COALESCE(execution_type, 'paper')) != 'live')"
        if exclude_bots
        else ""
    )
    with get_db() as conn:
        rows = conn.execute(
            # `strategy` is the human-facing label the live/open-trades UI renders
            # ({trade.strategy || '--'}); it was omitted here (unlike get_recent_trades /
            # get_all_trades), so every open position showed "--". It also feeds
            # _append_exchange_only_positions' strategy-attribution and the CLI table.
            "SELECT id, display_id, strategy, strategy_id, strategy_name, asset, symbol, direction, size, "
            "entry_price, signal_entry_price, fill_entry_price, exit_price, signal_exit_price, "
            "fill_exit_price, status, execution_type, pnl, pnl_pct, pnl_usd, net_pnl_pct, fees_pct, "
            "regime, signal_data, opened_at, closed_at, timeframe, source, leverage, book, created_at "
            f"FROM trades WHERE status = 'OPEN'{bot_filter} ORDER BY opened_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def insert_approval(
    approval_type: str,
    target_type: str = "strategy",
    target_id: str | None = None,
    requested_status: str | None = None,
    status: str = "pending_approval",
    actor: str | None = None,
    reason: str | None = None,
    payload: object | None = None,
    feedback: str | None = None,
    decision: str | None = None,
    error: str | None = None,
    owner: str = "ceo",
    expires_at: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Storage primitive: INSERT one approval row and return its ID.

    Pure storage — this deliberately knows nothing about approval *workflow*
    (deadline policy, smart classification, mode-driven auto-approve). That
    logic lives one layer up in :mod:`forven.control_plane.approvals`, which is
    allowed to import this module; the reverse direction is what put the
    storage layer inside the import cycle. Callers that want the full workflow
    should call ``forven.control_plane.approvals.create_approval``.

    ``expires_at`` is accepted as data: the deadline is *computed* by the
    control plane and merely *recorded* here.
    """
    now = _now()
    payload_json = _serialize_json_value(payload)
    if is_experiment_review(owner) or is_experiment_review(actor):
        raise ValueError("Experiment reviewers cannot request or own approvals.")
    resolved_owner = _normalize_approval_owner(owner) or "ceo"
    norm_type = approval_type.strip().lower()

    def _insert(target_conn: sqlite3.Connection) -> int:
        target_conn.execute(
            """
            INSERT INTO approvals
            (approval_type, target_type, target_id, requested_status, status, actor, reason, payload, feedback, decision, error, owner, expires_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                norm_type,
                (target_type or "strategy").strip().lower(),
                (target_id or None),
                requested_status,
                status.strip().lower(),
                actor,
                reason,
                payload_json,
                feedback,
                decision,
                error,
                resolved_owner,
                expires_at,
                now,
                now,
            ),
        )
        row = target_conn.execute("SELECT last_insert_rowid() as approval_id").fetchone()
        return int(row["approval_id"])

    if conn is not None:
        return _insert(conn)
    with get_db() as managed_conn:
        return _insert(managed_conn)


def mark_approval_auto_approved(approval_id: int) -> None:
    """Storage primitive: stamp the ``auto_approved`` audit flag on one row.

    Written by the control plane after a mode-driven auto-approve so the UI can
    distinguish "a human clicked approve" from "policy approved this for you".
    """
    with get_db() as conn:
        conn.execute(
            "UPDATE approvals SET auto_approved = 1 WHERE id = ?",
            (int(approval_id),),
        )


def create_approval(
    approval_type: str,
    target_type: str = "strategy",
    target_id: str | None = None,
    requested_status: str | None = None,
    status: str = "pending_approval",
    actor: str | None = None,
    reason: str | None = None,
    payload: object | None = None,
    feedback: str | None = None,
    decision: str | None = None,
    error: str | None = None,
    owner: str = "ceo",
    conn: sqlite3.Connection | None = None,
) -> int:
    """DEPRECATED compatibility shim — call
    ``forven.control_plane.approvals.create_approval`` instead.

    The approval *workflow* (Phase 5 deadline computation, smart
    classification, mode='off' auto-approve) used to run here, inside the
    storage layer: db.py reached up into ``control_plane.approval_modes``,
    ``control_plane.smart_approval``, ``control_plane.approvals`` and
    ``control_plane.models`` from inside this function body. That is a layering
    inversion — storage should RECORD an approval decision, not DECIDE one and
    certainly not invoke the HTTP-layer handler. The workflow now lives in
    ``forven.control_plane.approvals.create_approval``; :func:`insert_approval`
    is the storage primitive it writes through.

    This shim exists only so the seven existing importers
    (brain, policy, agents.tools_brain, lab_matrix_engine,
    live_graduation, plus tests) keep working untouched. Point new code at the
    control-plane function.
    """
    try:
        from forven.control_plane.approvals import (
            create_approval as _control_plane_create_approval,
        )
    except Exception:
        # Control plane unavailable. Degrade to a storage-only insert, which is
        # exactly what the pre-split code did when its own guarded imports of
        # control_plane failed: the row still lands, with expires_at NULL and no
        # mode application. An approval insert must never fail because the
        # workflow layer is unimportable.
        return insert_approval(
            approval_type,
            target_type=target_type,
            target_id=target_id,
            requested_status=requested_status,
            status=status,
            actor=actor,
            reason=reason,
            payload=payload,
            feedback=feedback,
            decision=decision,
            error=error,
            owner=owner,
            expires_at=None,
            conn=conn,
        )

    return _control_plane_create_approval(
        approval_type,
        target_type=target_type,
        target_id=target_id,
        requested_status=requested_status,
        status=status,
        actor=actor,
        reason=reason,
        payload=payload,
        feedback=feedback,
        decision=decision,
        error=error,
        owner=owner,
        conn=conn,
    )


def get_approval(approval_id: int, *, conn: sqlite3.Connection | None = None) -> dict | None:
    """Get a single approval by ID."""
    with get_db() if conn is None else nullcontext(conn) as reader:
        row = reader.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    if not row:
        return None
    approval = dict(row)
    approval["payload"] = _parse_json_value(approval.get("payload"))
    return approval


def _normalize_approval_status(value: str | None) -> str | None:
    normalized = str(value or "").strip().lower()
    return normalized or None


def list_approvals(
    status: str | None = None,
    approval_type: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    owner: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict]:
    """List approvals in descending created_at order."""
    filters = []
    params: list = []

    if _normalize_approval_status(status) == "pending_approval":
        filters.append(PENDING_APPROVAL_SQL)
    elif status is not None:
        filters.append("status = ?")
        params.append(_normalize_approval_status(status))
    if approval_type is not None:
        filters.append("approval_type = ?")
        params.append(_normalize_approval_status(approval_type))
    if target_type is not None:
        filters.append("target_type = ?")
        params.append(_normalize_approval_status(target_type))
    if target_id is not None:
        filters.append("target_id = ?")
        params.append(str(target_id))
    owner_normalized = _normalize_approval_owner(owner) if owner is not None else None
    if owner is not None and owner_normalized is None:
        return []
    if owner_normalized is not None:
        filters.append("owner = ?")
        params.append(owner_normalized)

    where = f" WHERE {' AND '.join(filters)}" if filters else ""

    with get_db() as conn:
        rows = conn.execute(
            f"SELECT * FROM approvals{where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, max(int(limit), 0), max(int(offset), 0)),
        ).fetchall()

    out = []
    for row in rows:
        approval = dict(row)
        approval["payload"] = _parse_json_value(approval.get("payload"))
        out.append(approval)
    return out


class ApprovalTransitionConflict(RuntimeError):
    """Raised when an approval state transition is rejected because the
    expected current status no longer matches (concurrent decision)."""


def update_approval(
    approval_id: int,
    status: str | None = None,
    actor: str | None = None,
    decision: str | None = None,
    feedback: str | None = None,
    reason: str | None = None,
    error: str | None = None,
    owner: str | None = None,
    expected_current_status: str | tuple[str, ...] | None = None,
    *,
    require_unexpired: bool = False,
    conn: sqlite3.Connection | None = None,
) -> dict | None:
    """Update approval state and return the updated row.

    When ``expected_current_status`` is provided, the UPDATE adds a
    ``AND status IN (...)`` predicate. If zero rows are affected the call
    raises ``ApprovalTransitionConflict`` instead of silently overwriting
    a state set by a concurrent decision. The optional deadline check runs
    in that same UPDATE, including when a scheduler is offline.
    """
    now = _now()
    if is_experiment_review(actor):
        raise ValueError("Experiment reviewers cannot decide approvals.")
    status_value = _normalize_approval_status(status) if status is not None else None
    sets: list[str] = ["updated_at = ?"]
    values = [now]

    if status_value is not None:
        sets.append("status = ?")
        values.append(status_value)
    if actor is not None:
        sets.append("actor = ?")
        values.append(actor)
    if decision is not None:
        sets.append("decision = ?")
        values.append(decision)
    if feedback is not None:
        sets.append("feedback = ?")
        values.append(feedback)
    if reason is not None:
        sets.append("reason = ?")
        values.append(reason)
    if error is not None:
        sets.append("error = ?")
        values.append(error)
    if owner is not None:
        normalized_owner = _normalize_approval_owner(owner)
        if normalized_owner is None:
            raise ValueError(f"invalid owner: {owner}")
        sets.append("owner = ?")
        values.append(normalized_owner)

    if status_value is not None and status_value in {"approved", "denied", "revised", "failed"}:
        sets.append("decided_at = ?")
        values.append(now)

    values.append(approval_id)
    set_sql = ", ".join(sets)

    where_sql = "WHERE id = ?"
    if expected_current_status is not None:
        if isinstance(expected_current_status, str):
            expected_tuple: tuple[str, ...] = (expected_current_status,)
        else:
            expected_tuple = tuple(expected_current_status)
        normalized_expected = tuple(_normalize_approval_status(s) for s in expected_tuple)
        placeholders = ",".join("?" * len(normalized_expected))
        where_sql = f"WHERE id = ? AND status IN ({placeholders})"
        values.extend(normalized_expected)
    if require_unexpired:
        # A missing deadline is supported for legacy rows. A malformed
        # deadline must never implicitly authorize an expired request.
        where_sql += " AND (expires_at IS NULL OR expires_at = '' OR julianday(expires_at) > julianday('now'))"

    with get_db() if conn is None else nullcontext(conn) as writer:
        cursor = writer.execute(
            f"UPDATE approvals SET {set_sql} {where_sql}",
            tuple(values),
        )
        affected = cursor.rowcount
    if (expected_current_status is not None or require_unexpired) and affected == 0:
        raise ApprovalTransitionConflict(
            f"approval {approval_id} could not transition to {status_value!r}: "
            "the request changed or expired"
        )
    return get_approval(approval_id, conn=conn)


def reopen_approval_after_failed_apply(
    approval_id: int,
    restore_status: str,
    error: str,
) -> dict | None:
    """Undo an 'approved' decision whose apply step failed.

    APPROVE-STRAND-1: the approve handler marks the row 'approved' (the
    concurrency claim) before applying it. When the apply raises — a mistyped
    GO LIVE, a promotion blocked by a gate — the row must go back to the status
    it had, with the decision cleared, so the operator can act on it again.
    Only touches a row that is still 'approved'.
    """
    status_value = _normalize_approval_status(restore_status) or "pending_approval"
    with get_db() as conn:
        conn.execute(
            "UPDATE approvals SET status = ?, decision = NULL, decided_at = NULL, "
            "error = ?, updated_at = ? WHERE id = ? AND status = 'approved'",
            (status_value, str(error or "")[:2000], _now(), approval_id),
        )
    return get_approval(approval_id)


def get_strategies(
    status: str | None = None,
    owner: str | None = None,
) -> list[dict]:
    """Get strategies, optionally filtered by status and owner."""
    with get_db() as conn:
        filters: list[str] = []
        params: list[str] = []

        if status is not None:
            filters.append("(status = ? OR stage = ?)")
            params.extend([status, status])
        if owner is not None:
            filters.append("owner = ?")
            params.append(owner)

        from_clause = " FROM strategies s LEFT JOIN hypotheses h ON h.id = s.hypothesis_id"
        select_clause = "SELECT s.*, h.display_id AS hypothesis_display_id"
        if filters:
            qualified_filters = [
                clause.replace("status", "s.status").replace("stage", "s.stage").replace("owner", "s.owner")
                for clause in filters
            ]
            where = f" WHERE {' AND '.join(qualified_filters)}"
            rows = conn.execute(
                f"{select_clause}{from_clause}{where} ORDER BY s.updated_at DESC",
                tuple(params),
            ).fetchall()
        else:
            rows = conn.execute(
                f"{select_clause}{from_clause} ORDER BY s.updated_at DESC"
            ).fetchall()
        
        from forven.util import normalize_stage
        
        results = []
        for r in rows:
            d = dict(r)
            # Ensure stage is canonical
            d["stage"] = normalize_stage(d.get("stage") or d.get("status"))
            results.append(d)
        return results


def next_container_id(conn: sqlite3.Connection, prefix: str) -> str:
    """Allocate the next sequential container ID for prefix."""
    normalized = str(prefix or "").strip().upper()
    if not normalized:
        raise ValueError("prefix is required")

    conn.execute(
        "INSERT OR IGNORE INTO container_counters (prefix, next_val) VALUES (?, 1)",
        (normalized,),
    )
    try:
        row = conn.execute(
            "UPDATE container_counters SET next_val = next_val + 1 "
            "WHERE prefix = ? RETURNING next_val - 1 AS allocated",
            (normalized,),
        ).fetchone()
        current = int(row["allocated"] or 1) if row else 1
    except sqlite3.OperationalError:
        # Fallback for older SQLite builds without RETURNING support.
        row = conn.execute(
            "SELECT next_val FROM container_counters WHERE prefix = ?",
            (normalized,),
        ).fetchone()
        current = int(row["next_val"] or 1) if row else 1
        conn.execute(
            "UPDATE container_counters SET next_val = ? WHERE prefix = ?",
            (current + 1, normalized),
        )
    return format_prefixed_id(normalized, current)


def assign_task_display_id(conn: sqlite3.Connection, task_id: int) -> str:
    """Stamp an agent task's display id from its own row id and return it.

    Task display ids used to come from the ``T`` container counter, but some rows
    (recall audit records) are inserted without it and advance only the rowid. The
    counter then lagged and handed out display ids already held by other rows, so
    transcripts, tool audits and every ``display_id = ?`` task lookup could land on
    the wrong task until a restart renumbered them (2026-09-25 crucible review).
    The row id is unique, so the display id derived from it is too; the counter is
    kept ahead of it for any caller that still allocates from it.
    """
    numeric_id = int(task_id)
    display_id = format_prefixed_id("T", numeric_id)
    conn.execute(
        "UPDATE agent_tasks SET display_id = ? WHERE id = ? AND COALESCE(display_id, '') != ?",
        (display_id, numeric_id, display_id),
    )
    conn.execute("INSERT OR IGNORE INTO container_counters (prefix, next_val) VALUES ('T', 1)")
    conn.execute(
        "UPDATE container_counters SET next_val = MAX(next_val, ?) WHERE prefix = 'T'",
        (numeric_id + 1,),
    )
    return display_id


def update_display_id(
    conn: sqlite3.Connection,
    strategy_id: str,
    stage: str | None,
    base_id: int | None,
) -> str:
    """Keep display_id as a stable alias of strategies.id."""
    if base_id is None:
        row = conn.execute(
            "SELECT base_id FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()
        base_id = int(row["base_id"] or 0) if row else 0
    if base_id <= 0:
        new_sid = next_container_id(conn, "S")
        base_id = int(new_sid[1:])
        conn.execute(
            "UPDATE strategies SET base_id = ? WHERE id = ?",
            (base_id, strategy_id),
        )

    normalized_id = str(strategy_id or "").strip()
    display_id = normalized_id or format_prefixed_id("S", int(base_id))
    conn.execute(
        "UPDATE strategies SET display_id = ?, last_prefix = ? WHERE id = ?",
        (display_id, "S", strategy_id),
    )
    return display_id


def append_audit_summary(conn: sqlite3.Connection, strategy_id: str, event: dict):
    """Append event to strategies.audit_summary, retaining the latest 50 entries."""
    row = conn.execute(
        "SELECT audit_summary FROM strategies WHERE id = ?",
        (strategy_id,),
    ).fetchone()
    existing = _parse_json_value(row["audit_summary"]) if row else []
    if not isinstance(existing, list):
        existing = []
    existing.append(event)
    if len(existing) > 50:
        existing = existing[-50:]
    conn.execute(
        "UPDATE strategies SET audit_summary = ? WHERE id = ?",
        (json.dumps(existing), strategy_id),
    )


def log_tool_call(
    task_display_id: str,
    agent_id: str | None,
    tool_name: str,
    input_data: dict | None,
    output_summary: str | None,
    duration_ms: int | None,
):
    """Record a tool invocation in task_audit_log."""
    if not task_display_id or not tool_name:
        return
    with get_db() as conn:
        conn.execute(
            "INSERT INTO task_audit_log (task_id, agent_id, tool_name, input_json, output_summary, duration_ms) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(task_display_id).strip(),
                str(agent_id).strip() if agent_id else None,
                str(tool_name).strip(),
                json.dumps(input_data or {})[:2000],
                str(output_summary or "")[:500],
                int(duration_ms or 0),
            ),
        )


# DUP-1: stages in which a strategy actually places (paper or real) trades. Two
# strategies with identical type/symbol/timeframe/params in these stages double
# exposure on every signal.
_TRADING_STAGES = frozenset({"paper", "paper_trading", "live", "live_graduated", "deployed"})


def _duplicate_symbol_variants(symbol: str, params: dict | None = None) -> list[str]:
    """SYMBOL-DUP-2: every stored spelling that names the same market as
    ``symbol``, for the duplicate check's comparison.

    Mint-time normalisation only landed 2026-07-02, so legacy rows still hold
    bare ('ETH'), dashed ('ETH-USDT') or glued ('ETHUSDT') forms — and exact
    string equality let 'ETH' and 'ETH/USDT' register AND promote as two
    strategies trading the identical signal (S06298/S06299, S06538/S06539:
    fills fractions of a second apart, P&L identical to the cent). The bare
    base is a variant only for the default USDT quote: a bare legacy row is
    ambiguous, and colliding it with the default-quote market is the safe
    reading — refusing a possible duplicate beats doubling exposure."""
    raw = str(symbol or "").strip().upper()
    variants = {raw} if raw else set()
    canonical = normalize_strategy_symbol_strict(raw, params)
    if canonical:
        base, _, quote = canonical.partition("/")
        variants.update({canonical, f"{base}-{quote}", f"{base}{quote}"})
        if quote == "USDT":
            variants.add(base)
    # SYMBOL-DUP-3: a glued legacy spelling ('SOLUSDT') has no separator, so
    # the strict normaliser reads it as a bare base and canonicalises it to
    # 'SOLUSDT/USDT' — the variant set above then never contains 'SOL/USDT',
    # and a glued CANDIDATE sails past a canonical INCUMBENT (the reverse of
    # the orientation the canonical branch covers). Split a trailing known
    # quote (longest first, so 'FDUSD' wins over 'USD') and add that reading's
    # variants too. A false split (e.g. 'PYUSD' → 'PY/USD') only widens the
    # duplicate net, which is the safe direction.
    if raw and "/" not in raw and "-" not in raw and re.fullmatch(r"[A-Z0-9]+", raw):
        for quote in sorted(_KNOWN_QUOTE_CURRENCIES, key=len, reverse=True):
            if raw.endswith(quote):
                glued_base = raw[: -len(quote)]
                if re.fullmatch(r"[A-Z0-9]{2,8}", glued_base):
                    variants.update({f"{glued_base}/{quote}", f"{glued_base}-{quote}"})
                    if quote == "USDT":
                        variants.add(glued_base)
                    break
    variants.discard("")
    return sorted(variants) if variants else [raw]


def find_duplicate_trading_strategy(
    conn: sqlite3.Connection,
    *,
    type_: str,
    symbol: str,
    timeframe: str,
    params: dict | None,
    exclude_id: str | None = None,
) -> str | None:
    """The id of an existing TRADING-stage strategy with the identical
    type + symbol + timeframe + params, or None. Canonical (sorted-key) JSON
    comparison so key order can't defeat the check; canonical symbol-variant
    matching (SYMBOL-DUP-2) so a spelling difference ('ETH' vs 'ETH/USDT')
    can't either."""
    params_canon = json.dumps(params or {}, sort_keys=True)
    stage_ph = ",".join("?" for _ in _TRADING_STAGES)
    sym_variants = _duplicate_symbol_variants(symbol, params)
    sym_ph = ",".join("?" for _ in sym_variants)
    for row in conn.execute(
        f"SELECT id, params FROM strategies WHERE type = ? "
        f"AND UPPER(TRIM(COALESCE(symbol, ''))) IN ({sym_ph}) AND timeframe = ? "
        f"AND LOWER(TRIM(COALESCE(stage, ''))) IN ({stage_ph})",
        (str(type_ or ""), *sym_variants, str(timeframe or "1h"), *sorted(_TRADING_STAGES)),
    ).fetchall():
        if exclude_id and str(row["id"]) == str(exclude_id):
            continue
        try:
            existing_canon = json.dumps(json.loads(row["params"] or "{}"), sort_keys=True)
        except Exception:
            continue
        if existing_canon == params_canon:
            return str(row["id"])
    return None


# Per-field caps for transcript rows. Generous enough to read a full thought
# process; anything larger already landed (gzipped, in full) in
# tool_truncations via the tool-output caps.
_TASK_MESSAGE_TEXT_CAP = 20_000
_TASK_MESSAGE_ARGS_CAP = 8_000


def append_task_message(
    task_display_id: str,
    agent_id: str | None,
    seq: int,
    role: str,
    *,
    content: str | None = None,
    reasoning: str | None = None,
    tool_name: str | None = None,
    tool_call_id: str | None = None,
    tool_args: str | None = None,
    tool_result: str | None = None,
    provider: str | None = None,
    model_id: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    tool_round: int | None = None,
) -> bool:
    """Append one transcript turn for an agent task. Best-effort: transcript
    persistence must never fail the run itself."""
    if not task_display_id or not role:
        return False

    def _cap(value: str | None, cap: int) -> str | None:
        if value is None:
            return None
        text = str(value)
        if len(text) > cap:
            return text[:cap] + f"\n… [truncated {len(text) - cap} chars]"
        return text

    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO agent_task_messages "
                "(task_display_id, agent_id, seq, tool_round, role, content, reasoning, "
                " tool_name, tool_call_id, tool_args, tool_result, provider, model_id, "
                " input_tokens, output_tokens) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(task_display_id).strip(),
                    str(agent_id).strip() if agent_id else None,
                    int(seq),
                    int(tool_round) if tool_round is not None else None,
                    str(role).strip(),
                    _cap(content, _TASK_MESSAGE_TEXT_CAP),
                    _cap(reasoning, _TASK_MESSAGE_TEXT_CAP),
                    str(tool_name).strip() if tool_name else None,
                    str(tool_call_id).strip() if tool_call_id else None,
                    _cap(tool_args, _TASK_MESSAGE_ARGS_CAP),
                    _cap(tool_result, _TASK_MESSAGE_TEXT_CAP),
                    str(provider).strip() if provider else None,
                    str(model_id).strip() if model_id else None,
                    int(input_tokens) if input_tokens is not None else None,
                    int(output_tokens) if output_tokens is not None else None,
                ),
            )
        return True
    except Exception as exc:  # noqa: BLE001 - transcript writes are best-effort
        log.warning("append_task_message failed for %s: %s", task_display_id, exc)
        return False


def get_task_messages(task_display_id: str) -> list[dict]:
    """Return the full ordered transcript for one agent task."""
    if not task_display_id:
        return []
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM agent_task_messages WHERE task_display_id = ? ORDER BY seq ASC, id ASC",
            (str(task_display_id).strip(),),
        ).fetchall()
    return [dict(r) for r in rows]


def record_agent_spend(
    agent_id: str | None,
    *,
    cost_usd: float | None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> bool:
    """Fold one completed run into the per-agent daily spend rollup.

    Best-effort: spend accounting must never fail the run itself.
    """
    normalized_agent = str(agent_id or "").strip().lower()
    if not normalized_agent:
        return False
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO agent_spend_daily (day, agent_id, tasks, cost_usd, input_tokens, output_tokens) "
                "VALUES (?, ?, 1, ?, ?, ?) "
                "ON CONFLICT(day, agent_id) DO UPDATE SET "
                "tasks = tasks + 1, "
                "cost_usd = cost_usd + excluded.cost_usd, "
                "input_tokens = input_tokens + excluded.input_tokens, "
                "output_tokens = output_tokens + excluded.output_tokens, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')",
                (
                    day,
                    normalized_agent,
                    float(cost_usd or 0.0),
                    int(input_tokens or 0),
                    int(output_tokens or 0),
                ),
            )
        return True
    except Exception as exc:  # noqa: BLE001 - spend rollup is best-effort
        log.warning("record_agent_spend failed for %s: %s", normalized_agent, exc)
        return False


def get_agent_spend(days: int = 30) -> list[dict]:
    """Per-agent spend rollup for the last ``days`` days (newest first)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d")
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM agent_spend_daily WHERE day >= ? ORDER BY day DESC, agent_id ASC",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def parent_strategy_lineage_error(conn, parent_strategy_id: str | None) -> str | None:
    """Why ``parent_strategy_id`` cannot parent a new strategy, or None.

    None when there is no parent or it exists. Callers check this before doing
    any irreversible work.
    """
    parent = str(parent_strategy_id or "").strip()
    if not parent:
        return None
    row = conn.execute("SELECT 1 FROM strategies WHERE id = ?", (parent,)).fetchone()
    if not row:
        return f"parent_strategy_id {parent!r} not found"
    return None


def create_strategy_container(
    conn: sqlite3.Connection,
    name: str,
    type_: str,
    symbol: str,
    timeframe: str,
    params: dict | None,
    stage: str = "quick_screen",
    model: str | None = None,
    model_id: str | None = None,
    source: str | None = None,
    source_ref: str | None = None,
    hypothesis_id: str | None = None,
    strategy_id: str | None = None,
    parent_strategy_id: str | None = None,
    origin_task_id: str | None = None,
    sandbox_only: bool = False,
    status_reason: str | None = None,
) -> tuple[str, str, int]:
    """Create a strategy container row with canonical immutable Sxxxxx IDs.

    If `parent_strategy_id` is provided, validates that it exists; a variant
    may test a different idea than its parent. Raises ValueError when missing.

    A strategy that cannot be fairly tested is created directly in the
    graveyard (stage='archived') with an untestable `status_reason`.
    """
    if origin_task_id and agent_task_is_mission(conn, origin_task_id):
        raise ValueError("A directed comparison cannot register a strategy. Review the evidence in Missions.")
    # TRADE-MODE-1 (2026-07-06 audit): a class whose supported_trade_modes
    # excludes long_only was silently backtested long_only anyway — the
    # trade-mode resolver defaults to long_only when params carry no
    # trade_mode, and long_only is always "supported" at resolution. Every
    # short/both-only strategy therefore ran the whole funnel in the wrong
    # direction (e.g. custom/adx_momentum_short). This is the single choke
    # point every creation path funnels through, so inject the class's own
    # preferred direction here. Best-effort: registry unavailable -> no-op.
    params = dict(params or {})
    if not sandbox_only and "trade_mode" not in params:
        try:
            from forven.strategies.registry import _TYPE_MAP, discover

            discover()
            cls = _TYPE_MAP.get(str(type_ or "").strip())
            supported = getattr(cls, "supported_trade_modes", None) if cls else None
            modes = {str(m).strip().lower() for m in supported} if supported else set()
            if modes and "long_only" not in modes:
                params["trade_mode"] = "both" if "both" in modes else sorted(modes)[0]
        except Exception:
            pass
    elif not sandbox_only and str(params.get("trade_mode") or "").strip().lower() == "both":
        # TRADE-MODE-4 (2026-07-08): the inverse of TRADE-MODE-1. When params
        # carry trade_mode='both' that the archetype CANNOT run — a long-only
        # built-in (macd, williams_r, ...) stamped with 'both' by a CRUX-1
        # short/both authoring directive it can't honor — clamp to the runnable
        # long side at MINT. Left as-is, the deterministic validation
        # backtest hard-fails "does not support trade_mode='both'", which the
        # pipeline classifies terminal (_DETERMINISTIC_ERROR_TOKENS) and ARCHIVES
        # the whole strategy over a config technicality (the 2026-07-08 alert
        # wave). Clamping here makes the stored config internally consistent and
        # mirrors the backtest-time clamp (resolve_backtest_trade_mode
        # TRADE-MODE-3) at the source. A dual-side class that genuinely declares
        # 'both' supports it and is untouched; short_only is left as-is (a
        # long-only archetype has no faithful short interpretation — a clean
        # failure beats a silent long-for-short swap). Best-effort and only for
        # archetypes we can POSITIVELY introspect (registry hit + probe); any
        # introspection failure leaves params for the backtest-time clamp.
        try:
            from forven.strategies.registry import _TYPE_MAP, discover

            discover()
            cls = _TYPE_MAP.get(str(type_ or "").strip())
            if cls is not None:
                from forven.strategies.backtest import (
                    get_strategy_supported_trade_modes,
                )

                try:
                    probe = cls("__trade_mode_probe__", dict(params))
                except Exception:
                    probe = None
                supported = get_strategy_supported_trade_modes(
                    strategy_type=type_, params=params, strategy_obj=probe,
                )
                if "both" not in supported:
                    params["trade_mode"] = "long_only"
                    log.warning(
                        "create_strategy_container: archetype %r does not support "
                        "trade_mode='both' — clamped to long_only at mint "
                        "(TRADE-MODE-4)",
                        type_,
                    )
        except Exception:
            pass
    # RISK-PARITY-1: lift unit-unambiguous top-level risk params (time_stop_bars)
    # into the honored execution_profile channel at mint, so the engine actually
    # enforces them in backtest/paper/live instead of leaving them silently inert
    # (S05276 held 95h past its declared 60h ceiling). Mint-time only — never
    # applied at backtest resolution, so existing strategies' verdicts don't drift.
    try:
        from forven.strategies.sizing import lift_unambiguous_risk_params

        params = lift_unambiguous_risk_params(params)
    except Exception:
        pass
    # SYMBOL-VALID-1: fabricated symbols (MULTI/USDT, BASKET/USDT), inverted
    # pairs, and dataset-context leaks (ETH/USDT-8H) wedge the gauntlet in an
    # eternal blocked_data backfill loop and hammer the exchange with requests
    # for markets that don't exist. Repair the repairable, reject the fabricated
    # — loudly, at the mint chokepoint, so the author sees WHY instead of the
    # strategy silently rotting in the Forge. Unlike the class-introspection
    # guards above, this runs for sandbox_only registrations too (the dropzone
    # import path is where several fake-symbol strategies came from) — symbol
    # validity is independent of the strategy class. The validator fails OPEN on
    # infra errors, so a registry/lake hiccup can never block a legitimate mint.
    # An OMITTED symbol keeps the legacy default-fill behavior — only a symbol the
    # caller actually provided is validated.
    if str(symbol or "").strip():
        from forven.dataeng.coverage import validate_strategy_symbol

        _symbol_verdict = validate_strategy_symbol(symbol)
        if not _symbol_verdict.get("ok"):
            raise ValueError(
                f"cannot create strategy on symbol {symbol!r}: {_symbol_verdict.get('reason')}"
            )
        if _symbol_verdict.get("repaired"):
            log.warning(
                "create_strategy_container: repaired market symbol %r -> %r (%s)",
                symbol, _symbol_verdict.get("symbol"), _symbol_verdict.get("reason"),
            )
        symbol = str(_symbol_verdict.get("symbol") or symbol)
    normalized_parent = str(parent_strategy_id or "").strip() or None
    lineage_error = parent_strategy_lineage_error(conn, normalized_parent)
    if lineage_error:
        raise ValueError(lineage_error)
    requested_id = str(strategy_id or "").strip().upper()
    requested_numeric = _extract_numeric_suffix(requested_id, expected_prefix="S")
    final_strategy_id: str
    base_id: int
    if requested_numeric and requested_numeric > 0:
        candidate_strategy_id = format_prefixed_id("S", requested_numeric)
        existing = conn.execute(
            "SELECT 1 FROM strategies WHERE id = ?",
            (candidate_strategy_id,),
        ).fetchone()
        if not existing:
            final_strategy_id = candidate_strategy_id
            base_id = requested_numeric
            conn.execute(
                "INSERT OR IGNORE INTO container_counters (prefix, next_val) VALUES ('S', 1)"
            )
            conn.execute(
                "UPDATE container_counters SET next_val = CASE WHEN next_val <= ? THEN ? ELSE next_val END WHERE prefix = 'S'",
                (base_id, base_id + 1),
            )
        else:
            final_strategy_id = next_container_id(conn, "S")
            base_id = int(final_strategy_id[1:])
    else:
        final_strategy_id = next_container_id(conn, "S")
        base_id = int(final_strategy_id[1:])

    normalized_stage = str(stage or "quick_screen").strip().lower() or "quick_screen"
    # SYMBOL-1: an EXPLICIT symbol that cannot be repaired into a canonical pair
    # is rejected, never silently rerouted — the old BTC/USDT last resort let a
    # fabricated placeholder trade a substrate its hypothesis disclaimed, with
    # the API echoing the original symbol while the DB stored BTC/USDT. Callers
    # that omit the symbol entirely keep the legacy documented default.
    explicit_symbol = str(symbol or "").strip()
    if explicit_symbol and explicit_symbol.upper() != "GENERIC":
        if normalize_strategy_symbol_strict(symbol, params) is None:
            raise ValueError(
                f"unknown symbol {explicit_symbol!r}: not repairable into a canonical "
                "BASE/QUOTE pair — pass a real market symbol (e.g. 'BTC/USDT') instead "
                "of a placeholder; the container was NOT created"
            )
    normalized_symbol = _normalize_strategy_symbol(symbol, params)
    # DUP-1: refuse creating a strategy DIRECTLY INTO a trading stage when an exact
    # duplicate is already trading — same type + symbol + timeframe + identical params
    # trades the identical signal, silently DOUBLING exposure on every entry
    # (S05275/S05276: the same Donchian registered twice booked two identical SOL longs
    # 4.5s apart). Research-stage duplicates are allowed (candidates legitimately share
    # baseline params before the sweep differentiates them); the same check guards the
    # promotion path (find_duplicate_trading_strategy), which is where a research-stage
    # dup would otherwise become double exposure.
    if normalized_stage in _TRADING_STAGES:
        _dup_id = find_duplicate_trading_strategy(
            conn, type_=str(type_ or ""), symbol=normalized_symbol,
            timeframe=str(timeframe or "1h"), params=params,
        )
        if _dup_id:
            raise ValueError(
                f"duplicate strategy: {_dup_id} is already trading the identical "
                f"type/symbol/timeframe/params ({type_} {normalized_symbol} {timeframe or '1h'}) — "
                "registering it again would double exposure on every signal; archive the "
                "existing strategy first if you mean to replace it"
            )
    stage_aliases = {
        "researching": "quick_screen",
        "developing": "quick_screen",
        "research_only": "archived",
        "research-only": "archived",
        "researchonly": "archived",
        "backtesting": "gauntlet",
        "paper_trading": "paper",
        "papertrading": "paper",
        "paper-trading": "paper",
        "deployed": "live_graduated",
    }
    if normalized_stage in LEGACY_REVIEW_STAGES:
        normalized_stage = "quick_screen"
        status_reason = status_reason or _REVIEW_REVALIDATION
    normalized_stage = stage_aliases.get(normalized_stage, normalized_stage)
    display_id = final_strategy_id
    generated_name = build_strategy_container_name(
        symbol=normalized_symbol,
        type_=type_,
        strategy_id=final_strategy_id,
    )
    owner = _STAGE_TO_AGENT.get(normalized_stage)
    now = _now()
    normalized_hypothesis_id = str(hypothesis_id or "").strip() or None
    normalized_origin_task_id = str(origin_task_id or "").strip() or None
    conn.execute(
        "INSERT INTO strategies "
        "(id, name, type, runtime_type, symbol, timeframe, params, status, stage, owner, hypothesis_id, base_id, display_id, last_prefix, model, model_id, source, source_ref, stage_changed_at, audit_summary, parent_strategy_id, origin_task_id, sandbox_only, status_reason, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?)",
        (
            final_strategy_id,
            generated_name,
            str(type_ or ""),
            str(type_ or ""),
            normalized_symbol,
            str(timeframe or "1h"),
            json.dumps(params or {}),
            normalized_stage,
            normalized_stage,
            owner,
            normalized_hypothesis_id,
            base_id,
            display_id,
            "S",
            model,
            model_id,
            str(source or "").strip() or None,
            str(source_ref or "").strip() or None,
            now,
            normalized_parent,
            normalized_origin_task_id,
            1 if sandbox_only else 0,
            str(status_reason or "").strip() or None,
            now,
            now,
        ),
    )
    return final_strategy_id, display_id, base_id


def agent_is_retired(conn: sqlite3.Connection, agent_id: str) -> bool:
    """Do not dispatch a retired worker or conflate it with a custom agent."""
    if agent_id.strip().lower() not in DEPRECATED_AGENT_IDS:
        return False
    row = conn.execute("SELECT name, role FROM agents WHERE id = ?", (agent_id,)).fetchone()
    return row is None or retired_builtin_identity(agent_id, row["name"], row["role"])


def create_task_container(
    conn: sqlite3.Connection,
    agent_id: str,
    task_type: str,
    title: str,
    description: str,
    input_data: dict | None,
    strategy_id: str | None = None,
    priority: int = 0,
    source: str = "system",
    *,
    deduplicate_title: bool = True,
) -> tuple[int, str]:
    """Create agent task with auto-generated T-id."""
    from forven.system_mode_policy import initial_queue_status_for_source, normalize_task_source

    normalized_agent = str(agent_id or "").strip()
    normalized_type = str(task_type or "").strip()
    if is_experiment_review(normalized_agent, normalized_type):
        raise ValueError("Start experiment reviews through Missions.")
    if agent_task_is_retired(conn, normalized_agent, normalized_type):
        raise ValueError("This agent is retired. Review the original task and choose an active agent.")
    normalized_source = normalize_task_source(source)
    return _insert_task_container(
        conn, normalized_agent, normalized_type, title, description, input_data,
        strategy_id=strategy_id, priority=priority, source=normalized_source,
        initial_status=initial_queue_status_for_source(normalized_source), deduplicate_title=deduplicate_title,
    )


def _insert_task_container(
    conn: sqlite3.Connection, normalized_agent: str, normalized_type: str, title: str,
    description: str, input_data: dict | None, *, initial_status: str, source: str,
    strategy_id: str | None = None, priority: int = 0, deduplicate_title: bool = True,
) -> tuple[int, str]:
    """Allocate a canonical T-ID after ordinary queue or scoped mission admission."""
    normalized_title = str(title or "").strip()
    normalized_strategy = str(strategy_id or "").strip() or None
    normalized_source = source
    dedupe_statuses = "('pending', 'running')" if normalized_source == "user" else "('pending', 'running', 'paused_manual')"
    existing = None
    if normalized_strategy:
        existing = conn.execute(
            "SELECT id, display_id FROM agent_tasks "
            f"WHERE strategy_id = ? AND type = ? AND status IN {dedupe_statuses} "
            "ORDER BY id DESC LIMIT 1",
            (normalized_strategy, normalized_type),
        ).fetchone()
    elif deduplicate_title:
        existing = conn.execute(
            "SELECT id, display_id FROM agent_tasks "
            "WHERE agent_id = ? "
            "AND type = ? "
            "AND title = ? "
            f"AND status IN {dedupe_statuses} "
            "AND (strategy_id IS NULL OR TRIM(strategy_id) = '') "
            "ORDER BY id DESC LIMIT 1",
            (normalized_agent, normalized_type, normalized_title),
        ).fetchone()
    if existing:
        existing_display_id = str(existing["display_id"] or "").strip()
        if not existing_display_id:
            existing_display_id = format_prefixed_id("T", int(existing["id"]))
        return int(existing["id"]), existing_display_id

    display_id = next_container_id(conn, "T")
    now = _now()
    insert_params = (
        normalized_agent,
        normalized_type,
        normalized_title,
        description,
        json.dumps(input_data or {}),
        normalized_strategy,
        display_id,
        initial_status,
        int(priority or 0),
        normalized_source,
        now,
    )
    before_changes = int(conn.total_changes)
    conn.execute(
        "INSERT OR IGNORE INTO agent_tasks "
        "(agent_id, type, title, description, input_data, strategy_id, display_id, status, assigned_by, priority, source, created_at, audit_log) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'brain', ?, ?, ?, '[]')",
        insert_params,
    )
    inserted = int(conn.total_changes) > before_changes
    if not inserted:
        if normalized_strategy:
            existing = conn.execute(
                "SELECT id, display_id FROM agent_tasks "
                f"WHERE strategy_id = ? AND type = ? AND status IN {dedupe_statuses} "
                "ORDER BY id DESC LIMIT 1",
                (normalized_strategy, normalized_type),
            ).fetchone()
            if existing:
                existing_display_id = str(existing["display_id"] or "").strip()
                if not existing_display_id:
                    existing_display_id = f"T{int(existing['id']):04d}"
                return int(existing["id"]), existing_display_id

        conn.execute(
            "INSERT INTO agent_tasks "
            "(agent_id, type, title, description, input_data, strategy_id, display_id, status, assigned_by, priority, source, created_at, audit_log) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'brain', ?, ?, ?, '[]')",
            insert_params,
        )
    row = conn.execute("SELECT last_insert_rowid() AS task_id").fetchone()
    task_id = int(row["task_id"])
    return task_id, assign_task_display_id(conn, task_id)


def create_pending_task(
    conn: sqlite3.Connection,
    task_type: str,
    payload: dict | None,
    *,
    priority: int = 0,
    source: str = "system",
) -> int:
    from forven.system_mode_policy import initial_queue_status_for_source, normalize_task_source

    details = payload if isinstance(payload, dict) else {}
    if (is_experiment_review(details.get("agent_id"), task_type)
            or is_experiment_review(None, details.get("tools_context"))
            or is_experiment_review(None, details.get("task_type"))):
        raise ValueError("Start experiment reviews through Missions.")
    normalized_source = normalize_task_source(source)
    status = initial_queue_status_for_source(normalized_source)
    cursor = conn.execute(
        "INSERT INTO tasks (type, payload, status, priority, source) VALUES (?, ?, ?, ?, ?)",
        (
            str(task_type or "").strip(),
            json.dumps(payload or {}),
            status,
            int(priority or 0),
            normalized_source,
        ),
    )
    return int(cursor.lastrowid or 0)


def append_task_audit_event(
    conn: sqlite3.Connection,
    task_id: int,
    event_type: str,
    details: dict | None = None,
) -> None:
    """Append a timestamped event to an agent_task's audit_log JSON column.

    H-O1: state transitions (claim, run, succeed, fail, timeout, requeue)
    were previously only reflected in the status column, leaving operators
    with no per-task history for forensic debugging. This helper provides
    a single entry point for writing audit events so callers can't forget
    the JSON shape or timestamp formatting.

    Silently no-ops on invalid task_id so caller sites don't have to wrap
    it; the audit trail is best-effort observability, not correctness.
    """
    if not task_id:
        return
    row = conn.execute(
        "SELECT audit_log FROM agent_tasks WHERE id = ?", (task_id,),
    ).fetchone()
    if not row:
        return
    audit = _parse_json_value(row["audit_log"])
    if not isinstance(audit, list):
        audit = []
    event: dict = {
        "event": str(event_type or "unknown"),
        "timestamp": _now(),
    }
    if isinstance(details, dict):
        for k, v in details.items():
            if k in event:
                continue
            event[str(k)] = v
    audit.append(event)
    conn.execute(
        "UPDATE agent_tasks SET audit_log = ? WHERE id = ?",
        (json.dumps(audit, default=str), task_id),
    )


def handoff_task(
    conn: sqlite3.Connection,
    task_id: int,
    from_agent: str,
    to_agent: str,
    new_description: str | None = None,
    reason: str = "",
):
    """Baton-pass a task container between agents."""
    if is_experiment_review(from_agent) or is_experiment_review(to_agent):
        raise ValueError("Experiment reviewers cannot hand off or accept other work.")
    if agent_task_is_mission(conn, task_id):
        raise ValueError("A directed comparison cannot be handed to another agent.")
    row = conn.execute(
        "SELECT audit_log FROM agent_tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"Task {task_id} not found")

    audit = _parse_json_value(row["audit_log"])
    if not isinstance(audit, list):
        audit = []
    audit.append(
        {
            "event": "handoff",
            "from": from_agent,
            "to": to_agent,
            "reason": reason or "",
            "timestamp": _now(),
        }
    )

    fields = [
        "agent_id = ?",
        "status = 'pending'",
        "audit_log = ?",
        "started_at = NULL",
        "completed_at = NULL",
        "retry_at = NULL",
        "error = NULL",
    ]
    values: list[object] = [to_agent, json.dumps(audit)]
    if new_description:
        fields.append("description = ?")
        values.append(new_description)
    values.append(task_id)
    conn.execute(
        f"UPDATE agent_tasks SET {', '.join(fields)} WHERE id = ?",
        tuple(values),
    )


def get_task_tool_calls(task_display_id: str) -> list[dict]:
    """Return all tool invocation rows for one task container."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM task_audit_log WHERE task_id = ? ORDER BY created_at ASC",
            (task_display_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _extract_strategy_id(task_input: object) -> str | None:
    """Resolve strategy_id from a task input payload."""
    if not isinstance(task_input, dict):
        return None

    strategy_id = task_input.get("strategy_id")
    if strategy_id is None:
        strategy_id = task_input.get("strategy")

    if not isinstance(strategy_id, str):
        return None

    normalized = strategy_id.strip()
    return normalized or None


# _normalize_agent_id_for_lock, _STAGE_TO_OWNER_FOR_LOCK and
# _normalize_stage_for_lock are imported from forven.roster (canonical).


def _task_row_strategy_id(task) -> str | None:
    """The strategy a task row works on: its strategy_id column, else its input payload."""

    def _task_get(key: str):
        if isinstance(task, dict):
            return task.get(key)
        try:
            return task[key]
        except Exception:
            return None

    strategy_id = _extract_strategy_id(task if isinstance(task, dict) else {
        "strategy_id": _task_get("strategy_id"),
        "input_data": _task_get("input_data"),
    })
    if strategy_id:
        return strategy_id
    input_data = _task_get("input_data")
    if isinstance(input_data, str):
        try:
            input_data = json.loads(input_data)
        except json.JSONDecodeError:
            input_data = {}
    return _extract_strategy_id(input_data if isinstance(input_data, dict) else None)


def _claim_ownership_for_task(conn: sqlite3.Connection, agent_id: str, task: sqlite3.Row) -> tuple[str | None, str | None]:
    """Validate that task owner matches strategy container lock.

    Returns:
      ("ok", None) when task can proceed, or (None, error) when it should not claim.
    """
    normalized_agent = _normalize_agent_id_for_lock(agent_id)

    def _task_get(key: str):
        if isinstance(task, dict):
            return task.get(key)
        try:
            return task[key]
        except Exception:
            return None

    task_type = str(_task_get("type") or "").strip().lower()
    if is_experiment_review(normalized_agent, task_type):
        return None, "The Skeptic cannot claim a strategy or an ordinary task."
    strategy_id = _task_row_strategy_id(task)

    # strategy-developer codes containers at any stage; ownership is irrelevant.
    if normalized_agent == "strategy-developer" and task_type in (
        "code_strategy",
        "code_strategy_container",
        "coding_cycle",
        "develop_candidate",
        "generate_strategies",
        "phantom_repair",
    ):
        return strategy_id or "ok", None

    if not strategy_id:
        return "ok", None

    row = conn.execute(
        "SELECT owner, stage, status FROM strategies WHERE id = ?",
        (strategy_id,),
    ).fetchone()
    if not row:
        return None, f"Strategy {strategy_id} not found"

    current_owner = str(row["owner"] or "").strip().lower() or "brain"
    stage_value = row["stage"] or row["status"]
    strategy_stage = _normalize_stage_for_lock(stage_value)
    expected_owner = _STAGE_TO_OWNER_FOR_LOCK.get(strategy_stage)

    if current_owner != normalized_agent and expected_owner == normalized_agent and current_owner == "brain":
        conn.execute(
            "UPDATE strategies SET owner = ? WHERE id = ? "
            "AND (owner IS NULL OR TRIM(owner) = '' OR LOWER(TRIM(owner)) = 'brain')",
            (normalized_agent, strategy_id),
        )
        current_owner = normalized_agent

    if current_owner != normalized_agent and current_owner != "brain":
        return None, (
            f"Ownership mismatch for strategy {strategy_id}: expected {normalized_agent}, "
            f"found {current_owner}"
        )

    return strategy_id, None


def stale_ownership_reason(conn: sqlite3.Connection, agent_id: str, strategy_id: str | None) -> str | None:
    """Why a task is stale because its strategy has moved on to another agent's stage.

    A task queued for one agent can wait while its strategy is promoted (a
    backtest for simulation-agent, then the strategy goes to paper and to
    risk-manager). The owner then matches the strategy's stage, so the mismatch
    is settled, not a mid-promotion blip: the task has nothing left to do and
    is cancelled rather than failed. Returns None when that is not the case.
    """
    if not strategy_id:
        return None
    row = conn.execute(
        "SELECT owner, stage, status FROM strategies WHERE id = ?",
        (strategy_id,),
    ).fetchone()
    if not row:
        return None
    current_owner = str(row["owner"] or "").strip().lower() or "brain"
    strategy_stage = _normalize_stage_for_lock(row["stage"] or row["status"])
    expected_owner = _STAGE_TO_OWNER_FOR_LOCK.get(strategy_stage)
    if not expected_owner or current_owner != expected_owner:
        return None
    if current_owner == _normalize_agent_id_for_lock(agent_id):
        return None
    return (
        f"Skipped: strategy {strategy_id} moved to {strategy_stage} (now handled by "
        f"{current_owner}) before this task ran"
    )


def _coerce_bounded_int(value, default: int, lower: int, upper: int) -> int:
    if value is None:
        return default
    try:
        parsed = int(float(str(value).strip()))
    except Exception:
        parsed = default
    return max(lower, min(upper, parsed))


def _runtime_claim_limit(setting_key: str, default_limit: int) -> int:
    raw = kv_get("forven:settings", {})
    settings = raw if isinstance(raw, dict) else {}
    return _coerce_bounded_int(settings.get(setting_key), default_limit, 1, 20)


# Ownership-mismatch backoff: how many times a task is requeued before it is
# finally failed, and the wait between attempts. Bounds a transient mid-promotion
# mismatch's self-heal window without letting a permanently-mismatched task spin.
_OWNERSHIP_MISMATCH_RETRY_CAP = 5
_OWNERSHIP_MISMATCH_RETRY_MINUTES = 3


def agent_task_claim_limit(limit: int | None = None) -> int:
    if limit is None:
        return _runtime_claim_limit("agent_task_claim_limit", 5)
    return _coerce_bounded_int(limit, 5, 1, 20)


def claim_pending_agent_tasks(
    agent_id: str, limit: int | None = None, *, exclude_ids: tuple[int, ...] = (),
) -> list[dict]:
    """Claim up to `limit` pending tasks for an agent and return them.

    Claimed tasks are immediately marked as `running` so concurrent runners won't
    process the same task twice.
    """
    from forven.research_missions.brain_missions import hold_inactive_assignment
    from forven.system_mode_policy import SYSTEM_SOURCE, USER_SOURCE, is_manual_mode

    limit = agent_task_claim_limit(limit)

    now = datetime.now(timezone.utc).isoformat()
    source_clause = ""
    params: list[object] = [agent_id, now]
    if exclude_ids:
        source_clause = f"AND id NOT IN ({','.join('?' for _ in exclude_ids)}) "
        params.extend(exclude_ids)
    # HARDEN-DATA-OPS (nonatomic-task-claim): BEGIN IMMEDIATE, not get_db().
    # The SELECT-then-UPDATE-by-id below is a read-then-write state transition;
    # on a plain deferred txn two runners could both read the same pending row
    # and both mark it running — the agent task then EXECUTES TWICE (duplicated
    # LLM spend, duplicated tool side effects on live containers). The
    # compare-and-set guard on the UPDATE is the second belt (see below).
    with get_db_immediate() as conn, kv_read_scope(connection=conn):
        # A worker can be disabled between the fleet query and this claim.
        if not agent_enabled(conn, agent_id) or agent_is_retired(conn, agent_id):
            return []
        if is_manual_mode():
            source_clause += "AND COALESCE(source, ?) = ? "
            params.extend([SYSTEM_SOURCE, USER_SOURCE])
        if agent_id.strip().lower() == "execution-trader":
            # A custom developer may have inherited the slug, never old orders.
            source_clause += " AND LOWER(TRIM(type)) <> 'execution' "
        # A prefix of held approvals can remain pending indefinitely. Limit
        # successful claims, not the search for an eligible task. Snapshot
        # small identifiers before changing rows in this writer transaction.
        candidates = conn.execute(
            "SELECT id,display_id,started_at FROM agent_tasks WHERE agent_id = ? AND status = 'pending' AND dismissed_at IS NULL "
            "AND (retry_at IS NULL OR julianday(retry_at) <= julianday(?)) "
            f"AND NOT {MISSION_TASK_SQL} "
            "AND NOT EXISTS (SELECT 1 FROM research_attempts WHERE task_id=agent_tasks.id) "
            f"{source_clause}"
            # Once ready work has waited 30 minutes, serve it oldest-first
            # within its source class. A stream of new priority-4 generation
            # tasks must not starve priority-1 research indefinitely. Explicit
            # user work still precedes autonomous work; retry delays still apply.
            "ORDER BY (COALESCE(source,'system')='user') DESC, "
            "CASE WHEN datetime(created_at) <= datetime('now','-30 minutes') THEN 0 ELSE 1 END, "
            "CASE WHEN datetime(created_at) <= datetime('now','-30 minutes') THEN datetime(created_at) END, "
            "priority DESC, datetime(created_at), id",
            tuple(params),
        ).fetchall()

        ids: list[str] = []
        claimed_rows: list[dict] = []
        for candidate in candidates:
            if _hold_interrupted_call(conn, candidate, now):
                continue
            if task_approval_blocks_resume(conn, int(candidate["id"]), candidate["display_id"]):
                continue
            row = conn.execute(
                "SELECT * FROM agent_tasks WHERE id=? AND status='pending'", (candidate["id"],),
            ).fetchone()
            if row is None or hold_inactive_assignment(conn, row):
                continue
            _, error = _claim_ownership_for_task(conn, agent_id, row)
            if error:
                task_id = str(row["id"])
                stale_reason = stale_ownership_reason(conn, agent_id, _task_row_strategy_id(row))
                if stale_reason:
                    conn.execute(
                        "UPDATE agent_tasks SET status='cancelled', error=?, completed_at=? WHERE id=?",
                        (stale_reason, now, task_id),
                    )
                    continue
                # An ownership mismatch can be TRANSIENT — a strategy briefly mid-
                # promotion whose owner is momentarily out of sync with the task's
                # agent. Requeue with a short backoff up to a cap so it self-heals,
                # rather than permanently dead-lettering it on the first miss; only
                # fail after the cap. (Structural cases — e.g. a system-owned
                # reference/prebuilt container — are excluded upstream from ever
                # being assigned a pipeline task.)
                retry_count = task_retry_count(row["retry_count"], _OWNERSHIP_MISMATCH_RETRY_CAP)
                if retry_count < _OWNERSHIP_MISMATCH_RETRY_CAP:
                    retry_at = (
                        datetime.now(timezone.utc)
                        + timedelta(minutes=_OWNERSHIP_MISMATCH_RETRY_MINUTES)
                    ).isoformat()
                    conn.execute(
                        "UPDATE agent_tasks SET status='pending', retry_count=?, retry_at=?, error=? WHERE id=?",
                        (retry_count + 1, retry_at, error, task_id),
                    )
                else:
                    # Cap reached — fail so it doesn't block the queue indefinitely.
                    conn.execute(
                        "UPDATE agent_tasks SET status='failed', error=?, completed_at=? WHERE id=?",
                        (error, now, task_id),
                    )
                continue
            ids.append(str(row["id"]))
            claimed_rows.append({**dict(row), "status": "running", "started_at": now, "_queue_claim": now})
            if len(ids) >= limit:
                break

        if not ids:
            return []

        placeholders = ",".join("?" for _ in ids)
        # Compare-and-set: only rows STILL pending are ours. Under BEGIN
        # IMMEDIATE this always claims all of them; the guard is what keeps a
        # future caller that forgets the immediate txn from double-claiming.
        cursor = conn.execute(
            f"UPDATE agent_tasks SET status='running', started_at=?, error=NULL "
            f"WHERE id IN ({placeholders}) AND status='pending'",
            (now, *ids),
        )
        if cursor.rowcount == len(ids):
            return claimed_rows[:len(ids)]
        won = _rows_we_actually_claimed(conn, "agent_tasks", ids, "started_at", now)
        return [row for row in claimed_rows[:len(ids)] if str(row["id"]) in won]


def _rows_we_actually_claimed(
    conn: sqlite3.Connection, table: str, ids: list[str], stamp_column: str, stamp: str
) -> set[str]:
    """Ids from ``ids`` that THIS claim transitioned to running (HARDEN-DATA-OPS).

    Only reached when the compare-and-set UPDATE moved fewer rows than we
    selected — i.e. someone else claimed one out from under us. ``table`` and
    ``stamp_column`` are module-internal literals, never caller input.
    """
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT id FROM {table} WHERE id IN ({placeholders}) "  # noqa: S608 — literals only
        f"AND status='running' AND {stamp_column}=?",
        (*ids, stamp),
    ).fetchall()
    return {str(row["id"]) for row in rows}


def brain_task_claim_limit(limit: int | None = None) -> int:
    if limit is None:
        return _runtime_claim_limit("brain_task_claim_limit", 6)
    return _coerce_bounded_int(limit, 6, 1, 20)


def claim_pending_tasks(
    task_type: str, limit: int | None = None, priority: bool = True, *, exclude_ids: tuple[int, ...] = (),
) -> list[dict]:
    """Claim pending tasks of a specific type and mark them as running."""
    from forven.system_mode_policy import SYSTEM_SOURCE, USER_SOURCE, is_manual_mode

    limit = brain_task_claim_limit(limit)
    now = datetime.now(timezone.utc).isoformat()
    order = "ORDER BY (COALESCE(source,'system')='user') DESC, " + ("priority DESC, " if priority else "") + "created_at, id"
    source_clause = ""
    params: list[object] = [task_type, now]
    if exclude_ids:
        source_clause = f"AND id NOT IN ({','.join('?' for _ in exclude_ids)}) "
        params.extend(exclude_ids)
    # HARDEN-DATA-OPS (nonatomic-task-claim): same race as the agent queue above —
    # a brain_invoke row read as pending by two runners was executed twice (two
    # LLM calls, two sets of tool side effects). BEGIN IMMEDIATE + compare-and-set.
    with get_db_immediate() as conn, kv_read_scope(connection=conn):
        if task_type == "brain_invoke" and not agent_enabled(conn, "brain"):
            return []
        if is_manual_mode():
            source_clause += "AND COALESCE(source, ?) = ? "
            params.extend([SYSTEM_SOURCE, USER_SOURCE])
        params.append(limit)
        rows = conn.execute(
            f"SELECT * FROM tasks WHERE type = ? AND status = 'pending' AND dismissed_at IS NULL "
            f"AND (retry_at IS NULL OR julianday(retry_at) <= julianday(?)) {source_clause}{order} LIMIT ?",
            tuple(params),
        ).fetchall()

        if task_type == "brain_invoke":
            rows = [r for r in rows if not _hold_brain_call(conn, int(r["id"]))]
        ids = [str(r["id"]) for r in rows]
        if not ids:
            return []

        placeholders = ",".join("?" for _ in ids)
        cursor = conn.execute(
            f"UPDATE tasks SET status='running', claimed_at=?, error=NULL "
            f"WHERE id IN ({placeholders}) AND status='pending'",
            (now, *ids),
        )
        if cursor.rowcount != len(ids):
            won = _rows_we_actually_claimed(conn, "tasks", ids, "claimed_at", now)
            rows = [r for r in rows if str(r["id"]) in won]
        return [dict(r, status="running", claimed_at=now) for r in rows]


def recover_stale_running_tasks(
    stale_minutes: int = 10,
    fail_agents: tuple[str, ...] = STALE_RECOVERY_FAIL_AGENTS,
) -> dict[str, int]:
    """Move long-stale running tasks back into a recoverable state.

    Args:
        stale_minutes: Minutes-old running tasks to recover.
        fail_agents: Agent IDs that should be marked failed when stale instead of
            automatically retried (to avoid duplicate side effects on live actions).
    """
    from forven.task_timeouts import AGENT_TASK_PROGRESS_KV_PREFIX

    if stale_minutes <= 0:
        return {"agent_requeued": 0, "agent_failed": 0, "brain_requeued": 0}

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)
    cutoff_iso = cutoff.isoformat()
    recovered = {"agent_requeued": 0, "agent_failed": 0, "brain_requeued": 0}
    note = f"Recovered after stale running task timeout ({stale_minutes}m)"

    def _compose_recovery_error(raw_error: str | None) -> str:
        value = (str(raw_error).strip() if raw_error else "")
        if value:
            return f"{note}; prior_error={value[:140]}"
        return note

    # Stale recovery runs immediately after the progress-aware reaper. Never
    # reclaim a working model turn that just passed that check. Compare SQLite
    # UTC timestamps and ISO timestamps by instant, including on old profiles.
    stale_start = "(started_at IS NULL OR julianday(started_at) < julianday(?))"
    # The worker owns bounded retries. Only legacy transient failures without
    # a terminal retry decision are eligible for the fallback sweep.
    retryable = """
        status='failed' AND dismissed_at IS NULL AND error IS NOT NULL
        AND instr(lower(error), 'retries exhausted')=0
        AND (completed_at IS NULL OR julianday(completed_at) < julianday(?))
        AND (created_at IS NULL OR julianday(created_at) < julianday(?))
    """
    with get_db_immediate() as conn:
        stale_agent_rows = conn.execute(
            "SELECT id, agent_id, type, started_at FROM agent_tasks WHERE status='running' "
            f"AND {stale_start} "
            "AND NOT EXISTS (SELECT 1 FROM kv WHERE key=? || agent_tasks.id "
            "AND julianday(updated_at) >= julianday(?))",
            (cutoff_iso, AGENT_TASK_PROGRESS_KV_PREFIX, cutoff_iso),
        ).fetchall()

        retry_ids: list[str] = []
        fail_ids: list[str] = []
        for row in stale_agent_rows:
            if agent_task_is_mission(conn, row["id"]):
                continue
            if agent_task_is_retired(conn, row["agent_id"], row["type"]):
                recovered["agent_failed"] += _fail_retired_task(conn, row, note, _now())
                continue
            if _hold_interrupted_call(conn, row, _now()):
                recovered["agent_blocked"] = recovered.get("agent_blocked", 0) + 1
                continue
            # The old Hub permitted a custom developer to use the same ID.
            # Only its ordinary read-mostly work gets the normal retry policy.
            custom_research = (
                row["agent_id"] == "execution-trader"
                and str(row["type"]).strip().lower() in _IDEMPOTENT_RESUMABLE_TASK_TYPES
            )
            if row["agent_id"] in fail_agents and not custom_research:
                fail_ids.append(str(row["id"]))
            else:
                retry_ids.append(str(row["id"]))

        if retry_ids:
            placeholders = ",".join("?" for _ in retry_ids)
            recovered["agent_requeued"] = conn.execute(
                f"UPDATE agent_tasks SET status='pending', error=?, retry_at=?, started_at=NULL WHERE id IN ({placeholders}) "
                f"AND status='running' AND {stale_start}",
                (note, _next_retry_at(datetime.now(timezone.utc), note), *retry_ids, cutoff_iso),
            ).rowcount

        if fail_ids:
            placeholders = ",".join("?" for _ in fail_ids)
            recovered["agent_failed"] += conn.execute(
                f"UPDATE agent_tasks SET status='failed', error=?, completed_at=? WHERE id IN ({placeholders}) "
                f"AND status='running' AND {stale_start}",
                (note, datetime.now(timezone.utc).isoformat(), *fail_ids, cutoff_iso),
            ).rowcount

        active_agent_keys = {
            (str(row["strategy_id"]).strip(), str(row["type"]).strip())
            for row in conn.execute(
                "SELECT strategy_id, type FROM agent_tasks "
                "WHERE status IN ('pending', 'running') "
                "AND strategy_id IS NOT NULL AND TRIM(strategy_id) <> ''",
            ).fetchall()
        }
        failed_agent_rows = conn.execute(
            "SELECT id, agent_id, error, completed_at, created_at, strategy_id, type, "
            "CASE WHEN json_valid(input_data) THEN json_extract(input_data,'$.brain_mission_id') END AS brain_mission "
            "FROM agent_tasks "
            f"WHERE {retryable} ORDER BY id DESC",
            (cutoff_iso, cutoff_iso),
        ).fetchall()
        for row in failed_agent_rows:
            if not (_is_likely_rate_limit_error(row["error"]) or _is_likely_transient_provider_error(row["error"])):
                continue
            if agent_task_is_mission(conn, row["id"]):
                continue
            if agent_task_is_retired(conn, row["agent_id"], row["type"]):
                continue
            # A specialist may have failed before the operator cancelled its
            # mission. Retain that failure, without starting a new paid turn.
            if row["brain_mission"] is not None and (
                not _table_exists(conn, "brain_research_missions") or not conn.execute(
                    "SELECT 1 FROM brain_research_missions WHERE id=? AND task_id=? AND state='active'",
                    (row["brain_mission"], row["id"]),
                ).fetchone()
            ):
                continue
            strategy_id = str(row["strategy_id"] or "").strip()
            task_type = str(row["type"] or "").strip()
            active_key = (strategy_id, task_type) if strategy_id and task_type else None
            if active_key is not None and active_key in active_agent_keys:
                continue
            preserve_legacy_charge(conn, int(row["id"]))
            changed = conn.execute(
                "UPDATE agent_tasks SET status='pending', error=?, retry_at=?, started_at=NULL, completed_at=NULL "
                "WHERE id=? AND status='failed' AND error IS ? AND completed_at IS ?",
                (
                    _compose_recovery_error(row["error"]),
                    _next_retry_at(datetime.now(timezone.utc), row["error"]),
                    str(row["id"]), row["error"], row["completed_at"],
                ),
            ).rowcount
            if not changed:
                continue
            recovered["agent_requeued"] += 1
            if active_key is not None:
                active_agent_keys.add(active_key)

        failed_brain_rows = conn.execute(
            "SELECT id, error, completed_at, created_at FROM tasks "
            f"WHERE type='brain_invoke' AND {retryable}",
            (cutoff_iso, cutoff_iso),
        ).fetchall()
        for row in failed_brain_rows:
            if not (_is_likely_rate_limit_error(row["error"]) or _is_likely_transient_provider_error(row["error"])):
                continue
            if _hold_brain_call(conn, int(row["id"])):
                recovered["brain_blocked"] = recovered.get("brain_blocked", 0) + 1
                continue
            conn.execute(
                "UPDATE tasks SET status='pending', claimed_at=NULL, completed_at=NULL, retry_at=?, error=? WHERE id=?",
                (
                    _next_retry_at(datetime.now(timezone.utc), row["error"]),
                    _compose_recovery_error(row["error"]),
                    str(row["id"]),
                ),
            )
            recovered["brain_requeued"] += 1
        # Brain tool rounds checkpoint in the same claim before and after a
        # call. Keep that original claim while its checkpoint is advancing.
        stale_brain_rows = conn.execute(
            "SELECT id FROM tasks WHERE type='brain_invoke' AND status='running' "
            "AND (claimed_at IS NULL OR julianday(claimed_at) < julianday(?)) "
            "AND NOT EXISTS (SELECT 1 FROM kv WHERE key='brain_checkpoint:' || tasks.id "
            "AND julianday(updated_at) >= julianday(?))",
            (cutoff_iso, cutoff_iso),
        ).fetchall()

        brain_ids = [str(r["id"]) for r in stale_brain_rows if not _hold_brain_call(conn, int(r["id"]))]
        if len(brain_ids) < len(stale_brain_rows):
            recovered["brain_blocked"] = recovered.get("brain_blocked", 0) + len(stale_brain_rows) - len(brain_ids)
        if brain_ids:
            placeholders = ",".join("?" for _ in brain_ids)
            conn.execute(
                f"UPDATE tasks SET status='pending', claimed_at=NULL, retry_at=?, error=? WHERE id IN ({placeholders})",
                (_next_retry_at(datetime.now(timezone.utc), note), note, *brain_ids),
            )
            recovered["brain_requeued"] += len(brain_ids)

    return recovered


def reap_long_running_agent_tasks(timeout_minutes: int = 30) -> int:
    """Mark long-running agent tasks as failed so they do not stick forever.

    P1-5: Explicit cancellation with final state writeback to prevent orphaned runs.
    """
    if timeout_minutes <= 0:
        return 0

    now_iso = _now()
    now_dt = datetime.now(timezone.utc)

    from forven.task_timeouts import (
        AGENT_TASK_PROGRESS_KV_PREFIX,
        REAPER_GRACE_MINUTES,
        resolve_agent_task_max_seconds,
        resolve_agent_task_timeout_seconds,
    )

    raw_settings = kv_get("forven:settings", {})
    settings = raw_settings if isinstance(raw_settings, dict) else {}

    def _task_timeout_minutes(task_type: object) -> int:
        timeout_seconds = resolve_agent_task_timeout_seconds(str(task_type or ""), settings=settings)
        task_minutes = max(1, ((int(timeout_seconds) + 59) // 60) + max(0, int(REAPER_GRACE_MINUTES)))
        return min(task_minutes, int(timeout_minutes))

    def _task_ceiling_minutes(task_type: object) -> int:
        ceiling_seconds = resolve_agent_task_max_seconds(str(task_type or ""), settings=settings)
        return max(1, ((int(ceiling_seconds) + 59) // 60) + max(0, int(REAPER_GRACE_MINUTES)))

    def _parse_task_ts(value: object) -> datetime | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw)
        except Exception:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    with get_db() as conn:
        running_rows = conn.execute(
            "SELECT id, agent_id, type, title, started_at, created_at FROM agent_tasks "
            f"WHERE status='running' AND NOT {MISSION_TASK_SQL} "
            "AND NOT EXISTS (SELECT 1 FROM research_attempts WHERE task_id=agent_tasks.id)",
        ).fetchall()

        # A run's timeout is how long it may go WITHOUT PROGRESS: the runner
        # stamps a progress heartbeat while it works, so a slow (e.g. local)
        # model that is still working is not reaped. Every run is still reaped
        # past its total safety ceiling.
        progress_at: dict[str, datetime] = {}
        if running_rows:
            keys = [f"{AGENT_TASK_PROGRESS_KV_PREFIX}{int(r['id'])}" for r in running_rows]
            marks = ",".join("?" for _ in keys)
            for kv_row in conn.execute(
                f"SELECT key, updated_at FROM kv WHERE key IN ({marks})", keys
            ).fetchall():
                stamped = _parse_task_ts(kv_row["updated_at"])
                if stamped is not None:
                    progress_at[str(kv_row["key"])] = stamped

        orphaned_rows: list[tuple[sqlite3.Row, int, bool]] = []
        for row in running_rows:
            started_at = _parse_task_ts(row["started_at"]) or _parse_task_ts(row["created_at"])
            if started_at is None:
                continue
            last_activity = max(
                started_at,
                progress_at.get(f"{AGENT_TASK_PROGRESS_KV_PREFIX}{int(row['id'])}", started_at),
            )
            effective_timeout_minutes = _task_timeout_minutes(row["type"])
            ceiling_minutes = _task_ceiling_minutes(row["type"])
            past_ceiling = started_at < now_dt - timedelta(minutes=ceiling_minutes)
            if last_activity < now_dt - timedelta(minutes=effective_timeout_minutes):
                orphaned_rows.append((row, effective_timeout_minutes, past_ceiling))
            elif past_ceiling:
                orphaned_rows.append((row, ceiling_minutes, True))

        if not orphaned_rows:
            return 0

        reaped = 0
        for row, effective_timeout_minutes, past_ceiling in orphaned_rows:
            note = f"Timed out after {effective_timeout_minutes} minutes (reaper cancellation)"
            if agent_task_is_retired(conn, row["agent_id"], row["type"]):
                reaped += _fail_retired_task(conn, row, note, now_iso)
                continue
            # The sweep uses a deferred transaction. A worker may have made
            # progress, or a new claim taken over, before our first write.
            cursor = conn.execute(
                "UPDATE agent_tasks "
                "SET status='failed', error=?, completed_at=?, retry_at=NULL "
                "WHERE id=? AND status='running' AND started_at IS ? "
                "AND (? OR NOT EXISTS (SELECT 1 FROM kv WHERE key=? AND julianday(updated_at) >= julianday(?)))",
                (note, now_iso, row["id"], row["started_at"], past_ceiling,
                 f"{AGENT_TASK_PROGRESS_KV_PREFIX}{row['id']}",
                 (now_dt - timedelta(minutes=effective_timeout_minutes)).isoformat()),
            )
            if int(cursor.rowcount or 0) <= 0:
                continue
            reaped += 1

            try:
                log_activity(
                    "warning", "scheduler-reaper",
                    f"Reaped orphaned task: {row['title'] or row['type'] or row['id']}",
                    {
                        "task_id": row["id"],
                        "agent_id": row["agent_id"],
                        "type": row["type"],
                        "started_at": row["started_at"],
                        "timeout_minutes": effective_timeout_minutes,
                    },
                    conn=conn,
                )
            except Exception:
                pass

        return reaped


def get_agents(enabled_only: bool = False) -> list[dict]:
    """Get all agents."""
    with get_db() as conn:
        if enabled_only:
            rows = conn.execute("SELECT * FROM agents WHERE enabled = 1").fetchall()
        else:
            rows = conn.execute("SELECT * FROM agents").fetchall()
        
        agents = []
        for r in rows:
            agent = dict(r)
            agent["visibility"] = normalize_agent_visibility(agent.get("visibility"))
            agent["has_discord_token"] = bool(agent.get("discord_token"))
            agent.pop("discord_token", None)
            agents.append(agent)
        return agents


def table_counts() -> dict[str, int]:
    """Get row counts for all tables."""
    tables = ["trades", "strategies", "tasks", "scheduler_jobs", "activity_log",
              "portfolio_positions", "kv", "agents", "trade_slippage_audit",
    "strategy_decay_audit", "strategy_events", "agent_tasks", "approvals",
    "container_counters", "task_audit_log", "archived_strategies", "backtest_runs",
    "backtest_results", "backtest_result_trash", "gauntlet_workflows", "gauntlet_steps",
    "gauntlet_artifacts", "gauntlet_events"]
    counts = {}
    with get_db() as conn:
        for t in tables:
            row = conn.execute(f"SELECT COUNT(*) as cnt FROM {t}").fetchone()
            counts[t] = row["cnt"]
    return counts


def append_strategy_event(
    strategy_id: str,
    from_state: str | None,
    to_state: str,
    actor: str | None,
    reason: str | None = None,
    owner_from: str | None = None,
    owner_to: str | None = None,
    idempotency_key: str | None = None,
    details: object | None = None,
    _lifecycle_authorized: bool = False,
) -> int | None:
    """Append a lifecycle event for a strategy and return event id when created.

    ``_lifecycle_authorized`` is an INTERNAL flag set only by the canonical,
    approval-gated ``brain.transition_stage`` path. A stage CHANGE (``from`` !=
    ``to``) recorded WITHOUT it is an out-of-band write (e.g. an autonomous agent
    flipping a strategy out of ``live_graduated`` without operator approval — see
    the S01601 post-mortem, 2026-06-28). Such writes are refused and surfaced as a
    security alert rather than silently forging a transition. (All legitimate
    callers either go through ``transition_stage`` or record SAME-stage annotation
    events where ``from == to``, so this never blocks a real flow.)
    """
    normalized_id = str(strategy_id).strip()
    if not normalized_id or not to_state:
        return None

    normalized_from = str(from_state or "").strip() or None
    normalized_to = str(to_state).strip()
    normalized_actor = str(actor or "").strip() or None
    normalized_reason_preview = str(reason).strip() if reason is not None else None

    # SECURITY tripwire: reject out-of-band stage changes (see docstring).
    if normalized_from and normalized_to and normalized_from != normalized_to and not _lifecycle_authorized:
        log.error(
            "BLOCKED out-of-band stage-change event for %s: %s -> %s by actor=%r "
            "(not routed through the approval-gated transition_stage)",
            normalized_id, normalized_from, normalized_to, normalized_actor,
        )
        try:
            log_activity(
                "error",
                "security",
                f"BLOCKED out-of-band stage change for {normalized_id}: "
                f"{normalized_from} -> {normalized_to} by {normalized_actor or 'unknown'} "
                f"— not routed through the operator-approval lifecycle.",
                {
                    "strategy_id": normalized_id,
                    "from_state": normalized_from,
                    "to_state": normalized_to,
                    "actor": normalized_actor,
                    "attempted_reason": normalized_reason_preview,
                    "blocked": "out_of_band_stage_change",
                },
            )
        except Exception:
            pass
        return None
    normalized_owner_from = str(owner_from or "").strip() or None
    normalized_owner_to = str(owner_to or "").strip() or None
    normalized_reason = str(reason).strip() if reason is not None else None
    details_json = _serialize_json_value(details)
    key = str(idempotency_key).strip() if idempotency_key else None
    now = _now()
    created_id = None

    with get_db() as conn:
        if key:
            existing = conn.execute(
                "SELECT id FROM strategy_events WHERE idempotency_key = ? LIMIT 1",
                (key,),
            ).fetchone()
            if existing:
                return None

        conn.execute(
            """INSERT INTO strategy_events
            (strategy_id, from_state, to_state, actor, reason, owner_from, owner_to, idempotency_key, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                normalized_id,
                normalized_from,
                normalized_to,
                normalized_actor,
                normalized_reason,
                normalized_owner_from,
                normalized_owner_to,
                key,
                details_json,
                now,
            ),
        )
        row = conn.execute("SELECT last_insert_rowid() as event_id").fetchone()
        created_id = int(row["event_id"]) if row and row["event_id"] is not None else None

    return created_id


def get_strategy_events(strategy_id: str, limit: int = 200) -> list[dict]:
    """Return timeline events for a single strategy, oldest first."""
    normalized_id = str(strategy_id).strip()
    if not normalized_id:
        return []

    normalized_limit = max(int(limit), 1)
    with get_db() as conn:
        rows = conn.execute(
            """SELECT * FROM strategy_events
               WHERE strategy_id = ?
            ORDER BY created_at ASC
               LIMIT ?""",
            (normalized_id, normalized_limit),
        ).fetchall()
        return [dict(r) for r in rows]


def get_recent_strategy_events(limit: int = 100) -> list[dict]:
    """Return recent events from all strategy containers."""
    normalized_limit = max(int(limit), 1)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM strategy_events ORDER BY created_at DESC LIMIT ?",
            (normalized_limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def _record_strategy_recovery_event(
    conn: sqlite3.Connection,
    strategy_id: str,
    event_type: str,
    event_status: str,
    details: dict | None = None,
) -> None:
    normalized_id = str(strategy_id or "").strip()
    normalized_type = str(event_type or "").strip()
    normalized_status = str(event_status or "").strip()
    if not normalized_id or not normalized_type or not normalized_status:
        return
    conn.execute(
        """
        INSERT INTO strategy_recovery_events
            (strategy_id, event_type, event_status, details_json, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            normalized_id,
            normalized_type,
            normalized_status,
            json.dumps(details or {}, separators=(",", ":"), default=str),
            _now(),
        ),
    )


def _normalize_phantom_recovery_status(
    value: str | None,
    *,
    allowed_statuses: set[str] | frozenset[str] = _PHANTOM_RECOVERY_STATUSES,
) -> str | None:
    normalized = str(value or "").strip().lower()
    if normalized not in allowed_statuses:
        return None
    return normalized


def _strategy_exists(conn: sqlite3.Connection, strategy_id: str) -> bool:
    normalized_id = str(strategy_id or "").strip()
    if not normalized_id:
        return False
    row = conn.execute(
        "SELECT 1 FROM strategies WHERE id = ? LIMIT 1",
        (normalized_id,),
    ).fetchone()
    return row is not None


def begin_phantom_recovery(
    strategy_id: str,
    *,
    trigger: str,
    next_status: str,
    require_live_phantom_eligibility: bool = False,
    stale_replay_started_before: str | None = None,
) -> bool:
    normalized_id = str(strategy_id or "").strip()
    normalized_trigger = str(trigger or "").strip()
    normalized_status = _normalize_phantom_recovery_status(
        next_status,
        allowed_statuses=_PHANTOM_RECOVERY_CLAIM_STATUSES,
    )
    if not normalized_id or not normalized_trigger or not normalized_status:
        return False

    now = _now()
    eligible_strategy_exists_sql = """
          AND EXISTS (
                SELECT 1
                FROM strategies s
                WHERE s.id = ?
    """
    eligible_strategy_exists_params: list[object] = [normalized_id]
    if require_live_phantom_eligibility:
        eligible_strategy_exists_sql += f"""
                  AND LOWER(
                        COALESCE(
                            NULLIF(TRIM(COALESCE(s.stage, '')), ''),
                            NULLIF(TRIM(COALESCE(s.status, '')), ''),
                            ''
                        )
                  ) IN ({", ".join("?" for _ in _PHANTOM_RECOVERY_INLINE_ELIGIBLE_STAGES)})
        """
        eligible_strategy_exists_params.extend(sorted(_PHANTOM_RECOVERY_INLINE_ELIGIBLE_STAGES))
    eligible_strategy_exists_sql += """
          )
    """
    canonical_backtest_absent_sql = ""
    canonical_backtest_absent_params: list[object] = []
    if require_live_phantom_eligibility:
        canonical_backtest_absent_sql = """
          AND NOT EXISTS (
                SELECT 1
                FROM backtest_results br
                WHERE br.strategy_id = ?
                  AND LOWER(TRIM(COALESCE(br.result_type, 'backtest'))) = 'backtest'
                  AND (br.deleted_at IS NULL OR TRIM(COALESCE(br.deleted_at, '')) = '')
                  AND NOT EXISTS (
                      SELECT 1
                      FROM backtest_result_trash bt
                      WHERE bt.result_id = br.result_id
                  )
                  AND NOT (
                      TRIM(COALESCE(br.result_id, '')) GLOB 'B*'
                      AND LENGTH(TRIM(COALESCE(br.result_id, ''))) > 1
                      AND SUBSTR(TRIM(COALESCE(br.result_id, '')), 2) NOT GLOB '*[^0-9]*'
                      AND TRIM(COALESCE(br.start_date, '')) = ''
                      AND TRIM(COALESCE(br.end_date, '')) = ''
                      AND CASE
                            WHEN TRIM(COALESCE(br.config_json, '')) = '' THEN 1
                            WHEN json_valid(br.config_json) = 0 THEN 1
                            WHEN json_type(br.config_json) <> 'object' THEN 1
                            WHEN EXISTS (SELECT 1 FROM json_each(br.config_json)) THEN 0
                            ELSE 1
                          END = 1
                  )
          )
        """
        canonical_backtest_absent_params.append(normalized_id)

    # H-D4: IMMEDIATE txn serializes concurrent begin_phantom_recovery
    # callers for the same strategy so the read-then-conditional-write
    # sequence can't interleave. _ensure_strategy_recovery_tables is not
    # called here because (a) init_db creates the tables, and (b)
    # executescript commits the open txn, breaking our IMMEDIATE lock.
    with get_db_immediate() as conn:
        conn.execute(
            f"""
            UPDATE strategy_recovery_state
            SET recovery_kind = 'phantom_backtest',
                status = ?,
                attempt_count = attempt_count + 1,
                replay_count = replay_count + CASE WHEN ? = 'replay_running' THEN 1 ELSE 0 END,
                last_detected_at = ?,
                last_started_at = ?,
                last_finished_at = NULL,
                last_error = NULL,
                active_task_id = NULL,
                active_agent_task_id = NULL,
                cooldown_until = NULL,
                healed_result_id = NULL,
                updated_at = ?
            WHERE strategy_id = ?
              AND (
                    status NOT IN ({", ".join("?" for _ in (_PHANTOM_RECOVERY_CLAIM_STATUSES | _PHANTOM_RECOVERY_TERMINAL_STATUSES))})
                    OR (
                        ? IS NOT NULL
                        AND status = 'replay_running'
                        AND COALESCE(
                            julianday(last_started_at),
                            julianday(updated_at),
                            julianday(last_detected_at)
                        ) <= julianday(?)
                    )
              )
              {eligible_strategy_exists_sql}
              {canonical_backtest_absent_sql}
            """,
            (
                normalized_status,
                normalized_status,
                now,
                now,
                now,
                normalized_id,
                *sorted(_PHANTOM_RECOVERY_CLAIM_STATUSES | _PHANTOM_RECOVERY_TERMINAL_STATUSES),
                stale_replay_started_before,
                stale_replay_started_before,
                *eligible_strategy_exists_params,
                *canonical_backtest_absent_params,
            ),
        )
        changes = conn.execute("SELECT changes() AS changes").fetchone()
        if int(changes["changes"] or 0) == 1:
            _record_strategy_recovery_event(
                conn,
                normalized_id,
                "detected",
                normalized_status,
                {"trigger": normalized_trigger},
            )
            return True

        conn.execute(
            f"""
            INSERT INTO strategy_recovery_state (
                strategy_id, recovery_kind, status, attempt_count, replay_count,
                last_detected_at, last_started_at, updated_at
            )
            SELECT ?, 'phantom_backtest', ?, 1, CASE WHEN ? = 'replay_running' THEN 1 ELSE 0 END, ?, ?, ?
            WHERE 1 = 1
              {eligible_strategy_exists_sql}
              {canonical_backtest_absent_sql}
              AND NOT EXISTS (
                  SELECT 1 FROM strategy_recovery_state WHERE strategy_id = ?
              )
            """,
            (
                normalized_id,
                normalized_status,
                normalized_status,
                now,
                now,
                now,
                *eligible_strategy_exists_params,
                *canonical_backtest_absent_params,
                normalized_id,
            ),
        )
        changes = conn.execute("SELECT changes() AS changes").fetchone()
        if int(changes["changes"] or 0) != 1:
            return False
        _record_strategy_recovery_event(
            conn,
            normalized_id,
            "detected",
            normalized_status,
            {"trigger": normalized_trigger},
        )
        return True


def get_phantom_recovery_state(strategy_id: str) -> dict:
    normalized_id = str(strategy_id or "").strip()
    if not normalized_id:
        return {}
    with get_db() as conn:
        _ensure_strategy_recovery_tables(conn)
        row = conn.execute(
            "SELECT * FROM strategy_recovery_state WHERE strategy_id = ?",
            (normalized_id,),
        ).fetchone()
        return dict(row) if row else {}


def get_phantom_recovery_states(strategy_ids: list[str]) -> dict[str, dict]:
    """Batch variant of get_phantom_recovery_state — one query per chunk of 500 ids.

    Why: read_strategies used to call the single-id version 2×N times per page load,
    which became the bottleneck once the graveyard grew past a few hundred rows.
    """
    normalized_ids = [sid for sid in (str(s or "").strip() for s in strategy_ids) if sid]
    if not normalized_ids:
        return {}
    result: dict[str, dict] = {}
    with get_db() as conn:
        _ensure_strategy_recovery_tables(conn)
        chunk_size = 500
        for index in range(0, len(normalized_ids), chunk_size):
            chunk = normalized_ids[index:index + chunk_size]
            placeholders = ",".join(["?"] * len(chunk))
            rows = conn.execute(
                f"SELECT * FROM strategy_recovery_state WHERE strategy_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                sid = str(row["strategy_id"] or "").strip()
                if sid:
                    result[sid] = dict(row)
    return result


def mark_phantom_recovery_healed(strategy_id: str, *, result_id: str) -> bool:
    normalized_id = str(strategy_id or "").strip()
    normalized_result_id = str(result_id or "").strip()
    if not normalized_id or not normalized_result_id:
        return False

    now = _now()
    # H-D4: IMMEDIATE txn prevents a concurrent begin_phantom_recovery from
    # racing the healed-transition read+update path. Table creation is
    # handled by init_db; executescript here would break our IMMEDIATE txn.
    with get_db_immediate() as conn:
        if not _strategy_exists(conn, normalized_id):
            return False
        conn.execute(
            """
            UPDATE strategy_recovery_state
            SET status = 'healed',
                healed_result_id = ?,
                last_finished_at = ?,
                last_error = NULL,
                active_task_id = NULL,
                active_agent_task_id = NULL,
                cooldown_until = NULL,
                updated_at = ?
            WHERE strategy_id = ?
              AND status IN (?, ?, ?, ?)
              AND EXISTS (
                  SELECT 1
                  FROM backtest_results
                  WHERE result_id = ?
                    AND strategy_id = ?
                    AND deleted_at IS NULL
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM backtest_result_trash
                  WHERE result_id = ?
              )
            """,
            (
                normalized_result_id,
                now,
                now,
                normalized_id,
                *sorted(_PHANTOM_RECOVERY_CLAIM_STATUSES),
                normalized_result_id,
                normalized_id,
                normalized_result_id,
            ),
        )
        changes = conn.execute("SELECT changes() AS changes").fetchone()
        if int(changes["changes"] or 0) != 1:
            return False
        _record_strategy_recovery_event(
            conn,
            normalized_id,
            "healed",
            "healed",
            {"result_id": normalized_result_id},
        )
        return True


def _factory_reset_workspace_roots() -> list[Path]:
    roots: list[Path] = []
    for root in (WORKSPACE_DIR, LEGACY_WORKSPACE_DIR):
        if root in roots:
            continue
        roots.append(root)
    return roots


def _factory_reset_delete_workspace_files(filenames: tuple[str, ...]) -> None:
    for root in _factory_reset_workspace_roots():
        for filename in filenames:
            path = root / filename
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                continue


def _factory_reset_delete_file(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


class FactoryResetBlocked(ValueError):
    """An operator must resolve live work before wiping its local evidence."""


def _factory_reset_has_exposure(conn: sqlite3.Connection) -> bool:
    """Read under the reset writer lock. Only proven local paper rows are disposable."""
    if conn.execute(
        """SELECT 1 FROM portfolio_positions
           WHERE lower(trim(coalesce(execution_type,''))) NOT IN ('paper','paper_challenger') LIMIT 1"""
    ).fetchone():
        return True
    for mode, raw in conn.execute(
        """SELECT execution_type, signal_data FROM trades
           WHERE upper(trim(coalesce(status,''))) NOT IN ('CLOSED','FAILED','CANCELLED','CANCELED')"""
    ):
        if str(mode or "").strip().lower() not in {"paper", "paper_challenger"}:
            return True
        signal = {} if raw in (None, "") else _parse_json_value(raw)
        if not isinstance(signal, dict):
            return True
        if (signal.get("pending_open_reconcile") or signal.get("pending_close_reconcile")
                or signal.get("fill_persistence_failed") or signal.get("protective_cancel_pending_order_ids")
                or signal.get("entry_finalization_state") in ("order_pending", "reconcile_required")):
            return True
        for key in ("entry_exchange_order_id", "entry_exchange_client_order_id"):
            if str(signal.get(key)).strip() not in {"", "None", "null", "0"}:
                return True

    if conn.execute(
        """SELECT 1 FROM agent_tasks WHERE agent_id='execution-trader' AND lower(trim(type))='execution'
           AND status IN ('pending','running','interrupted','paused_manual','queued') LIMIT 1"""
    ).fetchone():
        return True
    if conn.execute("SELECT 1 FROM kv WHERE key GLOB 'forven:live_netting:stop:*' LIMIT 1").fetchone():
        return True
    state = conn.execute("SELECT value FROM kv WHERE key='daemon_state'").fetchone()
    if state:
        recovery = _parse_json_value(state[0])
        if (not isinstance(recovery, dict)
                or any(recovery.get(key) for key in (
                    "recovery_active", "recovery_requires_operator", "recovery_discrepancy_count",
                    "recovery_position_count", "recovery_open_order_count",
                ))
                or str(recovery.get("recovery_status") or "").lower() in {"checking", "blocked", "error"}):
            return True
    # Netting tables are created lazily. A close claim expires after 20 seconds
    # (live_netting.CLOSE_CLAIM_SECONDS). Never clear a mismatch, stop or carry.
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    checks = {
        "live_netting_stops": "coalesce(trim(oid),'') <> '' OR error IS NOT NULL",
        "live_netting_carry": "units IS NULL OR units <> 0",
        "live_netting_carry_pending": "1",
        "live_netting_closing": "at IS NULL OR at > :expiry",
        "live_netting_mismatch": "1",
    }
    for table, condition in checks.items():
        if table in tables and conn.execute(
            f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1", {"expiry": time.time() - 20},
        ).fetchone():
            return True
    return False


def factory_reset(keep_categories: list[str] | None = None, *, allow_credentials_wipe: bool = False) -> dict:
    """Factory reset data categories not selected in `keep_categories`.

    ``keep_categories=None`` falls back to the configured ``default_keep`` set
    (e.g. credentials are kept) — the safe default for unspecified callers. An
    explicit list is honored verbatim, including an empty list, so ``[]`` means
    "keep nothing / wipe everything" (the UI's all-unchecked + typed-confirm path).

    Credentials are an exception: they are NEVER wiped unless the caller EXPLICITLY
    passes ``allow_credentials_wipe=True`` — even an explicit ``[]`` only wipes them
    with that opt-in. This protects API keys from agent tools / buggy callers /
    arbitrary run_code (the recurring "credentials dropped" incident).
    """
    use_defaults = keep_categories is None
    requested_keep = {
        str(category or "").strip().lower()
        for category in (keep_categories or [])
        if str(category or "").strip()
    }
    all_categories = list(FACTORY_RESET_CATEGORIES.keys())
    if use_defaults:
        requested_keep = {
            category
            for category, config in FACTORY_RESET_CATEGORIES.items()
            if bool(config.get("default_keep"))
        }
    unknown = sorted(category for category in requested_keep if category not in FACTORY_RESET_CATEGORIES)
    if unknown:
        raise ValueError(f"Unknown factory reset categories: {', '.join(unknown)}")

    kept = [category for category in all_categories if category in requested_keep]
    wiped = [category for category in all_categories if category not in requested_keep]
    keep_set = set(kept)
    wipe_set = set(wiped)

    # Credentials are NEVER wiped unless explicitly opted in. A partial keep list
    # (or []) that merely omits 'credentials' now PROTECTS them — this stops agent
    # tools / buggy callers / run_code from silently nuking API keys. The intentional
    # operator wipe passes allow_credentials_wipe=True (and the credentials block
    # below then also clears the backups so the self-heal can't undo it).
    credentials_protected = False
    if "credentials" in wipe_set and not allow_credentials_wipe:
        wipe_set.discard("credentials")
        keep_set.add("credentials")
        wiped = [category for category in wiped if category != "credentials"]
        if "credentials" not in kept:
            kept.append("credentials")
        credentials_protected = True

    ensure_dirs()

    result_files = None
    if any(FACTORY_RESET_CATEGORIES[category].get("results_dir") for category in wiped):
        from forven.workspace import plan_result_reset

        result_files = plan_result_reset(FORVEN_HOME)

    with get_db_immediate() as conn:
        if (wipe_set.intersection({"pipeline_data", "trade_history", "agent_task_history", "settings",
                                   "credentials", "scheduler_jobs"}) and _factory_reset_has_exposure(conn)):
            raise FactoryResetBlocked(
                "Factory reset blocked. Pause live entries, resolve open orders and positions, "
                "then reconcile the account in Diagnostics before retrying."
            )
        if wipe_set.intersection({"agent_task_history", "pipeline_data"}) and conn.execute(
            """SELECT 1 FROM research_attempts a JOIN research_missions m ON m.id=a.mission_id
               WHERE m.state NOT IN ('completed','cancelled','failed','expired')
                  OR a.status IN ('queued','running','stopping','paused')
               UNION ALL SELECT 1 FROM research_reservations WHERE state IN ('reserved','dispatched') LIMIT 1"""
        ).fetchone():
            raise FactoryResetBlocked("Finish or cancel directed missions and wait for outstanding dispatches.")
        # Terminal held or disputed receipts stay in both ledgers. Task-history
        # cleanup cannot resolve them or make their reserved amounts available.
        if result_files is not None:
            result_files.select(conn)
        for category in wiped:
            config = FACTORY_RESET_CATEGORIES[category]
            for table in config.get("tables", []):
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(table)):
                    raise ValueError(f"Invalid table name in factory reset config: {table}")
                conn.execute(f"DELETE FROM {table}")

            if config.get("scheduler_reset"):
                conn.execute(
                    "UPDATE scheduler_jobs SET next_run_at = NULL, last_status = NULL, last_error = NULL"
                )

            for namespace in config.get("kv_namespaces", []):
                keys = _FACTORY_RESET_KV_KEYS.get(str(namespace), ())
                for key in keys:
                    conn.execute("DELETE FROM kv WHERE key = ?", (key,))

        if "pipeline_data" in wipe_set:
            # Mission receipts outlive task history. Never recycle a display
            # ID that could make a new task look like the original comparison.
            last_mission = conn.execute(
                "SELECT MAX(CAST(SUBSTR(task_display_id,2) AS INTEGER)) FROM research_attempts"
            ).fetchone()[0]
            next_task_counter = int(last_mission or 0) + 1
            if "agent_task_history" in keep_set:
                row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM agent_tasks").fetchone()
                max_task_id = int(row["max_id"] or 0) if row else 0
                next_task_counter = max(next_task_counter, max_task_id + 1)
            conn.execute("DELETE FROM container_counters")
            conn.execute("INSERT OR REPLACE INTO container_counters (prefix, next_val) VALUES ('S', 1)")
            conn.execute("INSERT OR REPLACE INTO container_counters (prefix, next_val) VALUES ('H', 1)")
            conn.execute("INSERT OR REPLACE INTO container_counters (prefix, next_val) VALUES ('B', 1)")
            conn.execute(
                "INSERT OR REPLACE INTO container_counters (prefix, next_val) VALUES ('T', ?)",
                (max(next_task_counter, 1),),
            )
            conn.execute("INSERT OR REPLACE INTO container_counters (prefix, next_val) VALUES ('E', 1)")

    # A late constraint, disk error or failed commit must leave every
    # saved result in place. No filesystem cleanup inside the transaction.
    if result_files is not None:
        result_files.retire()

    if "ai_memory" in wipe_set:
        # Clean the legacy ChromaDB store left behind by old installs (the
        # vector layer itself was removed).
        chroma_dir = FORVEN_HOME / "chromadb"
        if chroma_dir.exists():
            shutil.rmtree(chroma_dir, ignore_errors=True)
        _factory_reset_delete_workspace_files(_FACTORY_RESET_MEMORY_FILES)

    if "credentials" in wipe_set:
        _factory_reset_delete_file(AUTH_FILE)
        _factory_reset_delete_file(AUTH_FILE.with_suffix(".lock"))
        _factory_reset_delete_file(AUTH_FILE.with_suffix(".tmp"))
        # Remove the rotating backups too — otherwise the wipe isn't thorough (the
        # creds remain restorable from a .bak, including by load_auth's self-heal).
        for _bak_i in range(1, 6):
            _factory_reset_delete_file(AUTH_FILE.with_name(AUTH_FILE.name + f".bak.{_bak_i}"))

    if "system_docs" in wipe_set:
        _factory_reset_delete_workspace_files(_FACTORY_RESET_SYSTEM_DOCS)

    if "scheduler_jobs" in wipe_set:
        from forven.scheduler import seed_forven_jobs

        seed_forven_jobs()

    if "system_docs" in wipe_set:
        # Public API on purpose: this used to call workspace._create_defaults,
        # i.e. the storage layer reaching across a module boundary into another
        # module's private name (see workspace.restore_default_documents).
        from forven.workspace import restore_default_documents

        restore_default_documents()

    # Queue a brain_invoke task so the orchestrator kicks off without
    # requiring a full bot restart.  The task_processor_loop (running
    # every 10 s) will pick this up automatically.
    if "agent_task_history" in wipe_set or "pipeline_data" in wipe_set:
        with get_db() as conn:
            create_pending_task(
                conn,
                "brain_invoke",
                {
                    "source": "factory_reset",
                    "message": (
                        "Forven was just factory-reset. You are the Brain — the sole orchestrator.\n\n"
                        "The system is starting fresh. Begin the pipeline:\n"
                        "1. Assign the strategy-developer swarm to generate first-class hypotheses and spawn initial strategy candidates immediately\n"
                        "2. Defer quant-researcher until after the first strategy-developer hypothesis wave is underway; then use it only for external benchmarks, market structure, and missing data support\n"
                        "3. Check market regime and sentiment\n"
                        "4. Be proactive — assign work NOW."
                    ),
                    "channel": "research",
                },
                priority=1,
                source="system",
            )

    log_activity(
        "warning" if credentials_protected else "info",
        "system",
        "Factory reset performed"
        + (" (credentials PROTECTED — pass allow_credentials_wipe=True to wipe them)" if credentials_protected else ""),
        {
            "wiped": wiped,
            "kept": kept,
            "credentials_protected": credentials_protected,
            "allow_credentials_wipe": bool(allow_credentials_wipe),
        },
    )
    return {"status": "ok", "wiped": wiped, "kept": kept, "credentials_protected": credentials_protected}


# --- Migration from OpenClaw JSON ---

def migrate_from_openclaw(data_dir: Path):
    """Import existing JSON files from OpenClaw workspace into SQLite."""
    from rich.console import Console
    console = Console()
    init_db()

    # Strategy registry
    registry_file = data_dir.parent / "strategy_registry.json"
    if registry_file.exists():
        raw = json.loads(registry_file.read_text())
        # Handle both {strategies: [...]} and {id: {...}} formats
        if isinstance(raw, dict) and "strategies" in raw and isinstance(raw["strategies"], list):
            strat_list = raw["strategies"]
        elif isinstance(raw, dict):
            strat_list = list(raw.values())
        elif isinstance(raw, list):
            strat_list = raw
        else:
            strat_list = []

        with get_db() as conn:
            for s in strat_list:
                if not isinstance(s, dict):
                    continue
                sid = s.get("id", "")
                params = s.get("parameters", s.get("params", {}))
                symbol = params.get("assets", [""])[0] if isinstance(params.get("assets"), list) else params.get("assets", "")
                timeframe = params.get("timeframe", "")
                metrics = {
                    "sharpe_ratio": s.get("backtest_results", {}).get("sharpe_ratio"),
                    "max_drawdown": s.get("backtest_results", {}).get("max_drawdown"),
                    "win_rate": s.get("backtest_results", {}).get("win_rate"),
                    "profit_factor": s.get("backtest_results", {}).get("profit_factor"),
                    "fitness_score": s.get("fitness_score"),
                    "live_fitness_score": s.get("live_fitness_score"),
                }
                verdict = s.get("verdict_result", {})
                conn.execute(
                    """INSERT OR REPLACE INTO strategies
                    (id, name, type, symbol, timeframe, params, metrics, verdict, status, notes, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        sid, s.get("name", sid), s.get("hypothesis", ""),
                        symbol, timeframe,
                        json.dumps(params),
                        json.dumps(metrics), json.dumps(verdict),
                        s.get("status", "quick_screen"),
                        s.get("learnings", ""),
                        s.get("created", _now()), _now(),
                    ),
                )
        console.print(f"  [green]Migrated {len(strat_list)} strategies[/green]")

    # Trades — handles paper_trades_*.json and trades.json
    trade_files = sorted(data_dir.glob("paper_trades_*.json"))
    trades_json = data_dir / "trades.json"
    if trades_json.exists():
        trade_files.append(trades_json)

    for trades_file in trade_files:
        raw = json.loads(trades_file.read_text())
        # Normalize to list of dicts
        if isinstance(raw, list):
            trades = [t for t in raw if isinstance(t, dict)]
        elif isinstance(raw, dict):
            trades = [v for v in raw.values() if isinstance(v, dict)]
        else:
            trades = []

        with get_db() as conn:
            for t in trades:
                tid = str(t.get("id") or t.get("trade_id", ""))
                if not tid:
                    continue
                conn.execute(
                    """INSERT OR IGNORE INTO trades
                    (id, strategy, strategy_id, asset, direction, entry_price, exit_price, size,
                     risk_pct, leverage, pnl_pct, pnl_usd, status, signal_data, opened_at, closed_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tid, t.get("strategy", ""), t.get("strategy", ""),
                        t.get("asset") or t.get("coin") or t.get("symbol", ""),
                        t.get("direction") or t.get("side", ""),
                        t.get("entry_price") or t.get("entry", 0),
                        t.get("exit_price") or t.get("exit"),
                        t.get("size") or t.get("position_size") or t.get("quantity", 0),
                        t.get("risk_pct", 0), t.get("leverage", 1),
                            t.get("pnl_pct"), t.get("pnl_usd") or t.get("pnl"),
                            t.get("status", "OPEN"),
                            json.dumps(t.get("signal_data") or t.get("signal", {})),
                            t.get("opened_at") or t.get("timestamp", ""),
                            t.get("closed_at"),
                        ),
                    )
            console.print(f"  [green]Migrated trades from {trades_file.name}[/green]")

    # KV store: status.json, daemon_state.json, portfolio_risk_state.json
    kv_files = {
        "status": data_dir / "status.json",
        "daemon_state": data_dir / "daemon_state.json",
        "portfolio_risk_state": data_dir / "portfolio_risk_state.json",
    }
    for key, path in kv_files.items():
        if path.exists():
            data = json.loads(path.read_text())
            kv_set(key, data)
            console.print(f"  [green]Migrated {key} to kv store[/green]")

    # Portfolio positions
    risk_file = data_dir / "portfolio_risk_state.json"
    if risk_file.exists():
        risk_data = json.loads(risk_file.read_text())
        positions = risk_data.get("open_positions", {})
        with get_db() as conn:
            for tid, pos in positions.items():
                conn.execute(
                    """INSERT OR REPLACE INTO portfolio_positions
                    (trade_id, asset, direction, strategy, strategy_id, risk_pct, entry_price, correlation_group, opened_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tid, pos.get("asset", ""), pos.get("direction", ""),
                        pos.get("strategy", ""), pos.get("strategy", ""), pos.get("risk_pct", 0),
                        pos.get("entry_price", 0), pos.get("correlation_group"),
                        pos.get("opened_at", ""),
                    ),
                )
        if positions:
            console.print(f"  [green]Migrated {len(positions)} portfolio positions[/green]")

    console.print("[bold green]SQLite migration complete[/bold green]")


# ---------------------------------------------------------------------------
# Best symbol/timeframe resolution from backtest results (MOVED to forven.policy)
# ---------------------------------------------------------------------------


def resolve_best_symbol_timeframe(strategy_id: str) -> tuple[str | None, str | None, float, dict]:
    """DEPRECATED compatibility shim — call
    ``forven.policy.resolve_best_symbol_timeframe`` instead.

    Ranking a strategy's stored backtest contexts by fitness is a SELECTION
    POLICY, not storage. Living here forced db.py — the storage layer, fan-in
    ~120 modules — to reach UP into ``forven.policy`` for ``score_strategy``
    and for the sharpe/return tie-break, which is the layering inversion
    tests/test_finish_db_layering.py now guards by name.

    The scorer, the tie-break and the query all moved to ``forven.policy``.
    This shim (and :func:`resolve_best_symbol` below, which routes through it
    so a monkeypatch of THIS name still takes effect) exists only so existing
    importers keep working untouched. Point new code at forven.policy.
    """
    from forven.policy import resolve_best_symbol_timeframe as _policy_resolve

    return _policy_resolve(strategy_id)


def resolve_best_symbol(strategy_id: str) -> tuple[str | None, float, dict]:
    """Compatibility wrapper returning only symbol selection information."""
    symbol, _timeframe, fitness, metrics = resolve_best_symbol_timeframe(strategy_id)
    return symbol, fitness, metrics


# ---------------------------------------------------------------------------
# Capital-adjacent traded-asset freeze
# ---------------------------------------------------------------------------
# The paper scanner and live engine read strategies.symbol LIVE on every cycle to
# decide which asset to trade. Re-homing a strategy that is ALREADY paper/live to a
# different asset — e.g. an auto-assign or pinned-backtest sync picking a higher-
# scoring cross-asset sweep result — makes a RUNNING strategy trade the wrong coin
# and open cross-asset phantom positions (the 2026-06-29 incident: BTC strategies
# S04667/S04736 were flipped to SOL mid-flight and opened phantom SOL paper trades).
# Once a strategy reaches a capital-adjacent stage its traded asset is FROZEN: cross-
# asset symbol re-homes are refused and audited so they are never again silent.
CAPITAL_ADJACENT_STAGES: frozenset = frozenset(
    {"paper", "paper_trading", "live", "live_graduated", "deployed", "active"}
)


def _symbol_asset_key(symbol: object) -> str:
    """Reduce a symbol/pair to its bare asset key for cross-asset comparison
    (``SOL/USDT`` -> ``SOL``, ``BTC`` -> ``BTC``). Kept local to db.py to avoid a
    circular import of the scanner's equivalent normalizer."""
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    token = raw
    for sep in ("/", ":", "-", "_", " "):
        if sep in token:
            token = token.split(sep, 1)[0]
            break
    for quote in ("USDT", "USD", "PERP"):
        if token.endswith(quote) and len(token) > len(quote):
            token = token[: -len(quote)]
            break
    return token.strip()


def declared_strategy_asset(params: object) -> str:
    """The market a strategy's author declared, or '' when it declares none.

    ``params._asset`` wins. Otherwise an imported strategy's stored
    ``_data_requirements`` names it: intake copies them from the class, whose
    default declaration is its own ``asset``, and multi-asset imports are refused,
    so a single distinct asset there is the coin the file was written for.
    Without this, imported strategies (no ``_asset``) were re-homed to whichever
    coin scored best: S20473 NEAR -> ETH and S20662 TRX -> SOL mid-pipeline,
    then screened, archived or promoted on the other coin's data.
    """
    if not isinstance(params, dict):
        return ""
    explicit = str(params.get("_asset") or "").strip()
    if explicit:
        return explicit
    reqs = params.get("_data_requirements")
    if not isinstance(reqs, list):
        return ""
    assets = {
        str(req.get("asset") or "").strip()
        for req in reqs
        if isinstance(req, dict) and str(req.get("asset") or "").strip()
    }
    if len({_symbol_asset_key(a) for a in assets}) != 1:
        return ""
    return sorted(assets)[0]


def block_cross_asset_symbol_rehome(
    conn: sqlite3.Connection,
    strategy_id: str,
    new_symbol: object,
    *,
    source: str,
) -> bool:
    """Enforce the capital-adjacent traded-asset freeze for a pending symbol write.

    Returns True when a re-home of ``strategy_id`` to ``new_symbol`` MUST be skipped
    because the strategy is already paper/live/deployed and ``new_symbol`` is a
    DIFFERENT asset than its current symbol — flipping it would make a running
    strategy trade the wrong coin. A same-asset change (``BTC`` -> ``BTC/USDT``) or a
    pre-capital stage is never blocked. On a block it warn-logs and records an
    audited same-stage strategy_event ON THE PASSED CONNECTION (no nested get_db, so
    it is safe to call mid-transaction) — closing the silent-flip visibility gap.
    """
    row = conn.execute(
        "SELECT stage, status, symbol FROM strategies WHERE id = ?",
        (str(strategy_id),),
    ).fetchone()
    if row is None:
        return False
    stage = (str(row["stage"] or "").strip() or str(row["status"] or "").strip()).lower()
    if stage not in CAPITAL_ADJACENT_STAGES:
        return False
    current_symbol = str(row["symbol"] or "")
    current_key = _symbol_asset_key(current_symbol)
    new_key = _symbol_asset_key(new_symbol)
    # Allow when there is no real cross-asset CHANGE: no new asset, no current asset
    # (initial assignment), or the same asset (e.g. BTC -> BTC/USDT canonicalization).
    if not new_key or not current_key or new_key == current_key:
        return False

    log.warning(
        "Refused cross-asset symbol re-home of capital-adjacent strategy %s (%s): "
        "%s -> %s via %s; a running paper/live strategy's traded asset is frozen.",
        strategy_id, stage, current_symbol, new_symbol, source,
    )
    try:
        conn.execute(
            """INSERT INTO strategy_events
            (strategy_id, from_state, to_state, actor, reason, owner_from, owner_to,
             idempotency_key, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)""",
            (
                str(strategy_id),
                stage,
                stage,
                source,
                "cross-asset symbol re-home blocked (capital-adjacent traded asset is frozen)",
                _serialize_json_value(
                    {
                        "current_symbol": current_symbol,
                        "blocked_symbol": str(new_symbol),
                        "source": source,
                    }
                ),
                _now(),
            ),
        )
    except Exception:  # noqa: BLE001 — audit is best-effort, never blocks the guard
        pass
    return True


def capital_adjacent_pin_asset_conflict(
    conn: sqlite3.Connection, strategy_id: str, pin_symbol: object
) -> tuple[bool, str | None, str | None]:
    """Return ``(conflict, stage, current_symbol)``. ``conflict`` is True when
    ``strategy_id`` is capital-adjacent (paper/live/deployed) AND ``pin_symbol`` is a
    DIFFERENT asset than its current symbol — pinning that backtest would imply
    re-homing a running, frozen-asset strategy, so it is refused at the API boundary.
    Pure read; the caller decides how to surface the conflict."""
    row = conn.execute(
        "SELECT stage, status, symbol FROM strategies WHERE id = ?",
        (str(strategy_id),),
    ).fetchone()
    if row is None:
        return False, None, None
    stage = (str(row["stage"] or "").strip() or str(row["status"] or "").strip()).lower()
    current_symbol = str(row["symbol"] or "")
    if stage not in CAPITAL_ADJACENT_STAGES:
        return False, stage, current_symbol
    pin_key = _symbol_asset_key(pin_symbol)
    cur_key = _symbol_asset_key(current_symbol)
    if not pin_key or not cur_key or pin_key == cur_key:
        return False, stage, current_symbol
    return True, stage, current_symbol


def auto_assign_best_symbol_timeframe(
    strategy_id: str, *, guard: Callable[[sqlite3.Connection], bool] | None = None,
) -> tuple[str, str] | None:
    """Assign the best symbol/timeframe context from stored backtest results."""
    best_symbol, best_timeframe, fitness, _ = resolve_best_symbol_timeframe(strategy_id)
    if not best_symbol or not best_timeframe or fitness <= 0:
        return None
    # SYMBOL-DUP-2: this write-back bypasses the mint-time normaliser, so a
    # bare/dashed backtest-context symbol would reintroduce exactly the spelling
    # split the duplicate check guards against. Repair when repairable; an
    # unrepairable value stays as-is (strict, never the BTC/USDT fallback).
    best_symbol = normalize_strategy_symbol_strict(best_symbol) or best_symbol

    with get_db() as conn:
        row = conn.execute(
            "SELECT symbol, timeframe, name, type, params FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()
        if not row:
            return None

        old_symbol = str(row["symbol"] or "").strip().upper()
        old_timeframe = str(row["timeframe"] or "").strip().lower() or "1h"
        if old_symbol == best_symbol and old_timeframe == best_timeframe:
            return best_symbol, best_timeframe

        # The author's declared timeframe (params._timeframe) is a contract. This
        # reassigner scores rows from EVERY timeframe, so a dense off-declared
        # history re-homes the strategy onto a context the sweep's prefer-declared
        # bias just refused — S06895 run seven: gate passed at the declared 4h,
        # this fired minutes later on old 1h rows, and the persisted walk-forward
        # then ran (and merit-archived) at 1h. Timeframe changes for declared
        # strategies belong to the sweep's quality-barred selection, not fitness
        # shopping across contexts.
        declared_tf = ""
        declared_asset = ""
        try:
            params_blob = json.loads(row["params"]) if row["params"] else {}
            if isinstance(params_blob, dict):
                declared_tf = str(params_blob.get("_timeframe") or "").strip().lower()
                declared_asset = _symbol_asset_key(declared_strategy_asset(params_blob))
        except Exception:
            declared_tf = ""
            declared_asset = ""
        # The declared asset is a contract too (S12281, an ETH design, was moved to
        # BTC after a post-mortem BTC backtest; its gauntlet then ran on BTC).
        if declared_asset and _symbol_asset_key(best_symbol) != declared_asset:
            log_activity(
                "info",
                "db.auto_assign_context",
                (
                    f"Auto-assign for {strategy_id} kept declared asset "
                    f"{declared_asset} (fitness winner was {best_symbol} {best_timeframe})"
                ),
                {"strategy_id": strategy_id, "declared_asset": declared_asset},
            )
            return old_symbol, old_timeframe
        if declared_tf and str(best_timeframe or "").strip().lower() != declared_tf:
            log_activity(
                "info",
                "db.auto_assign_context",
                (
                    f"Auto-assign for {strategy_id} kept declared timeframe "
                    f"{declared_tf} (fitness winner was {best_symbol} {best_timeframe})"
                ),
                {"strategy_id": strategy_id, "declared_timeframe": declared_tf},
            )
            return old_symbol, old_timeframe

        # Traded-asset freeze: never re-home a running paper/live strategy onto a
        # higher-scoring cross-asset sweep result — keep its promoted asset.
        if block_cross_asset_symbol_rehome(
            conn, strategy_id, best_symbol, source="auto_assign_best_symbol_timeframe"
        ):
            return old_symbol, old_timeframe

        new_name = build_strategy_container_name(
            symbol=best_symbol,
            type_=str(row["type"] or ""),
            strategy_id=strategy_id,
        )
        # Score outside the writer lock. The submitting job can then verify
        # that no newer run or operator decision invalidated this assignment.
        if guard is not None:
            conn.execute("BEGIN IMMEDIATE")
            if not guard(conn):
                return None
        now = _now()
        conn.execute(
            "UPDATE strategies SET symbol = ?, timeframe = ?, name = ?, updated_at = ? WHERE id = ?",
            (best_symbol, best_timeframe, new_name, now, strategy_id),
        )

    log_activity(
        "info",
        "db.auto_assign_context",
        (
            f"Auto-assigned {strategy_id} to {best_symbol} {best_timeframe} "
            f"(was '{old_symbol} {old_timeframe}', fitness={fitness:.1f})"
        ),
        {
            "strategy_id": strategy_id,
            "old_symbol": old_symbol,
            "old_timeframe": old_timeframe,
            "new_symbol": best_symbol,
            "new_timeframe": best_timeframe,
            "fitness": fitness,
        },
    )
    return best_symbol, best_timeframe


def auto_assign_best_symbol(
    strategy_id: str, *, guard: Callable[[sqlite3.Connection], bool] | None = None,
) -> str | None:
    """Compatibility wrapper preserving previous symbol-only return contract."""
    assigned = (auto_assign_best_symbol_timeframe(strategy_id) if guard is None
                else auto_assign_best_symbol_timeframe(strategy_id, guard=guard))
    if not assigned:
        return None
    return assigned[0]


# ── GHOST CONTAINER DETECTION GUARDRAILS ────────────────────────────────────────

def _ensure_pipeline_audit_table(conn: sqlite3.Connection) -> None:
    """Create the pipeline_audit_log table if it doesn't exist."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pipeline_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            container_id TEXT NOT NULL,
            strategy_id TEXT,
            event_type TEXT NOT NULL,
            event_state TEXT NOT NULL,
            timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            details_json TEXT DEFAULT '{}',
            FOREIGN KEY (strategy_id) REFERENCES strategies(id) ON DELETE SET NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_pipeline_audit_container 
        ON pipeline_audit_log(container_id, timestamp)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_pipeline_audit_strategy 
        ON pipeline_audit_log(strategy_id, timestamp)
    """)


def log_pipeline_container_transition(
    container_id: str,
    strategy_id: str | None,
    event_type: str,
    event_state: str,
    details: dict | None = None,
    conn: sqlite3.Connection | None = None,
) -> None:
    """Log container state transition for audit trail (Guardrail #3)."""
    details_json = json.dumps(details or {}, separators=(",", ":"), default=str)
    if conn is not None:
        _ensure_pipeline_audit_table(conn)
        conn.execute(
            """
            INSERT INTO pipeline_audit_log 
            (container_id, strategy_id, event_type, event_state, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (container_id, strategy_id, event_type, event_state, details_json),
        )
        return

    with get_db() as audit_conn:
        _ensure_pipeline_audit_table(audit_conn)
        audit_conn.execute(
            """
            INSERT INTO pipeline_audit_log 
            (container_id, strategy_id, event_type, event_state, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (container_id, strategy_id, event_type, event_state, details_json),
        )


def _terminal_evidence_error(
    strategy_id: str,
    *,
    require_fitness: bool,
    no_metrics_msg: str,
    invalid_json_msg: str,
    no_perf_msg: str,
) -> str:
    """Shared ghost-protection core for terminal transitions: returns the
    blocking error message, or "" when the strategy carries real evidence.
    One definition so the archive and reject guards can never drift on what
    counts as evidence.

    A stored backtest result with performance metrics is evidence too: a failed
    quick screen writes its run to backtest_results but not always a scored
    headline onto the strategy row, and treating that as a ghost left failed
    candidates impossible to archive or reject (S20436, S20609, S20772,
    2026-10-27/28)."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT metrics FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()

        if not row:
            return f"Strategy {strategy_id} not found"

        error = _strategy_metrics_evidence_error(
            strategy_id,
            row[0],
            require_fitness=require_fitness,
            no_metrics_msg=no_metrics_msg,
            invalid_json_msg=invalid_json_msg,
            no_perf_msg=no_perf_msg,
        )
        if error and _has_backtest_result_evidence(conn, strategy_id):
            return ""
        return error


def _has_performance_metrics(metrics: dict) -> bool:
    # Critical performance metrics (handle both key name variants)
    has_sharpe = metrics.get("sharpe") is not None or metrics.get("sharpe_ratio") is not None
    has_return = metrics.get("total_return_pct") is not None or metrics.get("total_return") is not None
    return has_sharpe or has_return


def _strategy_metrics_evidence_error(
    strategy_id: str,
    metrics_json: object,
    *,
    require_fitness: bool,
    no_metrics_msg: str,
    invalid_json_msg: str,
    no_perf_msg: str,
) -> str:
    if not metrics_json:
        return no_metrics_msg

    try:
        metrics = json.loads(metrics_json) if isinstance(metrics_json, str) else metrics_json
    except Exception:
        return invalid_json_msg

    if not isinstance(metrics, dict) or not metrics:
        return no_metrics_msg

    if require_fitness and metrics.get("fitness") is None:
        return (
            f"Strategy {strategy_id} has NULL fitness - archive REJECTED "
            "(ghost container protection)"
        )

    if not _has_performance_metrics(metrics):
        return no_perf_msg

    return ""


def _has_backtest_result_evidence(conn: sqlite3.Connection, strategy_id: str) -> bool:
    """True when the strategy has a live (not trashed or deleted) backtest result
    carrying performance metrics: it ran, so it is not a ghost."""
    try:
        rows = conn.execute(
            """
            SELECT br.metrics_json
            FROM backtest_results br
            LEFT JOIN backtest_result_trash bt ON bt.result_id = br.result_id
            WHERE br.strategy_id = ?
              AND bt.result_id IS NULL
              AND br.deleted_at IS NULL
            ORDER BY br.created_at DESC
            LIMIT 5
            """,
            (strategy_id,),
        ).fetchall()
    except sqlite3.Error:
        return False
    for result in rows:
        try:
            metrics = json.loads(result[0] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(metrics, dict) and _has_performance_metrics(metrics):
            return True
    return False


def verify_fitness_before_archive(strategy_id: str) -> tuple[bool, str]:
    """
    Pre-Archival Metric Verification (Guardrail #1).
    REJECT archive if fitness is NULL or missing.
    Returns (can_archive, error_message).
    """
    error = _terminal_evidence_error(
        strategy_id,
        require_fitness=True,
        no_metrics_msg=f"Strategy {strategy_id} has no metrics - archive REJECTED",
        invalid_json_msg=f"Strategy {strategy_id} has invalid metrics JSON",
        no_perf_msg=f"Strategy {strategy_id} has no valid performance metrics - archive REJECTED",
    )
    return (error == ""), error


def verify_evidence_before_reject(strategy_id: str) -> tuple[bool, str]:
    """Ghost protection for the `rejected` terminal, mirroring
    verify_fitness_before_archive WITHOUT the fitness-key requirement: `rejected`
    is reached by gate failures where metrics exist but no fitness was ever
    scored, so demanding the fitness key would block legitimate merit rejects.
    Blocks only rejects with NO metrics / NO performance evidence — a strategy
    that never got a fair run (orphaned runtime, infra failure) must not be
    terminally rejected on the absence of evidence.
    Returns (can_reject, error_message)."""
    error = _terminal_evidence_error(
        strategy_id,
        require_fitness=False,
        no_metrics_msg=(
            f"Strategy {strategy_id} has no metrics - terminal reject blocked (ghost protection)"
        ),
        invalid_json_msg=(
            f"Strategy {strategy_id} has invalid metrics JSON - terminal reject blocked"
        ),
        no_perf_msg=(
            f"Strategy {strategy_id} has no valid performance metrics - "
            "terminal reject blocked (ghost protection)"
        ),
    )
    return (error == ""), error


def detect_ghost_containers() -> list[dict]:
    """
    Ghost Container Detection (Guardrail #4).
    Periodic scan for container IDs with no associated backtest_results data.
    Returns list of ghost containers with details.
    """
    ghosts = []
    
    with get_db() as conn:
        # Ensure audit table exists (may not exist in older databases)
        _ensure_pipeline_audit_table(conn)
        
        # Find strategies that have no backtest_results
        rows = conn.execute("""
            SELECT s.id, s.display_id, s.name, s.stage, s.created_at, s.updated_at
            FROM strategies s
            LEFT JOIN backtest_results br ON s.id = br.strategy_id
            WHERE br.result_id IS NULL
            AND s.stage NOT IN ('quick_screen', 'generated', 'rejected', 'retired')
            AND s.created_at < datetime('now', '-1 day')
            ORDER BY s.created_at DESC
        """).fetchall()
        
        for row in rows:
            strategy_id, display_id, name, stage, created_at, updated_at = row
            
            # Check audit log for container lifecycle
            audit_rows = conn.execute("""
                SELECT event_type, event_state, timestamp 
                FROM pipeline_audit_log 
                WHERE strategy_id = ? 
                ORDER BY timestamp DESC
                LIMIT 5
            """, (strategy_id,)).fetchall()
            
            # Determine if it's a ghost
            has_backtest_audit = any(
                r[1] in ("completed", "failed", "persisted") 
                for r in audit_rows if r[0] == "backtest"
            )
            
            ghosts.append({
                "strategy_id": strategy_id,
                "display_id": display_id,
                "name": name,
                "stage": stage,
                "created_at": created_at,
                "updated_at": updated_at,
                "audit_trail": [{"type": r[0], "state": r[1], "ts": r[2]} for r in audit_rows],
                "has_backtest_audit": has_backtest_audit,
                "likely_ghost": not has_backtest_audit and stage in ("backtesting", "gauntlet"),
            })
    
    return ghosts


def run_daily_ghost_detection() -> tuple[int, list[dict]]:
    """
    Daily scheduled job to detect and report ghost containers.
    Returns (ghost_count, ghost_list).
    """
    ghosts = detect_ghost_containers()
    likely_ghosts = [g for g in ghosts if g.get("likely_ghost")]
    
    if likely_ghosts:
        log_pipeline_container_transition(
            container_id="SYSTEM",
            strategy_id=None,
            event_type="ghost_detection",
            event_state="alert",
            details={
                "ghost_count": len(likely_ghosts),
                "ghosts": [g["strategy_id"] for g in likely_ghosts],
            },
        )
    
    return len(likely_ghosts), likely_ghosts


# ── Bot Factory ─────────────────────────────────────────────────────


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _default_bot_model() -> str:
    """Resolve the default model for a new bot from the operator's configured
    provider priority, so an install without an OpenAI key gets a model that
    actually works out of the box instead of the hardcoded gpt-4.1-mini."""
    try:
        from forven.model_routing import get_primary_provider_model

        _, model_id = get_primary_provider_model()
        if model_id:
            return model_id
    except Exception:
        pass
    return "gpt-4.1-mini"


BOT_DECISION_CADENCES = ("candle_close", "interval")
# Candle timeframes a bot can read, in minutes per bar.
BOT_TIMEFRAME_MINUTES = {"15m": 15, "1h": 60, "4h": 240, "1d": 1440}


def normalize_bot_timeframe(value: object) -> str:
    """A supported bot timeframe; anything else is the 1h every bot used before."""
    tf = str(value or "").strip().lower()
    return tf if tf in BOT_TIMEFRAME_MINUTES else "1h"


def normalize_bot_cadence(value: object) -> str:
    """'candle_close' (decide once per new 1h candle) or 'interval' (decide
    every cooldown_seconds). Anything else falls back to 'interval', the
    cadence every pre-existing bot ran with."""
    cadence = str(value or "").strip().lower()
    return cadence if cadence in BOT_DECISION_CADENCES else "interval"


def create_bot(config: dict) -> str:
    """Create a new bot and return its ID.

    Every bot is born in PAPER mode regardless of the incoming config (clones
    of a live-armed bot included) — live execution is armed only through the
    explicit go-live endpoint with its typed confirmation + notional ceiling.
    """
    bot_id = str(uuid4())
    now = _now_utc()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO bot_configs (
                id, name, model, soul, context, strategy, guardrails,
                capital_allocation, max_position_pct, max_concurrent_positions,
                max_drawdown_pct, stop_loss_pct, take_profit_pct,
                taker_fee_bps, slippage_bps, funding_rate_bps_per_day,
                cooldown_seconds, session_hours,
                reasoning_verbosity, asset_mode, locked_pairs,
                tools, web_allowlist, web_rate_limit, data_sources,
                max_llm_calls_per_day, max_consecutive_errors, template_id,
                max_llm_cost_per_day, decision_cadence, timeframe, bot_type, rule_params,
                execution_mode, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'paper', 'stopped', ?, ?)""",
            (
                bot_id,
                config.get("name", "Untitled Bot"),
                config.get("model") or _default_bot_model(),
                config.get("soul"),
                config.get("context"),
                config.get("strategy"),
                config.get("guardrails"),
                config.get("capital_allocation", 100000),
                config.get("max_position_pct", 10.0),
                config.get("max_concurrent_positions", 5),
                config.get("max_drawdown_pct", 3.0),
                config.get("stop_loss_pct"),
                config.get("take_profit_pct"),
                config.get("taker_fee_bps", 0) or 0,
                config.get("slippage_bps", 0) or 0,
                config.get("funding_rate_bps_per_day", 0) or 0,
                config.get("cooldown_seconds", 60),
                json.dumps(config["session_hours"]) if config.get("session_hours") else None,
                config.get("reasoning_verbosity", "standard"),
                config.get("asset_mode", "free_roam"),
                json.dumps(config["locked_pairs"]) if config.get("locked_pairs") else None,
                json.dumps(config["tools"]) if config.get("tools") else None,
                json.dumps(config["web_allowlist"]) if config.get("web_allowlist") else None,
                config.get("web_rate_limit", 10),
                json.dumps(config["data_sources"]) if config.get("data_sources") else None,
                config.get("max_llm_calls_per_day", 200),
                config.get("max_consecutive_errors", 5),
                config.get("template_id"),
                config.get("max_llm_cost_per_day"),
                normalize_bot_cadence(config.get("decision_cadence") or "candle_close"),
                normalize_bot_timeframe(config.get("timeframe")),
                str(config.get("bot_type") or "ai"),
                json.dumps(config["rule_params"]) if config.get("rule_params") else None,
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO bot_status (bot_id, status) VALUES (?, 'stopped')",
            (bot_id,),
        )
    return bot_id


def get_bot(bot_id: str) -> dict | None:
    """Get a bot config with its current status."""
    with get_db() as conn:
        row = conn.execute(
            """SELECT c.*, s.pid, s.status AS runtime_status, s.last_heartbeat,
                      s.started_at, s.error_message, s.llm_calls_today,
                      s.consecutive_errors, s.run_id, s.llm_calls_reset_date,
                      s.llm_cost_today
               FROM bot_configs c
               LEFT JOIN bot_status s ON c.id = s.bot_id
               WHERE c.id = ?""",
            (bot_id,),
        ).fetchone()
    return _bot_config_row(row) if row else None


def _bot_config_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    _zero_stale_daily_usage(d)
    for key in ("session_hours", "locked_pairs", "tools", "web_allowlist", "data_sources", "rule_params"):
        if d.get(key) and isinstance(d[key], str):
            try:
                d[key] = json.loads(d[key])
            except (json.JSONDecodeError, TypeError):
                pass
    return d


def _zero_stale_daily_usage(d: dict) -> None:
    """The daily AI counters reset lazily on the next call, so a row whose reset
    date isn't today is showing yesterday's usage: report today's as zero."""
    if d.get("llm_calls_reset_date") and d.get("llm_calls_reset_date") != _today_utc():
        d["llm_calls_today"] = 0
        d["llm_cost_today"] = 0.0


def list_bots() -> list[dict]:
    """List all bots with status info plus a per-bot trade digest
    (realized P&L, open/closed counts) so the roster can show performance
    without N+1 stats calls."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT c.id, c.name, c.model, c.status, c.asset_mode,
                      c.capital_allocation, c.locked_pairs, c.template_id,
                      c.reasoning_verbosity, c.execution_mode, c.live_wallet,
                      c.created_at, c.updated_at,
                      s.pid, s.status AS runtime_status, s.last_heartbeat,
                      s.started_at, s.error_message, s.llm_calls_today,
                      s.consecutive_errors, s.realized_pnl, c.max_llm_calls_per_day,
                      c.max_llm_cost_per_day, c.decision_cadence, c.timeframe, c.max_position_pct,
                      c.max_concurrent_positions, s.run_id, s.llm_calls_reset_date,
                      s.llm_cost_today, c.cooldown_seconds, s.funding_accrued,
                      s.equity_state_started_at, c.bot_type,
                      CASE
                          WHEN lower(trim(c.bot_type)) != 'signal' OR c.rule_params IS NULL THEN 0
                          WHEN NOT json_valid(c.rule_params) THEN NULL
                          WHEN json_type(c.rule_params) != 'object' THEN NULL
                          WHEN json_type(c.rule_params, '$.ai_approval') IN ('object', 'array') THEN NULL
                          ELSE coalesce(json_extract(c.rule_params, '$.ai_approval'), 0)
                      END AS signal_ai_approval
               FROM bot_configs c
               LEFT JOIN bot_status s ON c.id = s.bot_id
               ORDER BY c.created_at DESC"""
        ).fetchall()
        digest_rows = conn.execute(
            """SELECT source,
                      SUM(CASE WHEN status = 'OPEN' THEN 1 ELSE 0 END) AS open_positions,
                      SUM(CASE WHEN status = 'CLOSED' THEN 1 ELSE 0 END) AS closed_trades
                 FROM trades
                WHERE source LIKE 'bot:%'
             GROUP BY source"""
        ).fetchall()
        digests = {str(r["source"]): dict(r) for r in digest_rows}
        results = []
        for row in rows:
            d = dict(row)
            if d.get("locked_pairs") and isinstance(d["locked_pairs"], str):
                try:
                    d["locked_pairs"] = json.loads(d["locked_pairs"])
                except (json.JSONDecodeError, TypeError):
                    pass
            # The compact roster omits the private rule configuration. Expose
            # only the model dependency, or unknown for malformed legacy rows.
            if d["signal_ai_approval"] is not None:
                d["signal_ai_approval"] = bool(d["signal_ai_approval"])
            digest = digests.get(f"bot:{d['id']}") or {}
            d["open_positions"] = int(digest.get("open_positions") or 0)
            d["closed_trades"] = int(digest.get("closed_trades") or 0)
            d["realized_pnl"] = float(d.get("realized_pnl") or 0.0)
            _zero_stale_daily_usage(d)
            results.append(d)
        return results


def update_bot(bot_id: str, updates: dict) -> None:
    """Update bot config and auto-create a version snapshot."""
    with get_db_immediate() as conn:
        existing = conn.execute(
            "SELECT * FROM bot_configs WHERE id = ?", (bot_id,)
        ).fetchone()
        if not existing:
            raise ValueError(f"Bot {bot_id} not found")

        # A mode-only editor save must not invent a new config version or
        # invalidate a replay. Normalize the two forms of empty collection
        # produced by the create and edit forms before comparing settings.
        current = _bot_config_row(existing)
        json_fields = {"session_hours", "locked_pairs", "tools", "web_allowlist", "data_sources", "rule_params"}
        changes = {}
        for key, value in updates.items():
            if key not in current or key in {"id", "created_at", "updated_at", "status", "execution_mode", "live_wallet"}:
                continue
            if current[key] == value or (key in json_fields and not current[key] and not value):
                continue
            if str(current.get("execution_mode") or "").strip().lower() == "live":
                raise ValueError(
                    "This bot is LIVE-armed. Stop it, close any live positions and switch to paper "
                    "before changing its settings. Replay the saved changes before arming it again."
                )
            changes[key] = value
        if not changes:
            return

        # Snapshot current config before update
        version_count = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM bot_config_versions WHERE bot_id = ?",
            (bot_id,),
        ).fetchone()[0]
        # Strip volatile fields so config-history diffs reflect real config
        # changes, not status/timestamp churn.
        snapshot = {
            k: v for k, v in dict(existing).items()
            if k not in ("status", "updated_at")
        }
        conn.execute(
            "INSERT INTO bot_config_versions (bot_id, version, config_snapshot) VALUES (?, ?, ?)",
            (bot_id, version_count + 1, json.dumps(snapshot)),
        )

        set_parts = []
        values = []
        for key, val in changes.items():
            if key in json_fields and val is not None and not isinstance(val, str):
                val = json.dumps(val, allow_nan=False)
            set_parts.append(f"{key} = ?")
            values.append(val)

        set_parts.append("updated_at = ?")
        values.append(_now_utc())
        values.append(bot_id)

        conn.execute(
            f"UPDATE bot_configs SET {', '.join(set_parts)} WHERE id = ?",
            values,
        )

        new_capital = changes.get("capital_allocation")
        capital_changed = (
            new_capital is not None
            and float(new_capital or 0) != float(existing["capital_allocation"] or 0)
        )

    # Re-baseline the drawdown watermark outside the write txn: a lowered
    # starting capital must not falsely trip max-drawdown against the old peak.
    if capital_changed:
        rebase_bot_equity_watermark(bot_id)


def delete_bot(bot_id: str) -> None:
    """Delete a bot. Must be stopped first."""
    with get_db_immediate() as conn:
        status = conn.execute("SELECT status, pid, run_id FROM bot_status WHERE bot_id = ?", (bot_id,)).fetchone()
        if status and (status["status"] == "running" or status["pid"] or status["run_id"]):
            raise ValueError("Cannot delete a running bot. Stop it first.")
        # An entry or restart can arrive between the operator's request and
        # the close sweep. The writer lock also serializes execute_bot_trade.
        if conn.execute(
            """SELECT 1 FROM trades WHERE status = 'OPEN'
               AND (source = ? OR (source = 'bot' AND strategy_id IN (?, ?))) LIMIT 1""",
            (f"bot:{bot_id}", bot_id, f"bot:{bot_id}"),
        ).fetchone():
            raise ValueError("The bot still has open positions. Reconcile and close them before deleting it.")
        conn.execute("DELETE FROM bot_decision_details WHERE bot_id = ?", (bot_id,))
        conn.execute("DELETE FROM bot_decisions WHERE bot_id = ?", (bot_id,))
        conn.execute("DELETE FROM bot_config_versions WHERE bot_id = ?", (bot_id,))
        conn.execute("DELETE FROM bot_status WHERE bot_id = ?", (bot_id,))
        conn.execute("DELETE FROM bot_configs WHERE id = ?", (bot_id,))


def clone_bot(bot_id: str, new_name: str) -> str:
    """Clone a bot config with a new name and ID."""
    bot = get_bot(bot_id)
    if not bot:
        raise ValueError(f"Bot {bot_id} not found")
    config = {k: v for k, v in bot.items() if k not in (
        "id", "created_at", "updated_at", "status", "runtime_status",
        "pid", "last_heartbeat", "started_at", "error_message",
        "llm_calls_today", "consecutive_errors", "run_id",
        "llm_calls_reset_date", "llm_cost_today",
    )}
    config["name"] = new_name
    return create_bot(config)


# ── Bot Status & Runtime ────────────────────────────────────────────


def set_bot_status(
    bot_id: str,
    status: str,
    pid: int | None = None,
    error_message: str | None = None,
) -> None:
    """Update bot runtime status."""
    with get_db() as conn:
        parts = ["status = ?"]
        values: list = [status]
        if pid is not None:
            parts.append("pid = ?")
            values.append(pid)
        if error_message is not None:
            parts.append("error_message = ?")
            values.append(error_message)
        if status == "running":
            parts.append("started_at = ?")
            values.append(_now_utc())
            parts.append("consecutive_errors = 0")
            parts.append("error_message = NULL")
            parts.append("last_heartbeat = ?")
            values.append(_now_utc())
        if status == "stopped":
            parts.append("pid = NULL")
            # A stopped bot has no current run: any process still alive for it
            # sees it no longer owns the bot and exits (see set_bot_run_id).
            parts.append("run_id = NULL")
        values.append(bot_id)
        conn.execute(
            f"UPDATE bot_status SET {', '.join(parts)} WHERE bot_id = ?",
            values,
        )
        conn.execute(
            "UPDATE bot_configs SET status = ? WHERE id = ?",
            (status, bot_id),
        )


def set_bot_run_id(bot_id: str, run_id: str | None) -> None:
    """Record the run that owns this bot. Written by the manager BEFORE it
    spawns the process, so exactly one process ever owns a bot: a runner whose
    run_id no longer matches (a stray copy after a retried Start, a wedged
    process the monitor could not kill) stops on its own."""
    with get_db() as conn:
        conn.execute(
            "UPDATE bot_status SET run_id = ? WHERE bot_id = ?",
            (run_id, bot_id),
        )


def get_bot_run_id(bot_id: str) -> str | None:
    """The run id that currently owns this bot, or None when none does."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT run_id FROM bot_status WHERE bot_id = ?", (bot_id,)
        ).fetchone()
        return (row["run_id"] if row else None) or None


def set_bot_live_wallet(bot_id: str, wallet: str | None) -> None:
    """Preselect the registered wallet for a paper bot, never redirect a live bot."""
    cleaned = str(wallet or "").strip().lower() or None
    with get_db_immediate() as conn:
        row = conn.execute("SELECT execution_mode FROM bot_configs WHERE id = ?", (bot_id,)).fetchone()
        if row is None:
            raise ValueError(f"Bot {bot_id} not found")
        if str(row["execution_mode"] or "").strip().lower() == "live":
            raise ValueError("Bot is LIVE-armed. Switch to paper before changing its wallet.")
        conn.execute(
            "UPDATE bot_configs SET live_wallet = ?, updated_at = ? WHERE id = ?",
            (cleaned, _now_utc(), bot_id),
        )


def paper_test_blocks_orders(settings: object) -> bool:
    """Only an explicitly inactive or absent simulation flag allows real entries."""
    if not isinstance(settings, dict):
        return True
    value = settings.get("paper_test_mode_enabled", False)
    if value is False or (isinstance(value, (int, float)) and value == 0):
        return False
    return not (isinstance(value, str) and value.strip().lower() in {"0", "false", "no", "off", "n"})


def _paper_test_in_snapshot(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM kv WHERE key='forven:settings'").fetchone()
    if row is None:
        return False
    try:
        return paper_test_blocks_orders(json.loads(row["value"]))
    except (TypeError, ValueError):
        return True


def set_bot_execution_mode(
    bot_id: str, mode: str, *, expected_bot: dict | None = None, live_wallet: str | None = None,
) -> None:
    """Change mode and, for an approved live transition, its routing together.

    Recheck ownership, settings and exposure under the writer lock. An edit or
    new run between the gate read and this transaction invalidates the approval.
    """
    normalized = str(mode or "").strip().lower()
    if normalized not in ("paper", "live"):
        raise ValueError(f"invalid execution_mode {mode!r} (expected 'paper' or 'live')")
    with get_db_immediate() as conn:
        row = conn.execute("SELECT * FROM bot_configs WHERE id = ?", (bot_id,)).fetchone()
        if row is None:
            raise ValueError(f"Bot {bot_id} not found")
        status = conn.execute("SELECT status, run_id FROM bot_status WHERE bot_id = ?", (bot_id,)).fetchone()
        if row["status"] == "running" or (status and status["status"] == "running"):
            raise ValueError("Stop the bot before changing its execution mode.")
        position = conn.execute(
            """SELECT 1 FROM trades WHERE source = ? AND status = 'OPEN'
                 AND (? = 'live' OR LOWER(COALESCE(execution_type, 'paper')) = 'live') LIMIT 1""",
            (f"bot:{bot_id}", normalized),
        ).fetchone()
        if position:
            if normalized == "live":
                raise ValueError("Close all open bot positions before arming live execution.")
            raise ValueError("Bot has open LIVE positions. Close them before switching to paper.")
        if normalized == "live" and row["bot_type"] != "ai":
            raise ValueError("This bot type runs on paper only.")
        if normalized == "live" and _paper_test_in_snapshot(conn):
            raise ValueError("Stop paper test mode in the trading desk before arming live execution.")
        if normalized == "live" and expected_bot is not None:
            if not status or status["run_id"]:
                raise ValueError("Stop the bot and confirm the previous run has ended before arming it.")
            if any(expected_bot.get(k) != v for k, v in _bot_config_row(row).items()):
                raise ValueError("The bot changed during approval. Review the saved settings and try again.")
            conn.execute("UPDATE bot_configs SET live_wallet = ? WHERE id = ?", (live_wallet, bot_id))
        conn.execute(
            "UPDATE bot_configs SET execution_mode = ?, updated_at = ? WHERE id = ?",
            (normalized, _now_utc(), bot_id),
        )


def get_bot_status(bot_id: str) -> dict | None:
    """Get runtime status for a bot."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM bot_status WHERE bot_id = ?", (bot_id,)
        ).fetchone()
        return dict(row) if row else None


def bot_daily_pause(message: object) -> bool:
    """Only the three generated AI budget messages are recoverable pauses."""
    return str(message or "").startswith((
        "Daily LLM cap reached:", "Daily AI spend cap reached:", "Daily AI cap reached (auto-resumes",
    ))


def resume_bot_after_daily_cap(bot_id: str, run_id: str) -> bool:
    """Atomically release this run's expired UTC budget pause, preserving its risk state."""
    if not run_id:
        return False
    with get_db_immediate() as conn:
        row = conn.execute(
            """SELECT s.error_message, s.llm_calls_reset_date
               FROM bot_status s JOIN bot_configs c ON c.id = s.bot_id
               WHERE s.bot_id = ? AND s.run_id = ? AND s.status = 'paused'
                 AND s.consecutive_errors < c.max_consecutive_errors""",
            (bot_id, run_id),
        ).fetchone()
        if not row or not bot_daily_pause(row["error_message"]):
            return False
        try:
            day = datetime.strptime(row["llm_calls_reset_date"], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return False
        if day.isoformat() >= _today_utc():
            return False
        conn.execute(
            "UPDATE bot_status SET status='running', error_message=NULL, last_heartbeat=? WHERE bot_id=?",
            (_now_utc(), bot_id),
        )
        conn.execute("UPDATE bot_configs SET status='running' WHERE id=?", (bot_id,))
        return True


def get_running_bots(*, include_paused: bool = False) -> list[dict]:
    """Include paused workers when stopping all processes, never for new decisions."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT s.*, c.name, c.model
               FROM bot_status s
               JOIN bot_configs c ON s.bot_id = c.id
               WHERE s.status = 'running' OR (? AND s.status = 'paused')""",
            (include_paused,),
        ).fetchall()
        return [dict(r) for r in rows]


def heartbeat_bot(bot_id: str, *, run_id: str | None = None) -> bool | None:
    """Record one pulse. Only an explicit ownership mismatch retires a runner.

    Stop waiting for SQLite before the bot's HTTP deadline. A late request
    must never refresh a replacement run or move a newer heartbeat backwards.
    Legacy callers without a run ID keep their original return value.
    """
    if run_id is not None and (not isinstance(run_id, str) or not run_id):
        raise ValueError("Invalid bot run ID")
    try:
        # Pin legacy calls to the run observed before waiting for the writer.
        owner = run_id if run_id is not None else get_bot_run_id(bot_id)
        with get_db_immediate(timeout_seconds=3.0) as conn:
            cursor = conn.execute(
                """UPDATE bot_status SET last_heartbeat=?
                   WHERE bot_id=? AND NULLIF(run_id,'') IS ?
                   AND (run_id IS NULL OR run_id='' OR status IN ('running','paused'))""",
                (_now_utc(), bot_id, owner),
            )
            return None if run_id is None else cursor.rowcount == 1
    except sqlite3.OperationalError as exc:
        if not _is_sqlite_lock_error(exc):
            raise
        log.warning("Bot %s heartbeat missed due to SQLite contention", bot_id)
        return None


def increment_bot_llm_calls(bot_id: str) -> int:
    """Increment daily LLM call counter. Resets if date changed. Returns new count."""
    today = _today_utc()
    with get_db() as conn:
        row = conn.execute(
            "SELECT llm_calls_today, llm_calls_reset_date FROM bot_status WHERE bot_id = ?",
            (bot_id,),
        ).fetchone()
        if not row:
            return 0
        if row["llm_calls_reset_date"] != today:
            conn.execute(
                "UPDATE bot_status SET llm_calls_today = 1, llm_cost_today = 0, "
                "llm_calls_reset_date = ? WHERE bot_id = ?",
                (today, bot_id),
            )
            return 1
        new_count = (row["llm_calls_today"] or 0) + 1
        conn.execute(
            "UPDATE bot_status SET llm_calls_today = ? WHERE bot_id = ?",
            (new_count, bot_id),
        )
        return new_count


def add_bot_llm_cost(bot_id: str, cost_usd: float) -> float:
    """Add an AI call's estimated cost to today's total and return it. Shares
    the call counter's reset date, which increment_bot_llm_calls has already
    moved to today for the call being recorded."""
    today = _today_utc()
    with get_db() as conn:
        row = conn.execute(
            "SELECT llm_cost_today, llm_calls_reset_date FROM bot_status WHERE bot_id = ?",
            (bot_id,),
        ).fetchone()
        if not row:
            return 0.0
        current = float(row["llm_cost_today"] or 0.0) if row["llm_calls_reset_date"] == today else 0.0
        new_total = current + max(float(cost_usd or 0.0), 0.0)
        conn.execute(
            "UPDATE bot_status SET llm_cost_today = ?, llm_calls_reset_date = ? WHERE bot_id = ?",
            (new_total, today, bot_id),
        )
        return new_total


def increment_bot_errors(bot_id: str) -> int:
    """Increment consecutive error count. Returns new count."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT consecutive_errors FROM bot_status WHERE bot_id = ?",
            (bot_id,),
        ).fetchone()
        new_count = ((row["consecutive_errors"] if row else 0) or 0) + 1
        conn.execute(
            "UPDATE bot_status SET consecutive_errors = ? WHERE bot_id = ?",
            (new_count, bot_id),
        )
        return new_count


def reset_bot_errors(bot_id: str) -> None:
    """Reset consecutive error count to 0."""
    with get_db() as conn:
        conn.execute(
            "UPDATE bot_status SET consecutive_errors = 0 WHERE bot_id = ?",
            (bot_id,),
        )


# ── Bot Decisions ───────────────────────────────────────────────────


BOT_DECISION_DETAILS_KEEP = 300


def log_bot_decision(
    bot_id: str,
    event_trigger: dict | None,
    reasoning: str | None,
    action_type: str,
    action_data: dict | None,
    verbosity: str = "standard",
    *,
    run_id: str | None = None,
    cost_usd: float | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    details: dict | None = None,
) -> int | None:
    """Log a bot decision, tagged with the run that made it and its AI cost.

    `details` ({model, prompt, response, parsed, risk_check}) is what the
    decision was shown and answered; it's kept for the newest
    BOT_DECISION_DETAILS_KEEP decisions per bot. Returns the decision id."""
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO bot_decisions
               (bot_id, event_trigger, reasoning, action_type, action_data, verbosity_level,
                run_id, cost_usd, tokens_in, tokens_out)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                bot_id,
                json.dumps(event_trigger) if event_trigger else None,
                reasoning,
                action_type,
                json.dumps(action_data) if action_data else None,
                verbosity,
                run_id,
                cost_usd,
                tokens_in,
                tokens_out,
            ),
        )
        decision_id = cur.lastrowid
        if details and decision_id:
            def _enc(value: object) -> str | None:
                if value is None:
                    return None
                return value if isinstance(value, str) else json.dumps(value, default=str)

            conn.execute(
                """INSERT OR REPLACE INTO bot_decision_details
                   (decision_id, bot_id, model, prompt, response, parsed, risk_check)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    decision_id,
                    bot_id,
                    details.get("model"),
                    _enc(details.get("prompt")),
                    details.get("response"),
                    _enc(details.get("parsed")),
                    _enc(details.get("risk_check")),
                ),
            )
            conn.execute(
                """DELETE FROM bot_decision_details
                    WHERE bot_id = ? AND decision_id < (
                        SELECT decision_id FROM bot_decision_details
                         WHERE bot_id = ? ORDER BY decision_id DESC
                         LIMIT 1 OFFSET ?)""",
                (bot_id, bot_id, BOT_DECISION_DETAILS_KEEP - 1),
            )
        return decision_id


def get_bot_decision(bot_id: str, decision_id: int) -> dict | None:
    """One decision with what it was shown and answered (`details` is None
    when it was logged before details were kept, or pruned since)."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM bot_decisions WHERE bot_id = ? AND id = ?",
            (bot_id, int(decision_id)),
        ).fetchone()
        if not row:
            return None
        detail = conn.execute(
            """SELECT model, prompt, response, parsed, risk_check, created_at
                 FROM bot_decision_details WHERE decision_id = ?""",
            (int(decision_id),),
        ).fetchone()
    d = dict(row)
    for key in ("event_trigger", "action_data"):
        if d.get(key) and isinstance(d[key], str):
            try:
                d[key] = json.loads(d[key])
            except (json.JSONDecodeError, TypeError):
                pass
    if detail:
        det = dict(detail)
        for key in ("prompt", "parsed", "risk_check"):
            if det.get(key) and isinstance(det[key], str):
                try:
                    det[key] = json.loads(det[key])
                except (json.JSONDecodeError, TypeError):
                    pass
        d["details"] = det
    else:
        d["details"] = None
    return d


def get_fleet_decision_digest() -> dict[str, dict]:
    """Per bot: its latest decision's time and type, and its first decision's
    time (for health dots and performance windows), in one query."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT d.bot_id, d.timestamp AS last_decision_at, d.action_type AS last_action_type,
                      f.first_decision_at
                 FROM bot_decisions d
                 JOIN (SELECT bot_id, MAX(id) AS max_id, MIN(timestamp) AS first_decision_at
                         FROM bot_decisions GROUP BY bot_id) f
                   ON d.id = f.max_id"""
        ).fetchall()
    return {str(r["bot_id"]): dict(r) for r in rows}


def get_bot_ai_usage(bot_id: str, recent: int = 50) -> dict:
    """AI spend over all of a bot's decisions, plus its average tokens per call
    over the most recent `recent` priced decisions (for spend projections)."""
    with get_db() as conn:
        total = conn.execute(
            """SELECT COUNT(cost_usd) AS priced_calls, COALESCE(SUM(cost_usd), 0) AS total_cost
                 FROM bot_decisions WHERE bot_id = ?""",
            (bot_id,),
        ).fetchone()
        avg = conn.execute(
            """SELECT AVG(tokens_in) AS avg_in, AVG(tokens_out) AS avg_out, COUNT(*) AS n
                 FROM (SELECT tokens_in, tokens_out FROM bot_decisions
                        WHERE bot_id = ? AND tokens_in IS NOT NULL
                        ORDER BY id DESC LIMIT ?)""",
            (bot_id, int(recent)),
        ).fetchone()
    return {
        "priced_calls": int(total["priced_calls"] or 0),
        "total_cost_usd": float(total["total_cost"] or 0.0),
        "avg_tokens_in": float(avg["avg_in"]) if avg["avg_in"] is not None else None,
        "avg_tokens_out": float(avg["avg_out"]) if avg["avg_out"] is not None else None,
        "sampled_calls": int(avg["n"] or 0),
    }


def get_bot_decisions(bot_id: str, limit: int = 50) -> list[dict]:
    """Get recent decisions for a bot."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT d.*,
                      EXISTS(SELECT 1 FROM bot_decision_details x WHERE x.decision_id = d.id)
                          AS has_details
                 FROM bot_decisions d
                WHERE d.bot_id = ?
                ORDER BY d.id DESC LIMIT ?""",
            (bot_id, limit),
        ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            d["has_details"] = bool(d.get("has_details"))
            for key in ("event_trigger", "action_data"):
                if d.get(key) and isinstance(d[key], str):
                    try:
                        d[key] = json.loads(d[key])
                    except (json.JSONDecodeError, TypeError):
                        pass
            results.append(d)
        return results


# ── Bot Config Versions ─────────────────────────────────────────────


def get_bot_config_versions(bot_id: str) -> list[dict]:
    """Get all config versions for a bot."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT id, bot_id, version, config_snapshot, created_at
               FROM bot_config_versions
               WHERE bot_id = ?
               ORDER BY version DESC""",
            (bot_id,),
        ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            if d.get("config_snapshot") and isinstance(d["config_snapshot"], str):
                try:
                    d["config_snapshot"] = json.loads(d["config_snapshot"])
                except (json.JSONDecodeError, TypeError):
                    pass
            results.append(d)
        return results


# ── Bot Templates ───────────────────────────────────────────────────


def create_bot_template(
    name: str,
    description: str | None,
    config_snapshot: dict,
    is_builtin: bool = False,
) -> str:
    """Create a bot template. Returns template ID."""
    template_id = str(uuid4())
    with get_db() as conn:
        conn.execute(
            """INSERT INTO bot_templates (id, name, description, is_builtin, config_snapshot)
               VALUES (?, ?, ?, ?, ?)""",
            (template_id, name, description, 1 if is_builtin else 0, json.dumps(config_snapshot)),
        )
    return template_id


def list_bot_templates() -> list[dict]:
    """List all bot templates."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM bot_templates ORDER BY is_builtin DESC, created_at DESC"
        ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            if d.get("config_snapshot") and isinstance(d["config_snapshot"], str):
                try:
                    d["config_snapshot"] = json.loads(d["config_snapshot"])
                except (json.JSONDecodeError, TypeError):
                    pass
            results.append(d)
        return results


def get_bot_template(template_id: str) -> dict | None:
    """Get a single bot template."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM bot_templates WHERE id = ?", (template_id,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        if d.get("config_snapshot") and isinstance(d["config_snapshot"], str):
            try:
                d["config_snapshot"] = json.loads(d["config_snapshot"])
            except (json.JSONDecodeError, TypeError):
                pass
        return d


def execute_bot_trade(
    bot_id: str,
    ticker: str,
    direction: str,
    qty: float,
    price: float | None = None,
    reasoning: str | None = None,
    signal_price: float | None = None,
    entry_slippage_bps: float | None = None,
    entry_fee_bps: float | None = None,
    entry_fee_usd: float | None = None,
    stop_loss_price: float | None = None,
    take_profit_price: float | None = None,
    execution_type: str = "paper",
    book: str | None = None,
    risk_pct: float | None = None,
    leverage: float | None = None,
    asset: str | None = None,
    pending_live_entry: bool = False,
    *, _conn: sqlite3.Connection | None = None,
    bot_request_id: str | None = None, bot_requested_ms: int | None = None, requested_pct: float | None = None,
) -> str:
    """Record a bot OPEN trade in the trades table. Returns trade ID.

    Tags the trade with source = bot:{bot_id} for filtering. `price` is the
    actual fill price after slippage; `signal_price` is the pre-slippage
    decision price. Fees are recorded in signal_data so P&L reconciliation
    can deduct them at close.

    execution_type='live' records a REAL order (live_exec places it through
    the sanctioned gate stack): `asset` carries the exchange coin ("BTC")
    while `ticker` stays the bot's pair ("BTC/USDT", kept in signal_data.pair
    so the runner and UI can map the row back to its market-data feed);
    `book`/`risk_pct`/`leverage` mirror what register() needs for the live
    risk budget. For a new live intent, pending_live_entry keeps the signal
    separate from the fill until the scanner persists exchange confirmation.
    """
    with get_db_immediate() if _conn is None else nullcontext(_conn) as conn:
        bot = conn.execute(
            "SELECT name, execution_mode, max_concurrent_positions, live_wallet, bot_type FROM bot_configs WHERE id = ?",
            (bot_id,),
        ).fetchone()
        if bot is None:
            raise ValueError("The bot was deleted. Refresh Bot Factory before retrying.")
        bot_name = bot["name"]
        # NOTE: Bot Factory trades intentionally do NOT carry the strategy-pipeline
        # provenance stamp (data_source / execution_venue=hyperliquid / execution_mode)
        # used on scanner + recovered trades. Bots are a separate, isolated product
        # whose venue/data semantics differ (the trade is already tagged source=bot:{id});
        # stamping the crypto-strategy venue here would be incorrect.
        exec_type = str(execution_type or "paper").strip().lower()
        if exec_type not in ("paper", "live"):
            raise ValueError(f"invalid bot execution_type {execution_type!r}")
        asset_value = str(asset or ticker)
        signal_data: dict = {
            "bot_id": bot_id,
            "bot_name": bot_name,
            "reasoning": reasoning,
        }
        if _paper_test_in_snapshot(conn):
            if pending_live_entry:
                raise ValueError("Stop paper test mode in the trading desk before placing a live order.")
            if exec_type == "paper":
                signal_data["paper_test_simulation"] = True
        if pending_live_entry:
            if bot["bot_type"] != "ai":
                raise ValueError("This bot type runs on paper only.")
            if exec_type != "live" or bot["execution_mode"] != "live":
                raise ValueError("The bot is no longer armed for live orders.")
            if bot["live_wallet"] and bot["live_wallet"] != book:
                raise ValueError("The live wallet changed. Review the bot before retrying.")
            # A concurrent request may have reserved the final slot while
            # the caller checked the account. Recheck before reserving ours.
            existing = conn.execute(
                "SELECT signal_data FROM trades WHERE source = ? AND status = 'OPEN'", (f"bot:{bot_id}",),
            ).fetchall()
            if len(existing) >= int(bot["max_concurrent_positions"] or 0):
                raise ValueError("The bot is at its maximum number of open positions.")
            for position in existing:
                previous = json.loads(position["signal_data"] or "{}")
                if not isinstance(previous, dict) or _bot_entry_pending(previous):
                    raise ValueError("Wait for the previous entry to reconcile before opening another position.")
            signal_data["entry_finalization_state"] = "order_pending"
            if bot_request_id:
                signal_data.update(bot_request_id=bot_request_id, bot_requested_ms=bot_requested_ms,
                                   bot_requested_pct=requested_pct)
        if asset_value != ticker:
            signal_data["pair"] = ticker
        if entry_fee_bps is not None:
            signal_data["entry_fee_bps"] = float(entry_fee_bps)
        if entry_fee_usd is not None:
            signal_data["entry_fee_usd"] = float(entry_fee_usd)
        if stop_loss_price is not None:
            signal_data["stop_loss_price"] = float(stop_loss_price)
        if take_profit_price is not None:
            signal_data["take_profit_price"] = float(take_profit_price)
        sig_price = signal_price if signal_price is not None else price
        # ISO-7: the shared "E" counter can fall behind the real trade ids (rows
        # inserted out-of-band), handing back an already-used id. A PK collision
        # is not a real duplicate, so retry with a fresh id; only a genuine
        # duplicate OPEN (idx_trades_unique_open) propagates to the caller.
        last_exc: sqlite3.IntegrityError | None = None
        for _attempt in range(64):
            trade_id = next_container_id(conn, "E")
            try:
                conn.execute(
                    """INSERT INTO trades
                    (id, strategy, strategy_name, strategy_id, asset, symbol, direction,
                     entry_price, signal_entry_price, fill_entry_price, entry_slippage_bps,
                     size, risk_pct, leverage, status, execution_type, book, source,
                     signal_data, opened_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?)""",
                    (
                        trade_id,
                        f"bot:{bot_id}",
                        bot_name,
                        f"bot:{bot_id}",
                        asset_value,
                        ticker,
                        direction.lower(),
                        price or 0,
                        sig_price or 0,
                        None if pending_live_entry else (price or 0),
                        float(entry_slippage_bps) if entry_slippage_bps is not None else None,
                        qty,
                        float(risk_pct) if risk_pct is not None else None,
                        float(leverage) if leverage is not None else None,
                        exec_type,
                        book,
                        f"bot:{bot_id}",
                        json.dumps(signal_data),
                        _now_utc(),
                    ),
                )
                return trade_id
            except sqlite3.IntegrityError as exc:
                if "idx_trades_unique_open" in str(exc):
                    raise
                last_exc = exc
                continue
        raise RuntimeError(
            f"could not allocate a free trade id for bot {bot_id} {ticker} after 64 attempts: {last_exc}"
        )


def close_bot_trade(
    trade_id: str,
    exit_price: float,
    *,
    signal_exit_price: float | None = None,
    exit_slippage_bps: float | None = None,
    exit_fee_bps: float | None = None,
    exit_fee_usd: float | None = None,
    reason: str | None = None,
    closed_at: str | None = None,
) -> dict | None:
    """Close an OPEN bot trade: sets status=CLOSED, exit_price, P&L, and
    deducts entry+exit fees from pnl_usd. Returns the close result dict
    from `close_trade_record` (with fee-adjusted pnl_usd) or None if missing.
    """
    from forven.trade_state import close_trade_record

    extra: dict = {}
    if exit_fee_bps is not None:
        extra["exit_fee_bps"] = float(exit_fee_bps)
    if exit_fee_usd is not None:
        extra["exit_fee_usd"] = float(exit_fee_usd)

    result = close_trade_record(
        trade_id,
        exit_price=float(exit_price),
        signal_exit_price=signal_exit_price if signal_exit_price is not None else exit_price,
        close_reason=reason,
        close_price_source="bot_runner",
        extra_signal_data=extra or None,
        closed_at=closed_at,
        only_if_open=True,
    )
    if not result or not result.get("updated"):
        return result

    # Deduct entry + exit fees from realized P&L. close_trade_record stores
    # the gross P&L; bot paper trading subtracts both legs' fees so that
    # realized_pnl reflects what the strategy actually netted.
    pnl_usd = result.get("pnl_usd")
    if pnl_usd is None:
        return result

    signal_data = result.get("signal_data") or {}
    entry_fee = float(signal_data.get("entry_fee_usd") or 0)
    exit_fee = float(exit_fee_usd or 0)
    total_fees = entry_fee + exit_fee

    if total_fees > 0:
        adjusted = float(pnl_usd) - total_fees
        entry = result.get("entry_price") or 0
        size = 0.0
        try:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT size FROM trades WHERE id = ?", (trade_id,)
                ).fetchone()
            if row:
                size = abs(float(row["size"] or 0))
        except Exception:
            pass

        adjusted_pct = None
        if entry and size:
            # P&L % is expressed against notional at entry so fees are visible.
            adjusted_pct = (adjusted / (entry * size)) * 100 if entry * size else None

        signal_data["gross_pnl_usd"] = float(pnl_usd)
        signal_data["total_fees_usd"] = total_fees

        with get_db() as conn:
            conn.execute(
                """UPDATE trades
                       SET pnl = ?, pnl_usd = ?, pnl_pct = ?, signal_data = ?
                     WHERE id = ?""",
                (
                    round(adjusted, 4),
                    round(adjusted, 4),
                    round(adjusted_pct, 6) if adjusted_pct is not None else result.get("pnl_pct"),
                    json.dumps(signal_data),
                    trade_id,
                ),
            )

        result["pnl_usd"] = adjusted
        result["gross_pnl_usd"] = float(pnl_usd)
        result["total_fees_usd"] = total_fees
        result["signal_data"] = signal_data

    # Rebuild the bot's realized_pnl from the closed-trade ledger. The close
    # choke-point (close_trade_record) already reconciled with the GROSS P&L;
    # the fee adjustment above changed this trade's pnl_usd, so reconcile again
    # to land on the net. Ledger-derived (not incremental) so replays, crashes,
    # and out-of-band closes can never double-count or drop P&L.
    bot_realized = _reconcile_bot_realized_pnl_for_trade(trade_id)
    if bot_realized is not None:
        result["bot_realized_pnl"] = bot_realized
    return result


def _reconcile_bot_realized_pnl_for_trade(trade_id: str) -> float | None:
    """Rebuild the owning bot's realized_pnl from the ledger, deriving the
    bot_id from the trade's source ('bot:{id}'). Returns the new realized_pnl,
    or None when the trade is not a Bot Factory trade (no bot to credit)."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT source FROM trades WHERE id = ?", (trade_id,)
        ).fetchone()
    src = str((row["source"] if row else "") or "")
    if not src.startswith("bot:"):
        return None
    return reconcile_bot_realized_pnl(src.split(":", 1)[1])


def accrue_bot_funding(bot_id: str, funding_delta: float) -> float | None:
    """Book a funding accrual to a bot's realized_pnl atomically.

    `funding_delta` is a COST (positive reduces realized_pnl, matching the
    runner's perp convention). The cumulative cost is tracked separately in
    `funding_accrued` so startup reconcile can rebuild
    realized_pnl = closed-trade-ledger - funding_accrued. Returns the new
    realized_pnl, or None if the bot has no status row.
    """
    if not funding_delta:
        state = get_bot_equity_state(bot_id)
        return float(state["realized_pnl"]) if state and state.get("realized_pnl") is not None else None
    with get_db() as conn:
        row = conn.execute(
            "SELECT realized_pnl, funding_accrued FROM bot_status WHERE bot_id = ?",
            (bot_id,),
        ).fetchone()
        if not row:
            return None
        new_realized = float(row["realized_pnl"] or 0.0) - float(funding_delta)
        new_funding = float(row["funding_accrued"] or 0.0) + float(funding_delta)
        conn.execute(
            "UPDATE bot_status SET realized_pnl = ?, funding_accrued = ? WHERE bot_id = ?",
            (new_realized, new_funding, bot_id),
        )
        return new_realized


def reconcile_bot_realized_pnl(bot_id: str) -> float:
    """Rebuild a bot's realized_pnl from the closed-trade ledger plus cumulative
    funding, write it back, and return it. Called on bot startup so the equity
    that drives the max-drawdown gate can never silently drift from the trade
    list (crash windows, orphan-reconcile closes, etc. all self-heal)."""
    source = f"bot:{bot_id}"
    with get_db() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(pnl_usd), 0) AS s FROM trades "
            "WHERE source = ? AND status = 'CLOSED'",
            (source,),
        ).fetchone()
        ledger = float(row["s"] or 0.0) if row else 0.0
        frow = conn.execute(
            "SELECT funding_accrued FROM bot_status WHERE bot_id = ?", (bot_id,)
        ).fetchone()
        funding = float((frow["funding_accrued"] if frow else 0) or 0.0)
        realized = ledger - funding
        conn.execute(
            "UPDATE bot_status SET realized_pnl = ? WHERE bot_id = ?",
            (realized, bot_id),
        )
        return realized


def rebase_bot_equity_watermark(bot_id: str) -> None:
    """Clear the peak-equity watermark (re-baselines on next startup) without
    touching realized_pnl. Called when capital_allocation changes so a lowered
    starting capital doesn't falsely trip the max-drawdown gate against a stale
    higher watermark."""
    with get_db() as conn:
        conn.execute(
            "UPDATE bot_status SET peak_equity = NULL, equity_state_started_at = ? "
            "WHERE bot_id = ?",
            (_now_utc(), bot_id),
        )


def get_followed_trade_history(
    strategy_id: str, *, window: tuple[str, str] | None = None,
) -> list[dict]:
    """Confirmed strategy lots, currently open or overlapping a replay window."""
    params = [strategy_id]
    condition = "status = 'OPEN' AND closed_at IS NULL"
    if window is not None:
        start, end = window
        condition = """julianday(opened_at) < julianday(?)
            AND ((status = 'OPEN' AND closed_at IS NULL)
                 OR (status = 'CLOSED' AND julianday(closed_at) > julianday(?)
                     AND julianday(closed_at) > julianday(opened_at)))"""
        params.extend((end, start))
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT asset, direction, opened_at, closed_at, signal_data, execution_type,
                       entry_price, fill_entry_price, size
                  FROM trades
                 WHERE strategy_id = ? AND {condition}
                   AND LOWER(TRIM(COALESCE(source, ''))) <> 'bot'
                   AND TRIM(COALESCE(source, '')) NOT LIKE 'bot:%'
                   AND execution_type IN ('paper', 'paper_challenger', 'live')""",
            params,
        ).fetchall()

    confirmed = []
    for row in rows:
        try:
            signal = json.loads(row["signal_data"] or "{}")
        except (ValueError, TypeError):
            continue
        if (not isinstance(signal, dict) or _bot_entry_pending(signal)
                or signal.get("paper_test_simulation") or signal.get("forced_test_signal")):
            continue
        # An intent's reference price cannot substitute for a venue fill.
        # Legacy local paper lots stored their modeled price in entry_price.
        raw_price = row["fill_entry_price"]
        if raw_price is None and row["execution_type"] == "paper":
            raw_price = row["entry_price"]
        # Reject corrupt SQLite values before exposing the lot to a worker.
        # Both REAL columns can still contain text in pre-migration profiles.
        if not all(isinstance(value, (float, int)) and 0 < value < float("inf")
                   for value in (raw_price, row["size"])):
            continue
        try:
            datetime.fromisoformat(row["opened_at"])
            if row["closed_at"] is not None:
                datetime.fromisoformat(row["closed_at"])
        except (TypeError, ValueError):
            continue
        direction = str(row["direction"]).strip().lower()
        if direction not in ("long", "short"):
            continue
        lot = {"asset": row["asset"], "direction": direction, "opened_at": row["opened_at"]}
        if window is not None:
            lot["closed_at"] = row["closed_at"]
        confirmed.append(lot)
    return confirmed


def get_open_followed_trades(strategy_id: str) -> list[dict]:
    """Return only the public fields a signal follower needs for its strategy."""
    return get_followed_trade_history(strategy_id)


def get_recent_strategy_signals(coins: list[str], since: str) -> list[dict]:
    """Recent entry/exit signals of paper and live strategies on these coins."""
    if not coins:
        return []
    marks = ",".join("?" for _ in coins)
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT r.strategy_id, r.symbol, r.signal_type, r.ts, r.price,
                       s.name, s.display_name, s.status
                FROM scanner_signal_results r
                JOIN strategies s ON s.id = r.strategy_id
                WHERE r.matched = 1 AND r.signal_type IN ('entry', 'exit')
                  AND r.ts >= ? AND UPPER(r.symbol) IN ({marks})
                  AND s.status IN ('paper', 'live_graduated')
                ORDER BY r.ts DESC LIMIT 200""",
            (since, *coins),
        ).fetchall()
    return [dict(r) for r in rows]


def _bot_entry_pending(signal: dict) -> bool:
    return bool(
        signal.get("pending_open_reconcile") or signal.get("fill_persistence_failed")
        or signal.get("entry_finalization_state") in ("order_pending", "reconcile_required")
    )


def get_open_bot_positions(bot_id: str) -> list[dict]:
    """Return OPEN trades for this bot, shaped like the in-memory position dicts
    the runner uses: {trade_id, ticker, direction, qty, entry_price, ...}.
    """
    source = f"bot:{bot_id}"
    with get_db() as conn:
        rows = conn.execute(
            """SELECT id, asset, symbol, direction, size, entry_price,
                      fill_entry_price, signal_entry_price, signal_data, opened_at,
                      execution_type
                 FROM trades
                WHERE source = ? AND status = 'OPEN'
             ORDER BY opened_at ASC""",
            (source,),
        ).fetchall()
        positions: list[dict] = []
        for r in rows:
            d = dict(r)
            sig = d.get("signal_data")
            if sig and isinstance(sig, str):
                try:
                    sig = json.loads(sig)
                except (json.JSONDecodeError, TypeError):
                    sig = {}
            sig = sig if isinstance(sig, dict) else {}
            entry = d.get("fill_entry_price") or d.get("entry_price") or d.get("signal_entry_price") or 0
            positions.append({
                "trade_id": d["id"],
                # Live rows store the exchange coin in `asset` ("BTC") and keep
                # the bot's market-data pair ("BTC/USDT") in signal_data.pair —
                # the runner keys its snapshot/decisions by pair, so prefer it.
                "ticker": sig.get("pair") or d.get("asset") or d.get("symbol"),
                "asset": d.get("asset"),
                "direction": d.get("direction") or "long",
                "qty": d.get("size") or 0,
                "entry_price": entry,
                "pending_open_reconcile": _bot_entry_pending(sig),
                # No live mark is persisted in the DB (the runner marks to market
                # in-process), so expose None rather than echoing entry as a
                # fake-flat "current" price. The runner handles None safely and
                # refreshes on its next tick; the API layer attaches the daemon's
                # mark snapshot before serving to the UI.
                "current_price": None,
                "stop_loss_price": sig.get("stop_loss_price"),
                "take_profit_price": sig.get("take_profit_price"),
                "entry_fee_usd": float(sig.get("entry_fee_usd") or 0),
                "opened_at": d.get("opened_at"),
                "execution_type": str(d.get("execution_type") or "paper").lower(),
            })
        return positions


def get_bot_equity_state(bot_id: str) -> dict | None:
    """Return {realized_pnl, peak_equity, equity_state_started_at, funding_accrued} or None."""
    with get_db() as conn:
        row = conn.execute(
            """SELECT realized_pnl, peak_equity, equity_state_started_at, funding_accrued
                 FROM bot_status WHERE bot_id = ?""",
            (bot_id,),
        ).fetchone()
        return dict(row) if row else None


def update_bot_equity_state(
    bot_id: str,
    *,
    realized_pnl: float | None = None,
    peak_equity: float | None = None,
    started_at: str | None = None,
) -> None:
    """Persist realized P&L and peak equity watermark across bot restarts."""
    parts: list[str] = []
    values: list = []
    if realized_pnl is not None:
        parts.append("realized_pnl = ?")
        values.append(float(realized_pnl))
    if peak_equity is not None:
        parts.append("peak_equity = ?")
        values.append(float(peak_equity))
    if started_at is not None:
        parts.append("equity_state_started_at = ?")
        values.append(started_at)
    if not parts:
        return
    values.append(bot_id)
    with get_db() as conn:
        conn.execute(
            f"UPDATE bot_status SET {', '.join(parts)} WHERE bot_id = ?",
            values,
        )


def reset_bot_equity_state(bot_id: str) -> None:
    """Reset realized P&L and peak-equity watermark to fresh state."""
    with get_db() as conn:
        conn.execute(
            """UPDATE bot_status
                  SET realized_pnl = 0,
                      peak_equity = NULL,
                      equity_state_started_at = ?
                WHERE bot_id = ?""",
            (_now_utc(), bot_id),
        )


def reconcile_orphaned_bot_trades(
    *,
    active_bot_ids: set[str] | None = None,
    dry_run: bool = False,
) -> list[dict]:
    """Close OPEN bot trades whose owning bot is not live.

    A trade is orphaned when source='bot:{id}' and status='OPEN' but the
    bot is not in `active_bot_ids` — either because it was deleted, the
    config is gone, or the manager is not going to respawn it. Closes at
    the last recorded entry price (zero-P&L) with close_reason='orphan'
    so the trade no longer lingers as phantom exposure in the UI.

    PAPER rows only: a LIVE bot trade mirrors a REAL exchange position, and
    ghost-closing it locally would strand that position untracked (and
    fabricate a zero-P&L close). Live bot rows are the exchange reconciler's
    job, exactly like strategy live trades.

    Returns a list of {trade_id, bot_id, ticker, action} dicts. When
    `dry_run=True`, returns what *would* close without modifying anything.
    """
    active = active_bot_ids or set()
    with get_db() as conn:
        rows = conn.execute(
            """SELECT id, source, asset, symbol, entry_price, fill_entry_price,
                      signal_entry_price, size, direction, execution_type
                 FROM trades
                WHERE status = 'OPEN' AND source LIKE 'bot:%'"""
        ).fetchall()

        reports: list[dict] = []
        for row in rows:
            src = row["source"] or ""
            if not src.startswith("bot:"):
                continue
            if str(row["execution_type"] or "").strip().lower() == "live":
                continue  # real exchange position — reconciler-owned, never ghost-close
            bot_id = src.split(":", 1)[1]
            if bot_id in active:
                continue

            ticker = row["asset"] or row["symbol"]
            entry = (
                row["fill_entry_price"]
                or row["entry_price"]
                or row["signal_entry_price"]
                or 0
            )

            reports.append({
                "trade_id": row["id"],
                "bot_id": bot_id,
                "ticker": ticker,
                "entry_price": float(entry or 0),
                "size": float(row["size"] or 0),
                "direction": row["direction"],
                "action": "would_close" if dry_run else "closed",
            })

    if dry_run:
        return reports

    # Use close_bot_trade so fees/signal_data handling is consistent. A
    # zero-movement close (exit = entry) produces ~0 gross P&L; fees still
    # apply per the stored config at open time.
    for rep in reports:
        try:
            close_bot_trade(
                rep["trade_id"],
                exit_price=rep["entry_price"] or 0.0,
                reason="orphan_reconcile",
            )
        except Exception as e:
            rep["action"] = "close_failed"
            rep["error"] = str(e)
    return reports


def close_open_bot_trades(bot_id: str, reason: str = "bot_deleted") -> list[str]:
    """Close every OPEN PAPER trade for a single bot at its entry price (≈0 gross
    P&L, minus fees). Used on delete so the bot's positions don't linger as
    phantom exposure once its config — and attribution — is gone. Live rows are
    excluded — the delete path refuses to run while real positions are open."""
    source = f"bot:{bot_id}"
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, fill_entry_price, entry_price, signal_entry_price "
            "FROM trades WHERE source = ? AND status = 'OPEN' "
            "AND LOWER(TRIM(COALESCE(execution_type, 'paper'))) = 'paper'",
            (source,),
        ).fetchall()
        targets = [
            (
                r["id"],
                (r["fill_entry_price"] or r["entry_price"] or r["signal_entry_price"] or 0),
            )
            for r in rows
        ]
    closed: list[str] = []
    for tid, entry in targets:
        try:
            result = close_bot_trade(tid, exit_price=float(entry or 0), reason=reason)
            if result and result.get("updated"):
                closed.append(tid)
        except Exception as e:
            log.warning("Failed to close bot trade %s on delete: %s", tid, e)
    return closed


def get_bot_trade_stats(bot_id: str) -> dict:
    """Aggregate stats over ALL of a bot's trades (not just the last N), so the
    UI can show honest totals/win-rate instead of a capped recent slice."""
    source = f"bot:{bot_id}"
    with get_db() as conn:
        row = conn.execute(
            """SELECT
                 COUNT(*) AS total,
                 SUM(CASE WHEN status = 'OPEN' THEN 1 ELSE 0 END) AS open_count,
                 SUM(CASE WHEN status = 'CLOSED' THEN 1 ELSE 0 END) AS closed_count,
                 SUM(CASE WHEN status = 'CLOSED' AND COALESCE(pnl_usd, 0) > 0 THEN 1 ELSE 0 END) AS wins,
                 SUM(CASE WHEN status = 'CLOSED' AND COALESCE(pnl_usd, 0) < 0 THEN 1 ELSE 0 END) AS losses,
                 SUM(CASE WHEN status = 'CLOSED' THEN COALESCE(pnl_usd, 0) ELSE 0 END) AS total_pnl_usd,
                 MAX(CASE WHEN status = 'CLOSED' THEN pnl_usd END) AS best_pnl_usd,
                 MIN(CASE WHEN status = 'CLOSED' THEN pnl_usd END) AS worst_pnl_usd
               FROM trades WHERE source = ?""",
            (source,),
        ).fetchone()
    d = dict(row) if row else {}
    closed = int(d.get("closed_count") or 0)
    wins = int(d.get("wins") or 0)
    return {
        "bot_id": bot_id,
        "total": int(d.get("total") or 0),
        "open_count": int(d.get("open_count") or 0),
        "closed_count": closed,
        "wins": wins,
        "losses": int(d.get("losses") or 0),
        "win_rate": (wins / closed) if closed else 0.0,
        "total_pnl_usd": float(d.get("total_pnl_usd") or 0.0),
        "best_pnl_usd": float(d.get("best_pnl_usd") or 0.0),
        "worst_pnl_usd": float(d.get("worst_pnl_usd") or 0.0),
    }


def get_bot_trade_ledger(bot_id: str) -> list[dict]:
    """Every trade a bot made, oldest first, in the shape performance and
    chart views need: pair, side, size, prices, net P&L and fees."""
    source = f"bot:{bot_id}"
    with get_db() as conn:
        rows = conn.execute(
            """SELECT id, asset, symbol, direction, size, entry_price, fill_entry_price,
                      exit_price, fill_exit_price, status, pnl_usd, opened_at, closed_at,
                      signal_data
                 FROM trades
                WHERE source = ?
             ORDER BY opened_at ASC""",
            (source,),
        ).fetchall()
    ledger: list[dict] = []
    for r in rows:
        d = dict(r)
        sig = d.get("signal_data")
        if sig and isinstance(sig, str):
            try:
                sig = json.loads(sig)
            except (json.JSONDecodeError, TypeError):
                sig = {}
        sig = sig if isinstance(sig, dict) else {}
        ledger.append({
            "id": d["id"],
            "pair": sig.get("pair") or d.get("symbol") or d.get("asset"),
            "direction": d.get("direction") or "long",
            "size": float(d.get("size") or 0),
            "entry_price": d.get("fill_entry_price") or d.get("entry_price"),
            "exit_price": d.get("fill_exit_price") or d.get("exit_price"),
            "status": d.get("status"),
            "pnl_usd": float(d["pnl_usd"]) if d.get("pnl_usd") is not None else None,
            "opened_at": d.get("opened_at"),
            "closed_at": d.get("closed_at"),
            "fees_usd": float(sig.get("entry_fee_usd") or 0) + float(sig.get("exit_fee_usd") or 0),
        })
    return ledger


def get_bot_trade_events_since(since: str, until: str | None = None) -> list[dict]:
    """Bot trades opened or closed in (since, until], oldest first, one row per
    event ({bot_id, id, event: opened|closed, pair, direction, prices, pnl})."""
    until = until or "9999"
    with get_db() as conn:
        rows = conn.execute(
            """SELECT id, source, direction, entry_price, fill_entry_price, exit_price,
                      fill_exit_price, pnl_usd, opened_at, closed_at, status, asset, symbol,
                      signal_data
                 FROM trades
                WHERE source LIKE 'bot:%'
                  AND ((opened_at > ? AND opened_at <= ?) OR (closed_at > ? AND closed_at <= ?))""",
            (since, until, since, until),
        ).fetchall()
    events: list[dict] = []
    for r in rows:
        d = dict(r)
        sig = d.get("signal_data")
        if sig and isinstance(sig, str):
            try:
                sig = json.loads(sig)
            except (json.JSONDecodeError, TypeError):
                sig = {}
        sig = sig if isinstance(sig, dict) else {}
        base = {
            "bot_id": str(d["source"]).split(":", 1)[1],
            "id": d["id"],
            "pair": sig.get("pair") or d.get("symbol") or d.get("asset"),
            "direction": d.get("direction") or "long",
            "entry_price": d.get("fill_entry_price") or d.get("entry_price"),
        }
        if d.get("opened_at") and since < d["opened_at"] <= until:
            events.append({**base, "event": "opened", "at": d["opened_at"]})
        if d.get("closed_at") and since < d["closed_at"] <= until:
            events.append({
                **base, "event": "closed", "at": d["closed_at"],
                "exit_price": d.get("fill_exit_price") or d.get("exit_price"),
                "pnl_usd": d.get("pnl_usd"),
            })
    events.sort(key=lambda e: e["at"])
    return events


def get_bot_trades(bot_id: str, limit: int = 50) -> list[dict]:
    """Get trades executed by a specific bot."""
    source = f"bot:{bot_id}"
    with get_db() as conn:
        rows = conn.execute(
            """SELECT id, strategy_name, asset, symbol, direction, size, entry_price,
                      exit_price, status, pnl, pnl_pct, opened_at, closed_at, source,
                      signal_data
               FROM trades
               WHERE source = ?
               ORDER BY opened_at DESC LIMIT ?""",
            (source, limit),
        ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            if d.get("signal_data") and isinstance(d["signal_data"], str):
                try:
                    d["signal_data"] = json.loads(d["signal_data"])
                except (json.JSONDecodeError, TypeError):
                    pass
            results.append(d)
        return results


def delete_bot_template(template_id: str) -> None:
    """Delete a bot template. Cannot delete built-in templates."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT is_builtin FROM bot_templates WHERE id = ?", (template_id,)
        ).fetchone()
        if not row:
            raise ValueError(f"Template {template_id} not found")
        if row["is_builtin"]:
            raise ValueError("Cannot delete built-in templates")
        conn.execute("DELETE FROM bot_templates WHERE id = ?", (template_id,))


# ── Bot replays (Bot Factory phase 4) ─────────────────────────────────

_REPLAY_JSON_FIELDS = ("config", "summary", "curve", "benchmark", "trades")


def create_bot_replay(
    *,
    bot_id: str | None,
    config: dict,
    window_start: str,
    window_end: str,
    template_id: str | None = None,
    arena_id: str | None = None,
) -> str:
    replay_id = f"RP{uuid4().hex[:10]}"
    with get_db() as conn:
        conn.execute(
            """INSERT INTO bot_replays (id, bot_id, template_id, arena_id, status, config,
                   window_start, window_end)
               VALUES (?, ?, ?, ?, 'running', ?, ?, ?)""",
            (replay_id, bot_id, template_id, arena_id, json.dumps(config, default=str),
             window_start, window_end),
        )
    return replay_id


def finish_bot_replay(replay_id: str, *, result: dict | None = None, error: str | None = None) -> None:
    result = result or {}
    with get_db() as conn:
        conn.execute(
            """UPDATE bot_replays SET status = ?, error = ?, summary = ?, curve = ?, benchmark = ?,
                   trades = ?, finished_at = ? WHERE id = ? AND status = 'running'""",
            (
                "failed" if error else "done", error,
                json.dumps(result.get("summary"), allow_nan=False) if result.get("summary") is not None else None,
                json.dumps(result.get("curve"), allow_nan=False) if result.get("curve") is not None else None,
                json.dumps(result.get("benchmark"), allow_nan=False) if result.get("benchmark") is not None else None,
                json.dumps(result.get("trades"), allow_nan=False) if result.get("trades") is not None else None,
                _now_utc(), replay_id,
            ),
        )


def _replay_row(row: sqlite3.Row, *, full: bool) -> dict:
    out = dict(row)
    for key in _REPLAY_JSON_FIELDS:
        if key in out and isinstance(out[key], str):
            try:
                out[key] = json.loads(out[key])
            except (TypeError, ValueError):
                out[key] = None
    if not full:
        for key in ("curve", "benchmark", "trades", "config"):
            out.pop(key, None)
    return out


def get_bot_replay(replay_id: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM bot_replays WHERE id = ?", (replay_id,)).fetchone()
    return _replay_row(row, full=True) if row else None


def get_bot_live_gate_evidence(bot_id: str) -> dict:
    """Read the bot, its forward record and latest completed replay in one snapshot.

    Keep charts, model traces and old config snapshots out of the live gate.
    """
    with get_db() as conn:
        conn.execute("BEGIN")
        bot = conn.execute(
            """SELECT c.*, s.funding_accrued FROM bot_configs c
               LEFT JOIN bot_status s ON s.bot_id = c.id WHERE c.id = ?""", (bot_id,),
        ).fetchone()
        if bot is None:
            raise LookupError(f"Bot {bot_id} not found")
        changed = conn.execute(
            """SELECT created_at FROM bot_config_versions WHERE bot_id = ?
                 ORDER BY version DESC LIMIT 1""", (bot_id,),
        ).fetchone()
        latest = conn.execute(
            """SELECT status, config, summary, created_at, window_start, window_end
                 FROM bot_replays WHERE bot_id = ? AND status = 'done'
                 ORDER BY created_at DESC, rowid DESC LIMIT 1""", (bot_id,),
        ).fetchone()
        test_mode = _paper_test_in_snapshot(conn)
        # Project the evidence flags, never the bot's private decision text.
        # NULL indicates an invalid payload, so it cannot silently hide a loss.
        trades = conn.execute(
            """SELECT status, pnl_usd, opened_at, execution_type,
                      CASE WHEN signal_data IS NULL OR TRIM(signal_data) = '' THEN 0
                           WHEN json_valid(signal_data) THEN
                             CASE WHEN json_type(signal_data) = 'object' THEN
                               COALESCE(json_extract(signal_data, '$.paper_test_simulation'), 0) != 0 OR
                               COALESCE(json_extract(signal_data, '$.forced_test_signal'), 0) != 0
                             END
                      END AS test_signal
               FROM trades WHERE source = ?""", (f"bot:{bot_id}",),
        ).fetchall()
    return {
        "paper_test_active": test_mode,
        "current_config": _bot_config_row(bot),
        "settings_changed_at": changed["created_at"] if changed else bot["created_at"],
        "funding_accrued": bot["funding_accrued"],
        "ledger": [dict(t) for t in trades],
        "replays": [_replay_row(latest, full=True)] if latest else [],
    }


def list_bot_replays(
    *, bot_id: str | None = None, template_id: str | None = None, arena_id: str | None = None, limit: int = 20,
) -> list[dict]:
    clauses, args = [], []
    for column, value in (("bot_id", bot_id), ("template_id", template_id), ("arena_id", arena_id)):
        if value is not None:
            clauses.append(f"{column} = ?")
            args.append(value)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT id, bot_id, template_id, arena_id, status, error, window_start, window_end,
                       summary, created_at, finished_at
                  FROM bot_replays {where} ORDER BY created_at DESC, rowid DESC LIMIT ?""",
            (*args, int(limit)),
        ).fetchall()
    return [_replay_row(r, full=False) for r in rows]


def get_replay_cached_answer(prompt_hash: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT response FROM bot_replay_cache WHERE prompt_hash = ?", (prompt_hash,)
        ).fetchone()
    return dict(row) if row else None


def store_replay_answer(prompt_hash: str, model: str, response: str) -> None:
    with get_db() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO bot_replay_cache (prompt_hash, model, response)
               VALUES (?, ?, ?)""",
            (prompt_hash, model, response),
        )
