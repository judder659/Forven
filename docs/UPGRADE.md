# Upgrade to Forven 1.0.0

Use a planned maintenance window for this migration. Read this page before starting a newer checkout, even if you intend to use a different port. It can open the same profile, apply migrations and resume workers. Earlier launchers keep their original update behavior until replaced.

For shared capital, run the [existing-account compatibility check](EXECUTION_UPGRADE.md) before stopping a running owner or switching allocation modes.

### Phase 0 candidate

Keep this candidate in an isolated paper profile until it has been approved. Engine 15 changes how long a direct open-interest observation is usable. Stamped results from earlier engines become stale. The existing sweeper can requeue eligible research and reconsider eligible failed-gate archives. Pre-14 archives continue to require manual review. Do not treat a recheck as permission to repeat a held-back test.

Record the effective limits and the saved settings separately. This build caps drawdown and daily loss at 20% and 6% on mainnet and 25% and 8% on testnet. A previously saved larger limit stays stored. Check whether the existing one-time readiness migration ran. On profiles missing its marker, it can enable a stored disabled confidence gate and research holdout on first startup. Record the previous choices before any upgrade.

Preserve [agent reservations and late receipts](agent-research/agent-billing-recovery.md), explicit idea submission IDs, and [unconfirmed maker closes](EXECUTION_UPGRADE.md#unconfirmed-maker-closes) with the database. An older application may ignore these holds. If a request might have been sent, stop new work and reconcile it before resuming on either version. Restoring a database cannot undo an external effect.

## 1. Record the starting state

- Record the exact revision, package version, active profile, data and result locations, environment, network and last successful reconciliation. Keep this record private.
- Check open positions, protective orders, pending requests, jobs, bots, scheduled tasks, automation settings and risk limits. If stopping would interrupt monitoring or leave an account in doubt, defer the update.
- Identify automatic restarts, launchers, watchdogs and other writers using this profile. Arrange a safe stop for all of them. Keep the old application, environment and source available for rollback.

## 2. Back up the complete installation

Stop all writers and verify the databases are closed before making a directory copy. **A live copy of `forven.db` alone can omit committed changes still in its write-ahead log.** A managed database backup covers the main database only. Keep a separate, access-controlled snapshot outside managed retention.

| Preserve | Include |
|---|---|
| Whole profile | `FORVEN_HOME` (default `~/.forven`), `forven.db`, `forven_lab.db`, `bot-memory.sqlite3` if present, all SQLite sidecars, `chroma/bots`, workspace, settings, authentication files, backups and local configuration. |
| Code and environment | The matching checkout or package, local edits, `forven/strategies/custom/`, private `.env` files and original launcher configuration. Ignored files may be missing from a Git archive. |
| Market data and reports | Actual storage trees, including repository files and external `FORVEN_DATA_DIR` and `FORVEN_REPO_RESULTS_DIR` overrides. |
| Encryption key | Preserve the original key separately in protected recovery storage. A profile copy alone may omit it. |

If you supply `FORVEN_ENCRYPTION_KEY`, retain the original value in your secret store. Otherwise check `%LOCALAPPDATA%\Forven\.forven_key` on Windows or `$XDG_CONFIG_HOME/forven/.forven_key` (default `~/.config/forven/.forven_key`) on macOS and Linux. Older profiles can contain `.forven_key` inside the home directory. The application can copy a legacy key into the preferred location. Never overwrite an unrelated installation’s key.

If encrypted data exists and the matching key is unavailable, restore that key before continuing. Generating a replacement cannot decrypt the existing data. Do not put secrets, profile archives or unredacted logs in issue reports.

## 3. Rehearse recovery

If you use [Storage & archives](USER_MANUAL.md#store-backups-and-older-results-on-another-drive), keep the archive, private catalog and recovery passphrase. Decrypt each required file into a new local folder before verification. Keep scheduled transfers off in rehearsal profiles to protect the original archive. For missing Gauntlet parent records, see [offline recovery](REPAIR_DETACHED_GAUNTLET.md).

**Check the backup route before upgrading.** A profile set to automatically move scheduled backups to a separate mounted archive requires that same volume and its marker, the original profile encryption key, enough local write-log space, and the SQLite shell bundled with the pinned APSW wheel. Use a fresh environment with the updated dependencies. A direct pre-migration backup is encrypted and verified on the server before schema changes begin. A failed attempt stops the upgrade. Preserve the previous verified archive and fix the cause before retrying. The Settings receipt describes the last attempt recorded by the running version. A local manual backup or an earlier receipt cannot prove the current connection works.

1. Keep the backup untouched. Restore a separate working copy in isolation. Verify file hashes, result identifiers and counts, custom strategy source, settings and workspace documents before allowing any writes.
2. Run SQLite `PRAGMA integrity_check` and `PRAGMA foreign_key_check` on each restored database. Require `ok` and no foreign-key violations. Investigate any difference before continuing.
3. For application testing, use a disposable copy without usable credentials, external connectivity, enabled integrations or execution workers. Isolate the OS configuration directory, profile, source, data and results. Never start a second worker against the original database. The launcher switches for the separate daemon and Discord bot do not disable all API workers.
4. Compare the migrated copy with the original. Account for expected schema changes, imported observations and queued revalidation. Check both an older report and a newly saved paper-only example. Test restoring the old snapshot with its matching old code in another directory.

For release engineering, the [recovery rehearsal](RELEASING.md#100-recovery-rehearsal) uses synthetic records. Its default path starts at v0.6.0 with 5,001 results, upgrades and adds one result, restores the 5,002-result copy, rolls back to 5,001 and verifies the independent newer copy still has 5,002. The drill checks stored records, files and bot memory. It cannot establish provider access, merge two ledgers or undo external activity.

## 4. Install and start the selected revision

For a source installation, select the approved revision and use a fresh virtual environment. Use Python 3.11.5 or later, plus Node.js 20.19+ on 20.x, 22.12+ on 22.x or 24+. From the repository root, with the new environment active, run the following.

```bash
python -m pip install -e .
python -m forven.preflight
cd frontend
npm ci
cd ..
```

Resolve every preflight failure before starting. An older environment may still contain `orjson`. Recreate the environment without changing the databases. For a packaged installation, use the matching backend and dashboard from the same approved build.

Check the destination paths, launcher environment, startup settings and network before starting one instance. The Bash launcher sources a repository `.env` if present. Keep the bind local with `FORVEN_BIND_HOST=127.0.0.1`. Use paper mode and keep automation disabled during verification. See [launcher instructions](FIRST_RUN_CHECKLIST.md).

### Expected changes

- **Schema and recovery.** Startup applies outstanding schema changes. Recorded one-time migrations stay recorded. Check Diagnostics and Operations for interrupted replays, validation recovery, stale locks and pending jobs before resubmitting work.
- **Backtest engine 14.** Screening and parameter selection must finish before independent confirmation. Old reports retain their provenance. Eligible evidence can queue for revalidation. Overlapping or unverifiable periods need separate review. Check marked returns, drawdown, fees, funding coverage and the dates scored before comparing results. See [strategy progression and rollout](ALPHA_PIPELINE.md).
- **Existing live strategies.** A stale engine or an unverified admission can pause new entries. Check position reconciliation and exits first. An older, otherwise identical verified contract can still supply protective exit settings. Review the unchanged live configuration under **Execution check** before resuming entries. Paper-only rechecks cannot approve real-money exposure. Inspect the probation record and its sizing history even when the strategy label says live.
- **Automatic paper rechecks.** With the scheduler running, Forven replays unchanged paper settings on the original scored dates. It retries earlier history holds caused by warmup dates once. Open positions keep their exits and wait for closure. Follow progress in the Forge or under **Paper rechecks** in Operations. A pass applies only to paper. Probation and live trading still require their own evidence and approvals.
- **Historical funding.** A funding history backfill can repair gaps within a saved series using verified monthly archives. Overlapping timestamps and rates must agree. Inspect remaining gaps and errors before retrying a data hold. Preserve both the original evidence and the matching market files. Backfills can change the data fingerprint even when the strategy and dates match.
- **Existing probation positions.** An execution report ready for review requires a separate operator decision. A new approval can resume real entries. Check exits and protective orders first. The monitor keeps historical losses while size increases need verified trades from the current approval period. Review automatic size settings before checking costs for shared positions. See [paper rechecks and live cost verification](ALPHA_PIPELINE.md#which-live-trades-can-earn-a-larger-size).
- **Recheck speed.** Forven can run two paper rechecks at once when both the Gauntlet worker limit and backtest subprocess budget are at least three. The second check uses spare capacity on hosts with at least eight logical CPUs and 4 GiB of available memory. Smaller installations continue one at a time.
- **Market identity.** With automatic Quick Screen enabled, Gauntlet can correct a conflicting internal asset parameter when the saved market, screen, confirmation and source agree. It records the correction and restarts validation from Quick Screen. Conflicting evidence, pending approvals and existing held-back tests stay on review.
- **Strategy evidence.** A demonstration, experiment or diagnostic run cannot qualify as an ordinary baseline. Pending work, unavailable evidence and infrastructure issues are separate from measured failures. An `untestable:<code>` archive identifies a testing problem. Review approvals, paper capacity, probation state and mandatory graduation checks before changing any automation.
- **Bot memory.** Place the complete stopped Chroma 1.x snapshot under `chroma/bots` before the first regular read for each bot. Forven imports materialized observations once per bot into `bot-memory.sqlite3`. FTS5 keyword recall can change order and relevance. Search alone does not start an import. Preserve the archive and the new store. They do not synchronize. See [bot memory migration](BOT_MEMORY.md).
- **Agent guidance.** Startup preserves nonempty workspace instructions. Review local role documents and provider destinations before resuming paid work. New defaults do not replace existing operator guidance.

### Review older installations, including the June 2026 migrations

- Existing operational strategy IDs stay attached to workflows, reports, positions and probation. Standalone built-in and ad-hoc report references can still receive an S number. If a Gauntlet step lacks its workflow, preserve the original evidence and compare against a matching backup. Do not assign it to another strategy.
- If a database predates schema version 10 and contains live strategies or open positions, startup pauses for reconciliation. Keep the original application and the matching snapshot available. Never change a schema number to bypass this check.

- An existing paper book without a cutoff can receive a go-live timestamp to prevent a historical flood of duplicate trades. Pre-upgrade trades can remain visible while fresh qualifying evidence accumulates. Do not clear the book to advance a gate.
- A one-time migration can rewrite pure indicator imports in custom source from `forven.scanner` to `forven.strategies.indicators`. Compare the files against your backup. Strategies that fetch their own series or import unsupported modules can be refused. Rework them to use data supplied by the engine before testing again.
- If the upgrade detects duplicate open trades while adding the unique index, it stops without closing those positions or freeing their reservations. Keep the snapshot and reconcile against the original account before retrying. Never mark a position closed just to make the migration pass.
- **Review the live position cap even if you previously set it yourself.** An older migration could change a saved `max_concurrent_positions` of 1 to 5. Version 1.0.0 preserves saved caps when first applying the migration. It does not reverse a change already recorded by an older release. Verify the effective value against the intended limit before any exchange activity.

## 5. Verify before resuming

Confirm version 1.0.0, the expected revision, profile, execution mode and health. Open saved reports and strategy links. Compare counts, settings and risk limits. Check jobs, pending approvals, bots and per-bot observations. Compare behavior in simulation before resuming any automation.

**Paper is the only supported execution mode.** Testnet submits exchange orders. Mainnet can risk real funds during probation. Keep automatic entry and graduation disabled during the upgrade. If the installation previously used an exchange, independently reconcile orders, fills, balances, positions, stops and wallet identity. A stale or empty reading cannot confirm closure.

## If anything differs

Stop the rollout. Preserve the failed installation and a second, current snapshot before restoring anything. Keep a record of all activity since the earlier snapshot. Restore the old revision **with its matching pre-upgrade snapshot** in a separate location. Never open a new schema in old code or copy an old database over the only newer ledger.

Compare the independent snapshots and reconcile external activity before resuming. Do not replay an uncertain request. Retain the newer snapshot for forward recovery. See [when an update fails](RELEASING.md#when-an-update-fails).

## Future updates

For eligible Git installations, **Settings → System → Updates** offers Stable release tags by default. Latest tracks the configured branch head. `FORVEN_UPDATE_CHANNEL` can lock the selection. Use a clean checkout on the expected branch. The updater only fast-forwards and checks the target’s Python requirements first. If dashboard dependencies change, the launcher prepares a separate npm tree before switching.

After a restart, the dashboard checks for a different backend boot on the same installation and the requested revision. Stable also checks the release tag. Verify health, jobs and account state separately. A failed preparation can leave an older process running. Check the actual checkout and logs before retrying.
