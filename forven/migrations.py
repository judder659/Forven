"""Versioned, named schema migrations with explicit tracking.

H-D3: the legacy _run_migrations() in db.py handles the schema up to
SCHEMA_VERSION=20 in an idempotent ad-hoc style (ALTER TABLE ADD COLUMN,
backfills, one-off data normalisation). That function stays as-is — it is
idempotent and battle-tested. New schema changes SHOULD NOT grow that
function further; instead, register them here as discrete named
migrations so:

  * each migration is applied exactly once per database
  * the `schema_migrations` table records which migrations ran and when
  * operators can answer "did migration X apply?" with a single SELECT
  * developers can add a migration by appending one entry to MIGRATIONS

Usage (called once from db.init_db after legacy migrations):

    from forven.migrations import apply_pending
    apply_pending(conn)

To add a new migration, append to MIGRATIONS. Names are immutable — once
a name is in the list and has been applied on any live database, do not
rename or reorder that entry. If a migration needs to be fixed, add a new
migration that corrects it.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from forven.portfolio.scanner_reporting import install as _install_scanner_reporting
from forven.portfolio.schema import install as _install_portfolio
from forven.strategy_references import saved_reference_id

log = logging.getLogger("forven.migrations")


@dataclass(frozen=True)
class Migration:
    """A single named schema migration.

    name: a short, stable identifier (e.g. "2026_04_add_strategy_risk_tier").
          Must be globally unique and never change once deployed.
    up:   a callable that mutates the given connection. MUST be idempotent
          (e.g. use CREATE TABLE IF NOT EXISTS, INSERT OR IGNORE) so a
          half-applied migration can safely re-run after crash recovery.
    """

    name: str
    up: Callable[[sqlite3.Connection], None]


def _linked_ids(conn: sqlite3.Connection, keys: set[str], *, lab: bool = False) -> set[str]:
    """Find references outside the two report tables that may move with a template.

    Operational tables also use plain-text owners (notably probation and
    approvals). Include declared foreign keys under any name so a newer
    extension cannot lose rows to a cascading delete or key update.
    """
    if not keys:
        return set()
    refs = conn.execute(
        """SELECT m.name, fk."from" FROM sqlite_master m, pragma_foreign_key_list(m.name) fk
           WHERE m.type='table' AND lower(fk."table")='strategies'
           UNION
           SELECT m.name, c.name FROM sqlite_master m, pragma_table_info(m.name) c
           WHERE m.type='table' AND (
               lower(c.name) GLOB '*strategy_id' OR lower(c.name)='strategy'
               OR (m.name='approvals' AND c.name='target_id')
           )"""
    ).fetchall()
    protected: set[str] = set()
    values = sorted(keys)
    for table, column in refs:
        if not lab and table in {"backtest_results", "backtest_runs"} and column == "strategy_id":
            continue
        # Bind values and quote schema-owned identifiers, including extension tables.
        name = '"' + table.replace('"', '""') + '"'
        field = '"' + column.replace('"', '""') + '"'
        for offset in range(0, len(values), 500):
            batch = values[offset:offset + 500]
            slots = ",".join("?" for _ in batch)
            protected.update(row[0] for row in conn.execute(
                f"SELECT DISTINCT {field} FROM {name} WHERE {field} IN ({slots})", batch,
            ))
    return protected


def normalize_report_references(conn: sqlite3.Connection, candidates: dict[str, str], lab_path: Path) -> None:
    """Normalize only unambiguous system template aliases, never an operational owner."""
    if not candidates:
        return
    # The alias must still resolve to this exact system owner after restart.
    candidates = {key: target for key, target in candidates.items() if saved_reference_id(conn, key) == key}
    if not candidates:
        return
    keys = set(candidates) | set(candidates.values())
    try:
        protected = _linked_ids(conn, keys)
        if lab_path.exists():
            with closing(sqlite3.connect(lab_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as lab:
                lab.execute("PRAGMA query_only=ON")
                protected.update(_linked_ids(lab, keys, lab=True))
    except (OSError, sqlite3.Error):
        # Normalizing a template name is optional. Never guess about another
        # database's ownership or initialize it from the primary DB migration.
        logging.getLogger(__name__).warning(
            "Kept existing strategy IDs. Check the database files and their permissions before normalizing references."
        )
        return
    reports = ["backtest_results"]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='backtest_runs'").fetchone():
        reports.append("backtest_runs")
    for key, target in candidates.items():
        if key in protected or target in protected or any(conn.execute(
            f"SELECT 1 FROM {table} WHERE strategy_id=? LIMIT 1", (target,),
        ).fetchone() for table in reports):
            continue
        # Keep all rowids, report payloads and references intact. Defer the
        # report FK only until the enclosing startup transaction commits.
        conn.execute("PRAGMA defer_foreign_keys=ON")
        conn.execute("UPDATE strategies SET id=?,display_id=? WHERE id=?", (target, target, key))
        for table in reports:
            conn.execute(f"UPDATE {table} SET strategy_id=? WHERE strategy_id=?", (target, key))


def _m_2026_04_ai_dropzone_sessions(conn: sqlite3.Connection) -> None:
    """Session scoping for AI Drop Zone.

    Creates ai_dropzone_sessions (session metadata) and adds a nullable
    dropzone_session_id column to strategies so sessions can be joined to
    the strategies they created. Backtest runs record their session_id
    inside config_json rather than as a dedicated column to avoid touching
    the hot write path.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_dropzone_sessions (
            id TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            actor TEXT NOT NULL DEFAULT '',
            objective TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            ended_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_dropzone_sessions_status "
        "ON ai_dropzone_sessions (status, started_at DESC)"
    )

    existing_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(strategies)").fetchall()
    }
    if "dropzone_session_id" not in existing_cols:
        conn.execute("ALTER TABLE strategies ADD COLUMN dropzone_session_id TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_strategies_dropzone_session "
        "ON strategies (dropzone_session_id)"
    )


def _m_2026_04_hypothesis_refinement_loop(conn: sqlite3.Connection) -> None:
    """Hypothesis refinement loop: graduation, revisit, lineage, canonicals.

    Adds columns to support:
      * Graduated manager_state (4th lifecycle bucket beyond active/archived/trash)
      * Periodic revisit of graduated hypotheses
      * Lineage tracking on strategies (parent_strategy_id self-reference)
      * Canonical flagging on winning child strategies (cleanup-protected library)

    Also seeds HYP-LEGACY (an archived hypothesis bucket) and backfills any
    orphan strategies (hypothesis_id IS NULL) into it. This lets downstream
    code assume every strategy belongs to a hypothesis without rebuilding
    the strategies table to add NOT NULL — application-layer code in
    create_strategy_container is responsible for refusing NULL going forward.

    Idempotent: column-add steps check PRAGMA table_info first; HYP-LEGACY
    seeded with INSERT OR IGNORE; backfill is naturally idempotent.
    """
    hyp_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(hypotheses)").fetchall()
    }
    if "graduated_at" not in hyp_cols:
        conn.execute("ALTER TABLE hypotheses ADD COLUMN graduated_at TEXT")
    if "next_revisit_at" not in hyp_cols:
        conn.execute("ALTER TABLE hypotheses ADD COLUMN next_revisit_at TEXT")
    if "last_revisited_at" not in hyp_cols:
        conn.execute("ALTER TABLE hypotheses ADD COLUMN last_revisited_at TEXT")
    if "revisit_count" not in hyp_cols:
        conn.execute("ALTER TABLE hypotheses ADD COLUMN revisit_count INTEGER NOT NULL DEFAULT 0")

    strat_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(strategies)").fetchall()
    }
    if "parent_strategy_id" not in strat_cols:
        conn.execute(
            "ALTER TABLE strategies ADD COLUMN parent_strategy_id TEXT "
            "REFERENCES strategies(id) ON DELETE SET NULL"
        )
    if "canonical" not in strat_cols:
        conn.execute("ALTER TABLE strategies ADD COLUMN canonical INTEGER NOT NULL DEFAULT 0")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_strategies_parent_strategy_id "
        "ON strategies (parent_strategy_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_strategies_canonical "
        "ON strategies (canonical) WHERE canonical = 1"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_hypotheses_manager_state_status "
        "ON hypotheses (manager_state, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_hypotheses_next_revisit_at "
        "ON hypotheses (next_revisit_at) WHERE next_revisit_at IS NOT NULL"
    )

    conn.execute(
        """
        INSERT OR IGNORE INTO hypotheses (
            id, display_id, title, market_thesis, mechanism, why_now,
            target_assets, target_timeframes, lane, source_type,
            origin_agent_id, origin_role, origin_model, origin_model_id,
            novelty_score, derived_from_hypothesis_id, status, manager_state,
            archived_at, deleted_at, restored_at, created_at, updated_at
        ) VALUES (
            'HYP-LEGACY', 'H000',
            'Legacy orphan strategies',
            'Synthetic bucket for strategies created before the hypothesis_id linkage was enforced.',
            'Backfill target. Not researched.',
            NULL,
            '[]', '[]', 'exploration', 'system_backfill',
            'system', 'migration', NULL, NULL,
            0.0, NULL, 'disproven', 'archived',
            strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
            NULL, NULL,
            strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
            strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
        )
        """
    )
    conn.execute(
        "UPDATE strategies SET hypothesis_id = 'HYP-LEGACY' WHERE hypothesis_id IS NULL"
    )


def _m_2026_04_strategy_pinned_backtest(conn: sqlite3.Connection) -> None:
    """Allow a strategy to pin a specific backtest result as its active default.

    Without a pin, the lab manager enrichment auto-selects the top-ranked
    backtest by (sharpe, total_return, -max_dd, win_rate, trades, created).
    That auto-pick is convenient but overrides any explicit user choice made
    via "Set Default" on the container page, leaving the manager's displayed
    metrics out of sync with the params the user chose to activate.

    This migration adds a nullable pinned_backtest_id column pointing at a
    backtest_results.id. When set, enrichment must prefer that row's metrics
    and params over the auto-ranked best. When the pinned row is deleted or
    the user manually edits the strategy's params, the application clears
    the pin to avoid stale references.
    """
    strat_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(strategies)").fetchall()
    }
    if "pinned_backtest_id" not in strat_cols:
        conn.execute("ALTER TABLE strategies ADD COLUMN pinned_backtest_id TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_strategies_pinned_backtest "
        "ON strategies (pinned_backtest_id) WHERE pinned_backtest_id IS NOT NULL"
    )


def _m_2026_06_strategy_sandbox_only(conn: sqlite3.Connection) -> None:
    """Mark untrusted-origin (imported / shared) strategies as sandbox-only.

    A strategy imported from another machine carries author-controlled Python that
    must NEVER be imported into the trusted parent process. Its module lives in
    forven/strategies/imported/ (invisible to in-process discovery) and this flag
    is the durable, authoritative record that its execution must be routed through
    the locked-down subprocess worker (the file path / source label are not a trust
    boundary). See the 2026-06 strategy-import security audit (R2).
    """
    strat_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(strategies)").fetchall()
    }
    if "sandbox_only" not in strat_cols:
        conn.execute(
            "ALTER TABLE strategies ADD COLUMN sandbox_only INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_strategies_sandbox_only "
        "ON strategies (sandbox_only) WHERE sandbox_only = 1"
    )


def _m_2026_06_portfolio_position_execution_type(conn: sqlite3.Connection) -> None:
    """Scope portfolio positions by execution type for per-session isolation.

    The risk gate (can_open) used to count EVERY row in portfolio_positions
    against one global cap, so a single open position blocked every other
    paper session ("Max concurrent positions reached: 1/1"). To let
    independent paper sessions hold positions simultaneously — while keeping
    LIVE pooled against the one shared real wallet — can_open now scopes its
    view by execution_type. This adds the column and backfills it from the
    owning trade row (NULL = legacy/real, treated as the global live scope).

    Idempotent: the column-add checks PRAGMA table_info first; the backfill is
    a plain UPDATE that is safe to re-run.
    """
    cols = {
        row[1] for row in conn.execute("PRAGMA table_info(portfolio_positions)").fetchall()
    }
    if "execution_type" not in cols:
        conn.execute("ALTER TABLE portfolio_positions ADD COLUMN execution_type TEXT")
    # Backfill from the authoritative trades.execution_type by trade_id.
    conn.execute(
        """
        UPDATE portfolio_positions
        SET execution_type = (
            SELECT t.execution_type FROM trades t WHERE t.id = portfolio_positions.trade_id
        )
        WHERE execution_type IS NULL
          AND EXISTS (
            SELECT 1 FROM trades t WHERE t.id = portfolio_positions.trade_id
          )
        """
    )


def _m_2026_06_direction_book_columns(conn: sqlite3.Connection) -> None:
    """Add the `book` column to trades + portfolio_positions (Approach C).

    Live orders are routed to a direction sub-account ("long"/"short") or the
    master wallet ("main"); the book label is stored on each trade so a CLOSE
    routes back to the SAME account that holds the position, and the reconciler
    can scope its snapshot per account. NULL = legacy/master wallet (the only
    behavior before this change), which is the safe default for existing rows.

    Idempotent: column-adds are guarded by PRAGMA table_info.
    """
    for table in ("trades", "portfolio_positions"):
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if "book" not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN book TEXT")


def _m_2026_06_live_max_concurrent_default_bump(conn: sqlite3.Connection) -> None:
    """Record the retired default change without rewriting a saved risk limit.

    The historical migration raised an explicit one-position limit to five.
    There is no provenance distinguishing an old default from an intentional
    limit. Keep its immutable name in the migration ledger for both old and
    new profiles. A change in default applies only to unset fields.
    """
    return None


def _m_2026_06_unique_open_trade(conn: sqlite3.Connection) -> None:
    """Prevent duplicate opens without inferring that an exchange position closed.

    SQLite validates the old rows when building the partial unique index.
    Ambiguous rows and their reservations must survive a rejected upgrade.
    After reconciliation, retrying the same migration installs the index.
    """
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_unique_open "
            "ON trades (COALESCE(NULLIF(strategy_id, ''), strategy), asset, direction) WHERE status = 'OPEN'"
        )
    except sqlite3.IntegrityError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
            raise
        raise RuntimeError(
            "Reconcile duplicate open trades with the original account before retrying the upgrade. "
            "Keep the pre-migration backup. No position or reservation was closed by this check."
        ) from exc


def _m_2026_06_user_strategy_library(conn: sqlite3.Connection) -> None:
    """User-owned strategy library for the Strategy Creator.

    Saved drafts — visual rule-engine specs or custom Python code — that a user
    can name, reopen, edit, duplicate and version. Distinct from the lifecycle
    ``strategies`` table (pipeline-managed, hypothesis-required): these are
    personal building blocks that only enter the pipeline via send-to-forge.
    Soft-deleted via ``deleted_at`` so the UI can show/restore trashed drafts.

    Idempotent: CREATE TABLE/INDEX IF NOT EXISTS.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_strategies (
            id TEXT PRIMARY KEY,
            owner TEXT NOT NULL DEFAULT 'operator',
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'visual',
            description TEXT NOT NULL DEFAULT '',
            spec_json TEXT,
            code TEXT,
            symbol TEXT NOT NULL DEFAULT 'BTC/USDT',
            timeframe TEXT NOT NULL DEFAULT '1h',
            params_json TEXT NOT NULL DEFAULT '{}',
            tags_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'draft',
            version INTEGER NOT NULL DEFAULT 1,
            parent_library_id TEXT,
            forge_strategy_id TEXT,
            last_result_id TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            deleted_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_strategies_owner "
        "ON user_strategies (owner, deleted_at, updated_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_strategies_forge "
        "ON user_strategies (forge_strategy_id)"
    )


# The literal of forven.scanner.PAPER_BOOK_RESET_KV_KEY. Duplicated here (not imported) so
# the boot migration path never pulls in the heavy scan stack; a unit test asserts the two
# stay in sync.
_PAPER_BOOK_RESET_KV_KEY = "paper:book_reset_at"


def _m_2026_06_paper_book_go_live_stamp(conn: sqlite3.Connection) -> None:
    """Anchor the kernel paper-recording GO-LIVE at upgrade time for existing installs.

    The kernel paper engine records trades from a go-live cutoff =
    ``max(stage_changed_at, paper-book reset stamp)``. A strategy promoted to paper BEFORE
    the kernel engine shipped has an OLD ``stage_changed_at`` and no reset stamp, so the
    first kernel scan after upgrade would backfill the kernel's ENTIRE would-be history
    since then — flooding the book with synthetic trades and double-counting paper equity
    (the existing-install upgrade hazard the operator reset script otherwise has to prevent
    by hand).

    Stamp the paper-book reset = now (the SAME key ``scripts/reset_paper_trades.py`` writes)
    when it is unset, so the kernel records from upgrade FORWARD instead of replaying
    history. Stored exactly like ``kv_set`` (json-encoded value) so ``kv_get`` /
    ``_resolve_paper_go_live`` read it back. Any strategy promoted LATER keeps its own
    (later) ``stage_changed_at`` because go-live = max(stage_changed_at, stamp).

    Only stamps installs with an actual kernel-recordable book to protect — an existing paper
    trade, or a strategy already promoted to paper/live (whose old ``stage_changed_at`` would
    otherwise make the first scan replay history). A pristine install (no such strategy/trade,
    including every test's fresh DB) is left unstamped: there go-live = stage_changed_at =
    promotion time already handles recording with no flood, so the migration stays a true
    no-op and never perturbs scanner tests. Idempotent: no-ops once the key exists (operator
    reset, or a prior run) and is recorded once in schema_migrations.
    """
    if conn.execute(
        "SELECT 1 FROM kv WHERE key = ? LIMIT 1", (_PAPER_BOOK_RESET_KV_KEY,)
    ).fetchone() is not None:
        return  # already stamped (operator reset, or this migration already ran) → leave it
    has_book = conn.execute(
        "SELECT 1 FROM trades WHERE COALESCE(execution_type, 'paper') = 'paper' LIMIT 1"
    ).fetchone()
    if has_book is None:
        has_book = conn.execute(
            "SELECT 1 FROM strategies "
            "WHERE lower(COALESCE(stage, '')) IN "
            "('paper', 'paper_trading', 'live', 'graduated', 'deployed') LIMIT 1"
        ).fetchone()
    if has_book is None:
        return  # pristine install (nothing promoted/traded yet) → nothing to protect
    now_iso = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')").fetchone()[0]
    conn.execute(
        "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
        (_PAPER_BOOK_RESET_KV_KEY, json.dumps(now_iso), now_iso),
    )
    log.info("Stamped paper-book go-live = %s (kernel records forward; no pre-upgrade replay)", now_iso)


# The PURE indicator helpers the forven.strategies.indicators facade re-exports — the only
# forven.scanner names safe to redirect (no DB / network / deputy reach).
_R3_FACADE_INDICATORS = frozenset(
    {
        "rsi", "adx", "atr", "stochastic", "williams_r", "vwap",
        "oi_price_divergence", "funding_rate_zscore", "ema_cross_thresholds",
    }
)


def redirect_pure_scanner_imports(text: str) -> str:
    """Rewrite ``from forven.scanner import <pure indicators>`` -> the allowlisted
    ``forven.strategies.indicators`` facade in ONE module's source. SAFE-ONLY: a line is
    redirected only when it is a simple single-line ``from forven.scanner import …`` whose every
    imported name is a pure facade indicator. A line importing a non-pure / deputy symbol
    (fetch_candles, get_db, _execute_direct, …) — or a parenthesised/multiline import — is left
    untouched, so a self-fetching / confused-deputy strategy stays rejected. Returns the
    (possibly unchanged) source; idempotent (no matching line remains after one pass)."""
    old_prefix = "from forven.scanner import "
    new_prefix = "from forven.strategies.indicators import "
    if old_prefix not in text:
        return text
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith(old_prefix) and "(" not in line:
            names_part = line.split(old_prefix, 1)[1].split("#", 1)[0]
            base_names = [n.split(" as ")[0].strip() for n in names_part.split(",") if n.strip()]
            if base_names and all(bn in _R3_FACADE_INDICATORS for bn in base_names):
                line = line.replace(old_prefix, new_prefix, 1)
        out.append(line)
    return "".join(out)


def rewrite_custom_scanner_imports_in_dir(custom_dir) -> list[str]:
    """Apply :func:`redirect_pure_scanner_imports` to every ``*.py`` in ``custom_dir`` (skipping
    ``__init__``), writing back only the files that changed. Returns the changed filenames.
    Best-effort per file (unreadable / unwritable files are skipped, never raised)."""
    rewritten: list[str] = []
    for path in sorted(custom_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue  # non-utf8 / unreadable → already rejected by the byte-scan; leave it
        new_text = redirect_pure_scanner_imports(text)
        if new_text != text:
            try:
                path.write_text(new_text, encoding="utf-8")
                rewritten.append(path.name)
            except Exception as exc:  # noqa: BLE001 — never fail the upgrade on a file-write hiccup
                log.warning("R3 custom-import migration: could not rewrite %s: %s", path.name, exc)
    return rewritten


def _m_2026_06_rewrite_custom_scanner_imports(conn: sqlite3.Connection) -> None:
    """R3: ``forven.scanner`` was removed from the untrusted-strategy import allowlist (it
    re-exports get_db / kv_get / _execute_direct); its PURE indicator helpers now live behind the
    allowlisted ``forven.strategies.indicators`` facade. The shipped builtins/composites were
    migrated in-tree, but a user's OWN custom strategies (``forven/strategies/custom/*.py`` —
    local + gitignored) were not: an active custom doing ``from forven.scanner import rsi`` is now
    scan-rejected and silently stops loading after the upgrade.

    One-time, on upgrade: redirect those imports to the facade (pure-indicator lines only;
    deputy/self-fetch imports stay rejected) so the strategies keep working. Idempotent; recorded
    once in schema_migrations. ``conn`` is unused — strategy files live on disk, not in the DB."""
    import os
    from pathlib import Path

    # This is the only migration with an on-disk side effect (it edits custom/ strategy files).
    # Skip that under pytest so the migration-safety suite (which applies EVERY migration) never
    # mutates a developer's local strategies — the rewrite logic itself is covered directly by
    # test_custom_scanner_import_migration via rewrite_custom_scanner_imports_in_dir.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    custom_dir = Path(__file__).resolve().parent / "strategies" / "custom"
    if not custom_dir.is_dir():
        return
    rewritten = rewrite_custom_scanner_imports_in_dir(custom_dir)
    if rewritten:
        log.info(
            "R3 custom-import migration: redirected forven.scanner -> forven.strategies.indicators "
            "in %d custom strategy file(s): %s%s",
            len(rewritten), ", ".join(rewritten[:25]), " …" if len(rewritten) > 25 else "",
        )


def _m_2026_07_bot_execution_mode(conn: sqlite3.Connection) -> None:
    """Per-bot execution mode for the Bot Factory (paper | live).

    Bots were hardcoded paper-only. A bot may now be armed for LIVE execution
    through the explicit go-live endpoint (typed "GO LIVE" confirmation + a
    per-bot notional ceiling, mirroring the strategy pipeline's GO-LIVE-1
    gate) — never via the generic config update. Default stays 'paper'.
    """
    cols = {
        row[1] for row in conn.execute("PRAGMA table_info(bot_configs)").fetchall()
    }
    if "execution_mode" not in cols:
        conn.execute(
            "ALTER TABLE bot_configs ADD COLUMN execution_mode TEXT NOT NULL DEFAULT 'paper'"
        )


def _m_2026_07_dropzone_session_activity(conn: sqlite3.Connection) -> None:
    """Idle-session hygiene for the AI Drop Zone.

    Sessions were only ever closed explicitly, so abandoned MCP sessions
    accumulated as 'active' forever. Adds last_activity_at (touched whenever a
    strategy or backtest is tagged to the session) so an idle sweep can
    auto-close stale sessions. Existing rows backfill from ended_at/started_at.
    """
    cols = {
        row[1] for row in conn.execute("PRAGMA table_info(ai_dropzone_sessions)").fetchall()
    }
    if "last_activity_at" not in cols:
        conn.execute("ALTER TABLE ai_dropzone_sessions ADD COLUMN last_activity_at TEXT")
    conn.execute(
        "UPDATE ai_dropzone_sessions "
        "SET last_activity_at = COALESCE(last_activity_at, ended_at, started_at) "
        "WHERE last_activity_at IS NULL"
    )


def _m_2026_07_bot_live_wallet(conn: sqlite3.Connection) -> None:
    """Selectable live wallet for Bot Factory bots.

    NULL = legacy routing (direction books / master wallet). A named-wallet
    label routes the bot's live orders to that registered Hyperliquid
    sub-account, isolating bot capital from the strategy pipeline. Set only
    through the go-live arming endpoint, never the generic config update.
    """
    cols = {
        row[1] for row in conn.execute("PRAGMA table_info(bot_configs)").fetchall()
    }
    if "live_wallet" not in cols:
        conn.execute("ALTER TABLE bot_configs ADD COLUMN live_wallet TEXT")


def _m_2026_07_trade_regime_stamp(conn: sqlite3.Connection) -> None:
    """Persist the market regime at entry on every trade.

    The kernel already classifies the entry-bar regime (TREND_UP / TREND_DOWN /
    RANGE_BOUND / HIGH_VOL) but the label was dropped at persistence, so every
    per-regime analysis had to re-classify from candles (2026-07-05 graveyard
    audit). NULL on historical rows = unstamped, rendered as an em dash.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()}
    if "regime" not in cols:
        conn.execute("ALTER TABLE trades ADD COLUMN regime TEXT")


def _m_2026_07_regime_gate_events(conn: sqlite3.Connection) -> None:
    """Ledger for the direction×regime entry gate.

    One row per gate veto (enforce) or would-have-vetoed signal (observe).
    mtm_pct is back-filled ~48h later by the follow-up job: the signed return
    the blocked entry would have made, so the gate continuously proves (or
    indicts) itself on the Risk page.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS regime_gate_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
            strategy_id TEXT NOT NULL,
            asset TEXT NOT NULL,
            direction TEXT NOT NULL,
            regime TEXT NOT NULL,
            confidence REAL,
            mode TEXT NOT NULL,
            decision TEXT NOT NULL,
            execution_type TEXT,
            ref_price REAL,
            mtm_price REAL,
            mtm_pct REAL,
            mtm_evaluated_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_regime_gate_events_ts"
        " ON regime_gate_events (ts DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_regime_gate_events_pending_mtm"
        " ON regime_gate_events (mtm_evaluated_at, ts)"
    )


def _m_2026_09_agent_calls(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS agent_model_calls (
        id TEXT PRIMARY KEY, task_id INTEGER NOT NULL, agent_id TEXT NOT NULL,
        provider TEXT NOT NULL, model_id TEXT NOT NULL,
        input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
        cost_usd REAL, estimated_cost_usd REAL NOT NULL, created_at TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_calls_task ON agent_model_calls(task_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_calls_date ON agent_model_calls(created_at)")


_PARKED_STAGES = ("research_only", "research-only", "researchonly")


def _untestable_code_for_parked(status_reason: str, park_actor: str, park_reason: str) -> str:
    """Classify why a legacy research_only strategy was parked (see util.untestable_status_reason)."""
    text = f"{status_reason} {park_reason}".lower()
    if "lookahead detected" in text or "lookahead_blocked" in text:
        return "lookahead"
    if any(marker in text for marker in (
        "no runtime class", "could not be resolved", "execution smoke test failed",
        "failed inside strategy code", "code_error",
    )):
        return "broken_code"
    if "data_blocked" in text or "data-blocked" in text or "data-availability" in text:
        return "no_data"
    if park_actor == "gauntlet_evidence_deferral" or "insufficient validation evidence" in text:
        return "insufficient_history"
    if "max_retries_exceeded" in text or "max retries exceeded" in text:
        return "max_demotions"
    if status_reason.lower().startswith(("tier", "sandbox_validation")):
        return "uncertified"
    return "parked"


def _m_2026_09_retire_research_only(conn: sqlite3.Connection) -> None:
    """Retire the research_only ("Parked") stage: move every parked strategy to the
    graveyard as an untestable archive.

    Parked strategies were never fairly tested (broken code, lookahead leaks,
    missing data, not enough validation history). They become stage='archived'
    with status_reason='untestable:<code>: <why>', which keeps them out of the
    merit-failure evidence (hypothesis verdicts, skill outcomes) and lets the
    Forge show why. Recover re-runs the intake checks before letting one back in.
    Existing notes are kept; pending tasks and live gauntlet workflows for these
    strategies are cancelled as for any archive. Idempotent: a second run finds
    no parked rows.
    """
    from datetime import datetime, timezone

    from forven.util import untestable_status_reason

    placeholders = ",".join("?" for _ in _PARKED_STAGES)
    # The legacy _run_migrations fixup may already have rewritten a stage-less
    # research_only row to stage='archived' (status still research_only), so match
    # those too — they still need their untestable reason.
    rows = conn.execute(
        f"""
        SELECT id, owner, status_reason FROM strategies
        WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ({placeholders})
           OR (LOWER(TRIM(COALESCE(stage, ''))) IN ('', 'archived')
               AND LOWER(TRIM(COALESCE(status, ''))) IN ({placeholders}))
        """,
        _PARKED_STAGES + _PARKED_STAGES,
    ).fetchall()
    if not rows:
        return

    now = datetime.now(timezone.utc).isoformat()
    ids: list[str] = []
    for row in rows:
        strategy_id = str(row[0])
        status_reason = str(row[2] or "").strip()
        # The latest real park event (a blocked transition records a
        # research_only -> research_only row that is not the reason it was parked).
        park = conn.execute(
            "SELECT actor, reason FROM strategy_events "
            "WHERE strategy_id = ? AND LOWER(TRIM(COALESCE(to_state, ''))) = 'research_only' "
            "AND LOWER(TRIM(COALESCE(from_state, ''))) != 'research_only' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (strategy_id,),
        ).fetchone()
        park_actor = str(park[0] or "") if park else ""
        park_reason = str(park[1] or "").strip() if park else ""
        code = _untestable_code_for_parked(status_reason, park_actor, park_reason)
        if code == "insufficient_history" and park_reason:
            detail = park_reason
        else:
            detail = status_reason or park_reason or "parked before the research_only stage was retired"
        reason = untestable_status_reason(code, detail)
        conn.execute(
            """
            UPDATE strategies
            SET stage = 'archived', status = 'archived', owner = NULL,
                stage_changed_at = ?, status_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, reason, now, strategy_id),
        )
        conn.execute(
            "INSERT INTO strategy_events "
            "(strategy_id, from_state, to_state, actor, reason, owner_from, owner_to, details_json, created_at) "
            "VALUES (?, 'research_only', 'archived', 'migration', ?, ?, NULL, ?, ?)",
            (
                strategy_id,
                f"Parked stage retired: archived as untestable ({code})",
                row[1],
                json.dumps({"motion": "untestable", "migration": "2026_09_retire_research_only"}),
                now,
            ),
        )
        ids.append(strategy_id)

    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ",".join("?" for _ in chunk)
        if "agent_tasks" in tables:
            conn.execute(
                f"""UPDATE agent_tasks
                    SET status = 'cancelled', completed_at = ?,
                        error = COALESCE(error, 'Cancelled because strategy entered terminal stage')
                    WHERE strategy_id IN ({marks})
                      AND LOWER(TRIM(COALESCE(status, ''))) = 'pending'""",
                (now, *chunk),
            )
        if "gauntlet_workflows" in tables and "gauntlet_steps" in tables:
            conn.execute(
                f"""UPDATE gauntlet_steps
                    SET status = 'cancelled', completed_at = ?, updated_at = ?
                    WHERE status NOT IN ('passed', 'failed_gate', 'cancelled')
                      AND workflow_id IN (
                          SELECT id FROM gauntlet_workflows
                          WHERE strategy_id IN ({marks})
                            AND status NOT IN ('passed', 'failed_gate', 'cancelled')
                      )""",
                (now, now, *chunk),
            )
            conn.execute(
                f"""UPDATE gauntlet_workflows
                    SET status = 'cancelled', cancelled_at = ?, completed_at = ?, updated_at = ?
                    WHERE strategy_id IN ({marks})
                      AND status NOT IN ('passed', 'failed_gate', 'cancelled')""",
                (now, now, now, *chunk),
            )
    log.info("Retired research_only: archived %d parked strategies as untestable", len(ids))


_CRUCIBLE_TASK_ORIGINS = (
    "crucible_planner",
    "hypothesis_promotion_loop",
    "autonomous_follow_through",
    "operator_manual_entry",
    "operator_url_paste",
    "operator_urls_paste",
)


def _m_2026_09_retire_crucibles(conn: sqlite3.Connection) -> None:
    """Retire crucibles: cancel the work the crucible loop left queued.

    Queued develop_candidate tasks, and the refine/propose/backtest/research
    tasks the planner and the old idea intake queued, lead nowhere once the
    loop is gone. Running tasks finish on their own. Idea records (the
    hypotheses table) and the strategies built from them are kept as they are.
    Idempotent: a second run finds nothing queued.
    """
    from datetime import datetime, timezone

    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "agent_tasks" not in tables:
        return
    now = datetime.now(timezone.utc).isoformat()
    marks = ",".join("?" for _ in _CRUCIBLE_TASK_ORIGINS)
    cursor = conn.execute(
        f"""UPDATE agent_tasks
            SET status = 'cancelled', error = 'crucibles removed', completed_at = ?, retry_at = NULL
            WHERE status IN ('pending', 'blocked', 'paused_manual')
              AND (type = 'develop_candidate'
                   OR (json_valid(input_data)
                       AND json_extract(input_data, '$.origin_mode') IN ({marks})))""",
        (now, *_CRUCIBLE_TASK_ORIGINS),
    )
    log.info("Retired crucibles: cancelled %d queued crucible task(s)", int(cursor.rowcount or 0))


def _m_2026_09_data_jobs(conn: sqlite3.Connection) -> None:
    """One job store for every Data Manager job (downloads, history extension,
    universe seeding, CSV imports, gap repair, reclaim, collector ticks).

    Replaces the separate in-memory/KV state of ingestion runs, Binance Vision
    backfill and the universe seed (forven/dataeng/jobs.py). ``routine`` rows
    are automatic background work, rolled up in the Activity view.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS data_jobs (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            origin TEXT NOT NULL DEFAULT 'user',
            status TEXT NOT NULL DEFAULT 'queued',
            lane TEXT NOT NULL DEFAULT 'local',
            routine INTEGER NOT NULL DEFAULT 0,
            dedupe_key TEXT,
            params_json TEXT NOT NULL DEFAULT '{}',
            series_json TEXT NOT NULL DEFAULT '[]',
            progress_done REAL NOT NULL DEFAULT 0,
            progress_total REAL,
            progress_unit TEXT,
            message TEXT,
            result_json TEXT,
            error_code TEXT,
            error_message TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            parent_id TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_data_jobs_status ON data_jobs (status, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_data_jobs_kind ON data_jobs (kind, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_data_jobs_dedupe ON data_jobs (dedupe_key, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_data_jobs_routine ON data_jobs (routine, created_at DESC)")


def _m_2026_10_close_stale_dethrone_approvals(conn: sqlite3.Connection) -> None:
    """Close dethrone approvals that no longer have anything to decide.

    Agent requests to demote or archive a PAPER strategy stopped going to
    approval (the paper pool's retirement rules decide; 2026-10 Settings and
    Approvals overhaul), and the Approvals page went with them. Pending
    dethrone rows for paper strategies, and rows whose strategy has since left
    the stage the request was about, are marked expired. History is kept.
    Idempotent: a second run finds nothing pending to close.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"approvals", "strategies"} <= tables:
        return
    canonical = {"paper_trading": "paper", "deployed": "live_graduated"}
    rows = conn.execute(
        """SELECT a.id, a.payload, s.stage
           FROM approvals a
           LEFT JOIN strategies s ON s.id = a.target_id
           WHERE a.status = 'pending_approval'
             AND a.approval_type = 'strategy_dethrone_recommendation'"""
    ).fetchall()
    stale: list[int] = []
    for approval_id, payload_raw, stage in rows:
        try:
            payload = json.loads(payload_raw) if payload_raw else {}
        except (TypeError, ValueError):
            payload = {}
        asked_about = str((payload or {}).get("current_stage") or "").strip().lower()
        now_in = str(stage or "").strip().lower()
        asked_about = canonical.get(asked_about, asked_about)
        now_in = canonical.get(now_in, now_in)
        if not now_in or now_in == "paper" or (asked_about and asked_about != now_in):
            stale.append(int(approval_id))
    for approval_id in stale:
        conn.execute(
            """UPDATE approvals
               SET status = 'expired',
                   decision = 'Closed: nothing left to decide (paper retirement follows the paper pool rules)',
                   decided_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
                   updated_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
               WHERE id = ? AND status = 'pending_approval'""",
            (approval_id,),
        )
    log.info("Closed %d stale dethrone approval(s)", len(stale))


def _m_2026_10_close_paper_live_promotion_approvals(conn: sqlite3.Connection) -> None:
    """Close pending paper -> live promotion approvals.

    Paper now reaches live only through live probation (forven.probation), so a
    queued full-size go-live request has nothing left to decide. Marked expired;
    history is kept. Idempotent.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "approvals" not in tables:
        return
    cur = conn.execute(
        """UPDATE approvals
           SET status = 'expired',
               decision = 'Closed: paper goes live through probation (start it on the strategy page)',
               decided_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
               updated_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
           WHERE status = 'pending_approval'
             AND approval_type = 'strategy_promotion_approval'
             AND LOWER(COALESCE(requested_status, '')) IN ('live_graduated', 'deployed')"""
    )
    log.info("Closed %d paper-to-live promotion approval(s)", cur.rowcount or 0)


def _m_2026_10_retire_routines(conn: sqlite3.Connection) -> None:
    """Retire Brain routines: remove their scheduler jobs, close their proposals.

    The /routines page, the routines API and the Brain's create_routine tool are
    gone, so a leftover ``routine-*`` job has nothing left to run and a pending
    ``routine_create`` approval has nothing left to create. The
    ``brain_routines`` table itself is left in place. Idempotent.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "scheduler_jobs" in tables:
        cur = conn.execute("DELETE FROM scheduler_jobs WHERE id LIKE 'routine-%'")
        log.info("Removed %d routine scheduler job(s)", cur.rowcount or 0)
    if "approvals" in tables:
        cur = conn.execute(
            """UPDATE approvals
               SET status = 'expired',
                   decision = 'Closed: routines were removed',
                   decided_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
                   updated_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
               WHERE status = 'pending_approval'
                 AND approval_type = 'routine_create'"""
        )
        log.info("Closed %d routine proposal(s)", cur.rowcount or 0)


def _install_agent_call_reservations(conn: sqlite3.Connection) -> None:
    from forven.agent_billing_schema import install_schema

    install_schema(conn)


def _install_research_missions(conn: sqlite3.Connection) -> None:
    from forven.research_missions.schema import install_schema

    install_schema(conn)


def _install_research_reviews(conn: sqlite3.Connection) -> None:
    from forven.research_missions.review_schema import install_schema

    install_schema(conn)


def _install_research_findings(conn: sqlite3.Connection) -> None:
    from forven.research_missions.finding_schema import install_schema

    install_schema(conn)


def _install_finding_corrections(conn: sqlite3.Connection) -> None:
    from forven.research_missions.finding_schema import install_corrections

    install_corrections(conn)


def _install_research_history(conn: sqlite3.Connection) -> None:
    from forven.research_missions import guidance_schema, historical_schema, portfolio_schema

    guidance_schema.install(conn)
    historical_schema.install_schema(conn)
    portfolio_schema.install_schema(conn)


def _install_mainnet_research(conn: sqlite3.Connection) -> None:
    """Only locally granted observation work. No authority inherited from paper missions."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_mainnet_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            version INTEGER NOT NULL CHECK(version>0),
            action TEXT NOT NULL CHECK(action IN ('start','stop','check','claimed','completed','failed')),
            at TEXT NOT NULL, profile TEXT NOT NULL, system_revision TEXT NOT NULL,
            expires_at TEXT, next_check TEXT, window_end TEXT, report_json TEXT,
            CHECK((action='stop')=(expires_at IS NULL)),
            CHECK((action='stop')=(next_check IS NULL)),
            CHECK((action='completed')=(report_json IS NOT NULL)),
            CHECK((action='completed')=(window_end IS NOT NULL))
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_mainnet_reports ON research_mainnet_events(profile,id DESC)
        WHERE action='completed'
    """)
    for op in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_mainnet_keep_{op} BEFORE {op} ON research_mainnet_events
            BEGIN SELECT RAISE(ABORT,'Keep mainnet observation history'); END
        """)


def _install_mainnet_investigations(conn: sqlite3.Connection) -> None:
    """Existing observation grants cannot opt into investigations by upgrading."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_mainnet_investigations (
            start_id INTEGER PRIMARY KEY REFERENCES research_mainnet_events(id),
            scope TEXT NOT NULL CHECK(scope='forward_and_brief_v1')
        )
    """)
    for op in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_mainnet_scope_keep_{op}
            BEFORE {op} ON research_mainnet_investigations
            BEGIN SELECT RAISE(ABORT,'Keep mainnet investigation grants'); END
        """)


def _install_mainnet_discovery(conn: sqlite3.Connection) -> None:
    """New consent and accounting. No existing observation can enqueue work."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_mainnet_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT, start_id INTEGER NOT NULL REFERENCES research_mainnet_investigations(start_id),
            event_id INTEGER NOT NULL UNIQUE REFERENCES research_mainnet_events(id), enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
            identity_digest TEXT NOT NULL, created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_mainnet_discovery (
            id INTEGER PRIMARY KEY AUTOINCREMENT, grant_id INTEGER NOT NULL REFERENCES research_mainnet_grants(id),
            run TEXT NOT NULL, stage TEXT NOT NULL, at TEXT NOT NULL, due TEXT, payload TEXT NOT NULL,
            sample TEXT UNIQUE, call_digest TEXT UNIQUE, UNIQUE(run, stage)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mainnet_discovery ON research_mainnet_discovery(grant_id,id DESC)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_mainnet_commissions (
            grant_id INTEGER NOT NULL REFERENCES research_mainnet_grants(id), command_id TEXT PRIMARY KEY,
            study_digest TEXT NOT NULL UNIQUE, task_id INTEGER NOT NULL UNIQUE, task_created TEXT NOT NULL,
            receipt_json TEXT NOT NULL, receipt_digest TEXT NOT NULL, created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_mainnet_registrations (
            command_id TEXT PRIMARY KEY REFERENCES research_mainnet_commissions(command_id), strategy_id TEXT NOT NULL,
            receipt_json TEXT NOT NULL, receipt_digest TEXT NOT NULL
        )
    """)
    for suffix in ("grants", "discovery", "commissions", "registrations"):
        for op in ("UPDATE", "DELETE"):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS research_mainnet_{suffix}_keep_{op}
                BEFORE {op} ON research_mainnet_{suffix}
                BEGIN SELECT RAISE(ABORT,'Keep mainnet discovery history'); END
            """)


def _install_brain_research_missions(conn: sqlite3.Connection) -> None:
    from forven.research_missions.brain_missions import install_schema

    install_schema(conn)


def _install_brain_mission_memory(conn: sqlite3.Connection) -> None:
    from forven.research_missions.brain_missions import install_memory_schema

    install_memory_schema(conn)


def _install_research_shadow(conn: sqlite3.Connection) -> None:
    from forven.research_missions.events import install_schema

    install_schema(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_evidence_mission_kind ON research_evidence(mission_id,kind)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_reservations_mission_state ON research_reservations(mission_id,state)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_outbox_page ON research_outbox(consumer,state,id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_shadow_cursors (
            source TEXT PRIMARY KEY NOT NULL, sequence INTEGER NOT NULL CHECK(sequence>=0)
        )
    """)


def _install_shadow_observations(conn: sqlite3.Connection) -> None:
    from forven.research_missions import events, shadow_schema

    events.upgrade_sources(conn)
    shadow_schema.install_signals(conn)
    shadow_schema.install_clock(conn)


def _install_research_authority(conn: sqlite3.Connection) -> None:
    from forven.research_missions import authority_schema, coordination_schema

    coordination_schema.install_schema(conn)
    authority_schema.install_ownership(conn)
    authority_schema.install_assignments(conn)
    authority_schema.install_grants(conn)
    authority_schema.install_planning(conn)


def _install_research_recovery(conn: sqlite3.Connection) -> None:
    # Older pilot snapshots may predate the scheduler receipt, grant fences
    # and dispute journal. Preserve existing assignments and decision IDs.
    _install_research_authority(conn)
    if "reason" not in {r[1] for r in conn.execute("PRAGMA table_info(research_runner_slots)")}:
        conn.execute("ALTER TABLE research_runner_slots ADD COLUMN reason TEXT")


def _install_overlap_studies(conn: sqlite3.Connection) -> None:
    from forven.research_missions.coordination_schema import extend_scopes

    extend_scopes(conn)


def _install_brain_console_indexes(conn: sqlite3.Connection) -> None:
    """Keep console polls off historical task payloads and unrelated log rows."""
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_agent_tasks_recent_costs
        ON agent_tasks(completed_at, cost_usd, total_tokens) WHERE completed_at IS NOT NULL
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_brain_work_recent
        ON agent_tasks(created_at DESC, id DESC)
        WHERE COALESCE(assigned_by, '') = 'brain' OR agent_id = 'brain'
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_brain_work_status
        ON agent_tasks(lower(COALESCE(status, '')), created_at DESC, id DESC, type)
        WHERE COALESCE(assigned_by, '') = 'brain' OR agent_id = 'brain'
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_brain_recall_tasks
        ON agent_tasks(id) WHERE lower(COALESCE(type, '')) = 'recall'
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_brain_activity
        ON activity_log(id DESC) WHERE lower(COALESCE(source, '')) IN ('brain', 'agent:brain')
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_brain_decisions_recent
        ON brain_decisions(created_at DESC, id DESC)
    """)


def _supports_json_indexes(conn: sqlite3.Connection) -> bool:
    # Archive and recovery readers turn trusted_schema off. Some older
    # SQLite builds provide JSON functions without marking them safe for
    # use in schema expressions. Their readers can still use the same SQL
    # without the two optional lookup indexes.
    innocuous = 0x200000  # SQLITE_INNOCUOUS
    safe = {row[0] for row in conn.execute("PRAGMA function_list") if row[1] and row[5] & innocuous}
    return {"json_valid", "json_extract"} <= safe


def _install_job_history_indexes(conn: sqlite3.Connection) -> None:
    """Order large queues by completion and resolve duplicate attempts by ID."""
    from forven.job_history import BACKTEST_JOB_ID, TASK_BUCKET, TASK_JOB_ID

    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_tasks_job_update ON tasks(({TASK_BUCKET}) DESC, id DESC, status)")
    if _supports_json_indexes(conn):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_tasks_job_identity ON tasks(({TASK_JOB_ID}), id DESC)")
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_backtest_results_job_identity ON backtest_results(({BACKTEST_JOB_ID}))"
        )


def _install_idea_submissions(conn: sqlite3.Connection) -> None:
    # Receipts outlive task history. Pruning a task must never make a retry a new request.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS idea_submissions (
            submission_id TEXT PRIMARY KEY NOT NULL,
            request_digest TEXT NOT NULL,
            task_id INTEGER NOT NULL UNIQUE,
            rejection TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )"""
    )


# Append new migrations to the END of this list. Never reorder, rename, or
# delete existing entries — doing so will cause migrations to re-run on
# databases that already applied them under the old name, or to silently
# skip on fresh databases.
MIGRATIONS: list[Migration] = [
    Migration(name="2026_04_ai_dropzone_sessions", up=_m_2026_04_ai_dropzone_sessions),
    Migration(name="2026_04_hypothesis_refinement_loop", up=_m_2026_04_hypothesis_refinement_loop),
    Migration(name="2026_04_strategy_pinned_backtest", up=_m_2026_04_strategy_pinned_backtest),
    Migration(
        name="2026_06_portfolio_position_execution_type",
        up=_m_2026_06_portfolio_position_execution_type,
    ),
    Migration(
        name="2026_06_live_max_concurrent_default_bump",
        up=_m_2026_06_live_max_concurrent_default_bump,
    ),
    Migration(
        name="2026_06_direction_book_columns",
        up=_m_2026_06_direction_book_columns,
    ),
    Migration(
        name="2026_06_unique_open_trade",
        up=_m_2026_06_unique_open_trade,
    ),
    Migration(
        name="2026_06_user_strategy_library",
        up=_m_2026_06_user_strategy_library,
    ),
    Migration(
        name="2026_06_paper_book_go_live_stamp",
        up=_m_2026_06_paper_book_go_live_stamp,
    ),
    Migration(
        name="2026_06_strategy_sandbox_only",
        up=_m_2026_06_strategy_sandbox_only,
    ),
    Migration(
        name="2026_06_rewrite_custom_scanner_imports",
        up=_m_2026_06_rewrite_custom_scanner_imports,
    ),
    Migration(
        name="2026_07_bot_execution_mode",
        up=_m_2026_07_bot_execution_mode,
    ),
    Migration(
        name="2026_07_dropzone_session_activity",
        up=_m_2026_07_dropzone_session_activity,
    ),
    Migration(
        name="2026_07_bot_live_wallet",
        up=_m_2026_07_bot_live_wallet,
    ),
    Migration(
        name="2026_07_trade_regime_stamp",
        up=_m_2026_07_trade_regime_stamp,
    ),
    Migration(
        name="2026_07_regime_gate_events",
        up=_m_2026_07_regime_gate_events,
    ),
    Migration(name="2026_09_agent_calls", up=_m_2026_09_agent_calls),
    Migration(name="2026_09_retire_research_only", up=_m_2026_09_retire_research_only),
    Migration(name="2026_09_retire_crucibles", up=_m_2026_09_retire_crucibles),
    Migration(name="2026_09_data_jobs", up=_m_2026_09_data_jobs),
    Migration(
        name="2026_10_close_stale_dethrone_approvals",
        up=_m_2026_10_close_stale_dethrone_approvals,
    ),
    Migration(
        name="2026_10_close_paper_live_promotion_approvals",
        up=_m_2026_10_close_paper_live_promotion_approvals,
    ),
    Migration(name="2026_10_retire_routines", up=_m_2026_10_retire_routines),
    Migration(name="2026_12_portfolio_evidence_v1", up=_install_portfolio),
    # Some profiles recorded v1 before the strict execution and trial tables
    # existed. Replay the additive installer under its own immutable name.
    Migration(name="2026_12_portfolio_evidence_v2", up=_install_portfolio),
    Migration(name="2026_12_scanner_sizing_receipts", up=_install_scanner_reporting),
    Migration(name="2026_12_execution_pool_r8", up=_install_portfolio),
    Migration(name="2026_12_agent_call_reservations", up=_install_agent_call_reservations),
    Migration(name="2026_12_idea_submissions", up=_install_idea_submissions),
    Migration(name="2026_12_directed_research_missions", up=_install_research_missions),
    Migration(name="2026_12_research_reviews", up=_install_research_reviews),
    Migration(name="2026_12_research_findings", up=_install_research_findings),
    Migration(name="2026_12_finding_corrections", up=_install_finding_corrections),
    Migration(name="2026_12_research_history_portfolio", up=_install_research_history),
    Migration(name="2026_12_research_shadow", up=_install_research_shadow),
    Migration(name="2026_12_shadow_observations", up=_install_shadow_observations),
    Migration(name="2026_12_research_authority", up=_install_research_authority),
    Migration(name="2026_12_research_recovery", up=_install_research_recovery),
    Migration(name="2026_12_research_overlap_studies", up=_install_overlap_studies),
    Migration(name="2026_12_research_range_gap", up=_install_overlap_studies),
    Migration(name="2026_12_research_mainnet_observations", up=_install_mainnet_research),
    Migration(name="2026_12_research_mainnet_studies", up=_install_mainnet_investigations),
    Migration(name="2026_12_research_mainnet_discovery", up=_install_mainnet_discovery),
    Migration(name="2026_12_brain_research_missions", up=_install_brain_research_missions),
    Migration(name="2026_12_brain_mission_memory", up=_install_brain_mission_memory),
    Migration(name="2027_01_brain_console_indexes", up=_install_brain_console_indexes),
    Migration(name="2027_01_job_history_indexes", up=_install_job_history_indexes),
]


def ensure_migrations_table(conn: sqlite3.Connection) -> None:
    """Create the schema_migrations tracking table if missing."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            name TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
        )
        """
    )


def is_applied(conn: sqlite3.Connection, name: str) -> bool:
    """Return True if a migration by this name has already been recorded."""
    ensure_migrations_table(conn)
    row = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ?", (name,)
    ).fetchone()
    return row is not None


def record_applied(conn: sqlite3.Connection, name: str) -> None:
    """Idempotently record that a migration has been applied.

    Uses INSERT OR IGNORE so re-invocation after a crash between apply and
    record leaves the record at whichever applied_at came first.
    """
    ensure_migrations_table(conn)
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations (name) VALUES (?)", (name,)
    )


def list_applied(conn: sqlite3.Connection) -> list[dict]:
    """Return applied migrations ordered by applied_at ASC for auditing."""
    ensure_migrations_table(conn)
    rows = conn.execute(
        "SELECT name, applied_at FROM schema_migrations ORDER BY applied_at ASC, name ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def pending_migrations(conn: sqlite3.Connection) -> list[str]:
    """Names of MIGRATIONS entries not yet recorded on this database.

    HARDEN-DATA-OPS: lets ``db.init_db`` decide whether a pre-migration DB
    snapshot is warranted BEFORE it opens the named-migration SAVEPOINT — the
    common startup path (nothing pending) must pay nothing, and once
    ``apply_pending`` has started there is no downgrade path to snapshot back to.
    """
    ensure_migrations_table(conn)
    return [migration.name for migration in MIGRATIONS if not is_applied(conn, migration.name)]


def apply_pending(conn: sqlite3.Connection) -> list[str]:
    """Apply every MIGRATIONS entry whose name has not been recorded.

    Each migration runs in order of declaration. A failing migration raises
    and leaves subsequent migrations unapplied; the caller is responsible
    for surfacing the failure. Already-applied migrations are skipped.

    Returns: list of names applied during this call (may be empty).
    """
    ensure_migrations_table(conn)
    applied_now: list[str] = []
    for migration in MIGRATIONS:
        if is_applied(conn, migration.name):
            continue
        log.info("Applying schema migration: %s", migration.name)
        try:
            migration.up(conn)
        except Exception:
            log.exception("Schema migration failed: %s", migration.name)
            raise
        record_applied(conn, migration.name)
        applied_now.append(migration.name)
    if applied_now:
        log.info("Applied %d new schema migration(s): %s", len(applied_now), applied_now)
    return applied_now


__all__ = [
    "Migration",
    "MIGRATIONS",
    "apply_pending",
    "ensure_migrations_table",
    "is_applied",
    "list_applied",
    "pending_migrations",
    "record_applied",
]
