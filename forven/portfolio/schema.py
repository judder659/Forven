"""Additive portfolio tables. Execute statements individually inside the caller's savepoint."""

from __future__ import annotations

import sqlite3

_TABLES = (
    """CREATE TABLE IF NOT EXISTS pool_owners(
        account TEXT PRIMARY KEY, epoch INTEGER NOT NULL CHECK(epoch>0), holder TEXT NOT NULL,
        network TEXT NOT NULL, mode TEXT NOT NULL, generation INTEGER NOT NULL,
        policy TEXT NOT NULL, expires_ms INTEGER NOT NULL, last_ms INTEGER NOT NULL,
        state TEXT NOT NULL, incident TEXT, snapshot_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS pool_mandates(
        account TEXT NOT NULL REFERENCES pool_owners(account), release TEXT NOT NULL,
        epoch INTEGER NOT NULL, version INTEGER NOT NULL, at_ms INTEGER NOT NULL,
        proposal TEXT NOT NULL, proof TEXT NOT NULL, retired_ms INTEGER,
        PRIMARY KEY(account,release), UNIQUE(account,version))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS pool_one_mandate
        ON pool_mandates(account) WHERE retired_ms IS NULL""",
    """CREATE TABLE IF NOT EXISTS pool_effects(
        account TEXT NOT NULL REFERENCES pool_owners(account), effect_id TEXT NOT NULL,
        asset TEXT NOT NULL, effect TEXT NOT NULL, proof TEXT NOT NULL,
        started_ms INTEGER NOT NULL, settled_ms INTEGER, outcome TEXT,
        PRIMARY KEY(account,effect_id))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS pool_one_effect
        ON pool_effects(account,asset,effect) WHERE settled_ms IS NULL""",
    """CREATE TABLE IF NOT EXISTS pool_heartbeat(
        account TEXT PRIMARY KEY REFERENCES pool_owners(account), epoch INTEGER NOT NULL,
        at_ms INTEGER NOT NULL, generation INTEGER NOT NULL, feed_ok INTEGER NOT NULL,
        as_of_ms INTEGER NOT NULL, prices TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS pool_hold_releases(
        account TEXT NOT NULL REFERENCES pool_owners(account), preference TEXT NOT NULL,
        batch TEXT NOT NULL, intent TEXT NOT NULL, at_ms INTEGER NOT NULL,
        PRIMARY KEY(account,preference))""",
    """CREATE TABLE IF NOT EXISTS pool_signals(
        account TEXT NOT NULL REFERENCES pool_owners(account), signal TEXT NOT NULL,
        intent TEXT NOT NULL, PRIMARY KEY(account,signal), UNIQUE(account,intent))""",
    """CREATE TABLE IF NOT EXISTS pool_orders(
        account TEXT NOT NULL REFERENCES pool_owners(account), intent TEXT NOT NULL,
        client_id TEXT NOT NULL, venue_id TEXT, epoch INTEGER NOT NULL, generation INTEGER NOT NULL,
        state TEXT NOT NULL, asset TEXT NOT NULL, leg_id TEXT NOT NULL, effect TEXT NOT NULL,
        claim TEXT NOT NULL, filled TEXT NOT NULL, sent_ms INTEGER, terminal_ms INTEGER,
        PRIMARY KEY(account,intent), UNIQUE(account,client_id), UNIQUE(account,venue_id))""",
    """CREATE INDEX IF NOT EXISTS pool_outstanding ON pool_orders(account,state,asset)""",
    """CREATE TABLE IF NOT EXISTS pool_legs(
        account TEXT NOT NULL REFERENCES pool_owners(account), leg_id TEXT NOT NULL,
        asset TEXT NOT NULL, detail TEXT NOT NULL, closed_ms INTEGER,
        PRIMARY KEY(account,leg_id))""",
    """CREATE INDEX IF NOT EXISTS pool_open_legs ON pool_legs(account,asset,closed_ms)""",
    """CREATE TABLE IF NOT EXISTS pool_postings(
        account TEXT NOT NULL REFERENCES pool_owners(account), event_id TEXT NOT NULL,
        occurred_ms INTEGER NOT NULL, received_ms INTEGER NOT NULL, kind TEXT NOT NULL,
        payload TEXT NOT NULL, PRIMARY KEY(account,event_id))""",
    """CREATE INDEX IF NOT EXISTS pool_rebuild ON pool_postings(account,occurred_ms,event_id)""",
    """CREATE TABLE IF NOT EXISTS pool_exits(
        account TEXT NOT NULL REFERENCES pool_owners(account), leg_id TEXT NOT NULL,
        due_ms INTEGER NOT NULL, units TEXT NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(account,leg_id))""",
    """CREATE TABLE IF NOT EXISTS pool_marks(
        account TEXT PRIMARY KEY REFERENCES pool_owners(account),
        at_ms INTEGER NOT NULL, detail TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS pool_protection(
        account TEXT NOT NULL REFERENCES pool_owners(account), asset TEXT NOT NULL,
        due_ms INTEGER, verified_ms INTEGER, receipt TEXT, PRIMARY KEY(account,asset))""",
    """CREATE TABLE IF NOT EXISTS pool_seals(
        binding TEXT PRIMARY KEY, family TEXT NOT NULL, design TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS pool_tracking(
        scope TEXT NOT NULL, binding TEXT NOT NULL, spec TEXT NOT NULL,
        PRIMARY KEY(scope,binding))""",
    """CREATE TABLE IF NOT EXISTS pool_samples(
        scope TEXT NOT NULL, binding TEXT NOT NULL, event_id TEXT NOT NULL, at_ms INTEGER NOT NULL,
        payload TEXT NOT NULL, PRIMARY KEY(scope,binding,event_id),
        FOREIGN KEY(scope,binding) REFERENCES pool_tracking(scope,binding))""",
    """CREATE INDEX IF NOT EXISTS pool_sample_time ON pool_samples(scope,binding,at_ms)""",
    """CREATE TABLE IF NOT EXISTS pool_reviews(
        scope TEXT NOT NULL, binding TEXT NOT NULL, checkpoint INTEGER NOT NULL,
        at_ms INTEGER NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY(scope,binding,checkpoint))""",
    """CREATE TABLE IF NOT EXISTS pool_commands(
        scope TEXT NOT NULL, request_id TEXT NOT NULL, version INTEGER NOT NULL,
        at_ms INTEGER NOT NULL, action TEXT NOT NULL, digest TEXT NOT NULL, receipt TEXT NOT NULL,
        PRIMARY KEY(scope,request_id), UNIQUE(scope,version))""",
    """CREATE TABLE IF NOT EXISTS pool_lifecycle(
        scope TEXT NOT NULL, binding TEXT NOT NULL, version INTEGER NOT NULL,
        state TEXT NOT NULL, PRIMARY KEY(scope,binding))""",
    """CREATE TABLE IF NOT EXISTS pool_cycles(
        scope TEXT NOT NULL,strategy TEXT NOT NULL,cycle_id TEXT NOT NULL,
        at_ms INTEGER NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(scope,strategy,cycle_id))""",
    """CREATE TABLE IF NOT EXISTS pool_corrections(
        scope TEXT NOT NULL,strategy TEXT NOT NULL,cycle_id TEXT NOT NULL,
        external_id TEXT NOT NULL,delta TEXT NOT NULL,
        PRIMARY KEY(scope,external_id),
        FOREIGN KEY(scope,strategy,cycle_id) REFERENCES pool_cycles(scope,strategy,cycle_id))""",
    """CREATE TABLE IF NOT EXISTS pool_observations(
        scope TEXT NOT NULL, batch_id TEXT NOT NULL, as_of_ms INTEGER NOT NULL,
        revision TEXT NOT NULL, complete INTEGER NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(scope,batch_id))""",
    """CREATE INDEX IF NOT EXISTS pool_observed_scope ON pool_observations(scope,as_of_ms DESC)""",
    """CREATE TABLE IF NOT EXISTS portfolio_strict_preflights(
        trade_id TEXT PRIMARY KEY, attempt TEXT UNIQUE NOT NULL, terms TEXT NOT NULL,
        leverage INTEGER NOT NULL CHECK(leverage>0), is_cross INTEGER NOT NULL,
        claimed_ms INTEGER NOT NULL, confirmed_ms INTEGER,
        units TEXT NOT NULL, worst_price TEXT NOT NULL, upper_price TEXT NOT NULL,
        stop TEXT NOT NULL, reserved_usd TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS portfolio_strict_intents(
        event_key TEXT PRIMARY KEY, trade_id TEXT NOT NULL UNIQUE
          REFERENCES portfolio_strict_preflights(trade_id), refused_ms INTEGER)""",
    """CREATE TABLE IF NOT EXISTS portfolio_strict_submissions(
        trade_id TEXT PRIMARY KEY, account_tag TEXT NOT NULL, client_id TEXT NOT NULL,
        decision_id TEXT, submitted_ms INTEGER NOT NULL, asset TEXT NOT NULL, side TEXT NOT NULL,
        units TEXT NOT NULL, price_limit TEXT NOT NULL, stop TEXT NOT NULL, reserved_usd TEXT NOT NULL,
        UNIQUE(account_tag,client_id))""",
    """CREATE INDEX IF NOT EXISTS portfolio_strict_decision ON portfolio_strict_submissions(decision_id)""",
    """CREATE INDEX IF NOT EXISTS portfolio_strict_time ON portfolio_strict_submissions(submitted_ms)""",
    """CREATE TABLE IF NOT EXISTS portfolio_strict_context(
        trade_id TEXT PRIMARY KEY REFERENCES portfolio_strict_preflights(trade_id),
        scope_id TEXT NOT NULL, account_tag TEXT NOT NULL, source TEXT NOT NULL,
        strategy_id TEXT NOT NULL, asset TEXT NOT NULL, side TEXT NOT NULL, book TEXT,
        netted INTEGER NOT NULL, decision_id TEXT, at_ms INTEGER NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS portfolio_strict_scope ON portfolio_strict_context(scope_id, at_ms DESC)""",
    """CREATE INDEX IF NOT EXISTS portfolio_strict_subject
        ON portfolio_strict_context(scope_id,COALESCE(decision_id,trade_id))""",
    """CREATE TABLE IF NOT EXISTS portfolio_strict_acknowledgements(
        trade_id TEXT PRIMARY KEY REFERENCES portfolio_strict_submissions(trade_id),
        venue_id TEXT NOT NULL, stop_id TEXT, target_id TEXT, received_ms INTEGER NOT NULL,
        price TEXT, units TEXT, evidence TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS portfolio_first_protection(
        trade_id TEXT PRIMARY KEY REFERENCES portfolio_strict_acknowledgements(trade_id),
        kind TEXT NOT NULL, observed_ms INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS portfolio_stop_changes(
        seq INTEGER PRIMARY KEY, trade_id TEXT NOT NULL, scope TEXT NOT NULL, at_ms INTEGER NOT NULL,
        source TEXT NOT NULL, units TEXT NOT NULL, entry TEXT NOT NULL, previous_stop TEXT NOT NULL,
        stop TEXT NOT NULL, mark TEXT NOT NULL, risk_usd TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS portfolio_stop_trade ON portfolio_stop_changes(trade_id, seq)""",
    """CREATE TABLE IF NOT EXISTS portfolio_policies(
        scope TEXT NOT NULL, revision TEXT NOT NULL, parent_revision TEXT,
        effective_ms INTEGER NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(scope, revision))""",
    """CREATE TABLE IF NOT EXISTS portfolio_batches(
        batch_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL, scope TEXT NOT NULL, mode TEXT NOT NULL,
        run_id TEXT NOT NULL, policy_revision TEXT, as_of_ms INTEGER NOT NULL, complete INTEGER NOT NULL,
        expected INTEGER NOT NULL, received INTEGER NOT NULL, summary TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS portfolio_batch_recent
        ON portfolio_batches(scope, mode, as_of_ms DESC, batch_id DESC)""",
    """CREATE INDEX IF NOT EXISTS portfolio_batch_run ON portfolio_batches(run_id, mode, as_of_ms)""",
    """CREATE TABLE IF NOT EXISTS portfolio_inputs(
        batch_id TEXT PRIMARY KEY REFERENCES portfolio_batches(batch_id), payload TEXT NOT NULL,
        digest TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS portfolio_decisions(
        decision_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES portfolio_batches(batch_id),
        intent_id TEXT NOT NULL, strategy_id TEXT NOT NULL, asset TEXT NOT NULL,
        side TEXT NOT NULL, stage TEXT NOT NULL, family TEXT NOT NULL, outcome TEXT NOT NULL,
        reason TEXT, as_of_ms INTEGER NOT NULL, payload TEXT NOT NULL,
        UNIQUE(batch_id, intent_id))""",
    """CREATE INDEX IF NOT EXISTS portfolio_decision_recent
        ON portfolio_decisions(as_of_ms DESC, decision_id DESC)""",
    """CREATE INDEX IF NOT EXISTS portfolio_decision_strategy
        ON portfolio_decisions(strategy_id, as_of_ms DESC, decision_id DESC)""",
    """CREATE INDEX IF NOT EXISTS portfolio_decision_asset ON portfolio_decisions(asset, outcome, as_of_ms)""",
    """CREATE TABLE IF NOT EXISTS portfolio_events(
        seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, event_id TEXT NOT NULL, kind TEXT NOT NULL,
        subject TEXT NOT NULL, occurred_ms INTEGER NOT NULL, received_ms INTEGER NOT NULL, payload TEXT NOT NULL,
        UNIQUE(scope, event_id))""",
    """CREATE INDEX IF NOT EXISTS portfolio_event_subject ON portfolio_events(scope, subject, seq)""",
    """CREATE INDEX IF NOT EXISTS portfolio_event_time ON portfolio_events(scope, kind, occurred_ms)""",
    """CREATE INDEX IF NOT EXISTS portfolio_exit_time ON portfolio_events(occurred_ms)
       WHERE kind='exit_report'""",
    """CREATE TABLE IF NOT EXISTS portfolio_owners(
        scope TEXT PRIMARY KEY, revision TEXT NOT NULL, generation INTEGER NOT NULL, epoch INTEGER NOT NULL,
        state TEXT NOT NULL, owner TEXT NOT NULL, snapshot_id TEXT NOT NULL, incident TEXT,
        active_batch TEXT, policy_digest TEXT NOT NULL, roster_digest TEXT NOT NULL, as_of_ms INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS portfolio_reservations(
        scope TEXT NOT NULL, intent_id TEXT NOT NULL, decision_id TEXT NOT NULL UNIQUE
          REFERENCES portfolio_decisions(decision_id),
        version INTEGER NOT NULL, epoch INTEGER NOT NULL, state TEXT NOT NULL, terms TEXT NOT NULL,
        quantity TEXT NOT NULL, filled TEXT NOT NULL, reserved_risk_usd TEXT NOT NULL,
        reserved_margin_usd TEXT NOT NULL, open_risk_usd TEXT NOT NULL, expires_ms INTEGER NOT NULL,
        trade_id TEXT, client_id TEXT, venue_id TEXT, sent_ms INTEGER, protected INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(scope, intent_id), UNIQUE(scope, trade_id), UNIQUE(scope, client_id), UNIQUE(scope, venue_id))""",
    """CREATE INDEX IF NOT EXISTS portfolio_claim_state ON portfolio_reservations(scope, state, expires_ms)""",
    """CREATE TABLE IF NOT EXISTS portfolio_rehearsal_trades(
        trade_id TEXT PRIMARY KEY, decision_id TEXT NOT NULL UNIQUE REFERENCES portfolio_decisions(decision_id),
        scope TEXT NOT NULL, asset TEXT NOT NULL, side TEXT NOT NULL, strategy_id TEXT NOT NULL, status TEXT NOT NULL,
        opened_ms INTEGER NOT NULL, open_units TEXT NOT NULL, entry_value_usd TEXT NOT NULL, fees_usd TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS portfolio_rehearsal_positions(
        trade_id TEXT PRIMARY KEY REFERENCES portfolio_rehearsal_trades(trade_id), scope TEXT NOT NULL,
        units TEXT NOT NULL, margin_usd TEXT NOT NULL, stop TEXT NOT NULL, protection_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS portfolio_run_batches(
        path_id TEXT NOT NULL, batch_id TEXT NOT NULL REFERENCES portfolio_batches(batch_id),
        run_id TEXT NOT NULL, PRIMARY KEY(path_id,batch_id))""",
    """CREATE INDEX IF NOT EXISTS portfolio_batch_paths ON portfolio_run_batches(batch_id,path_id)""",
    """CREATE TABLE IF NOT EXISTS portfolio_trials(
        trial_id TEXT PRIMARY KEY, scope TEXT NOT NULL, registered_ms INTEGER NOT NULL, start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL, manifest TEXT NOT NULL, engine TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS portfolio_trial_dates ON portfolio_trials(scope,start_ms,end_ms)""",
    """CREATE TABLE IF NOT EXISTS portfolio_trial_inputs(
        run_id TEXT PRIMARY KEY, trial_id TEXT REFERENCES portfolio_trials(trial_id),
        accepted INTEGER NOT NULL CHECK(accepted IN (0,1)), result TEXT NOT NULL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS portfolio_trial_first_input
       ON portfolio_trial_inputs(trial_id) WHERE accepted=1""",
    """CREATE TABLE IF NOT EXISTS pool_campaigns(
        trial_id TEXT PRIMARY KEY REFERENCES portfolio_trials(trial_id), scope TEXT NOT NULL,
        declaration TEXT NOT NULL, opened_ms INTEGER NOT NULL, final_ms INTEGER,
        result TEXT)""",
    """CREATE TABLE IF NOT EXISTS pool_frames(
        trial_id TEXT NOT NULL REFERENCES pool_campaigns(trial_id), at_ms INTEGER NOT NULL,
        captured_ms INTEGER NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(trial_id,at_ms))""",
    """CREATE TABLE IF NOT EXISTS portfolio_runs(
        run_id TEXT PRIMARY KEY, scope TEXT NOT NULL, created_ms INTEGER NOT NULL,
        manifest TEXT NOT NULL, result TEXT NOT NULL)""",
)


def install(conn: sqlite3.Connection) -> None:
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trades'"
    ).fetchone():
        conn.execute("""CREATE INDEX IF NOT EXISTS portfolio_open_book ON trades(id)
                        WHERE upper(status)='OPEN' AND lower(COALESCE(execution_type,'live'))='live'""")
    for statement in _TABLES:
        conn.execute(statement)
