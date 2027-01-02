# Upgrade and recover a Forven installation

Use a planned maintenance window for this migration. Read this page before starting a newer checkout, even if you intend to use a different port. It can open the same profile, apply migrations and resume workers. Earlier launchers keep their original update behavior until replaced.

**Upgrading from v1.2.0** adds APSW for verified database snapshots. The v1.2.0 updater checks for it before switching code, so it cannot run the new installer itself. After the backup and recovery checks below, eligible Git installations can use the [one-time helper](#prepare-a-v120-git-installation) to install and verify just this dependency. Keep the previous checkout and environment together for rollback.

For shared capital, run the [existing-account compatibility check](EXECUTION_UPGRADE.md) before stopping a running owner or switching allocation modes.

### Before upgrading an existing profile

Keep this candidate in an isolated paper profile until it has been approved. Engine 15 changes how long a direct open-interest observation is usable. Stamped results from earlier engines become stale. The existing sweeper can requeue eligible research and reconsider eligible failed-gate archives. Pre-14 archives continue to require manual review. Do not treat a recheck as permission to repeat a held-back test.

Record the effective limits and the saved settings separately. This build caps drawdown and daily loss at 20% and 6% on mainnet and 25% and 8% on testnet. A previously saved larger limit stays stored. Check whether the existing one-time readiness migration ran. On profiles missing its marker, it can enable a stored disabled confidence gate and research holdout on first startup. Record the previous choices before any upgrade.

Preserve [agent reservations and late receipts](agent-research/agent-billing-recovery.md), explicit idea submission IDs, and [unconfirmed maker closes](EXECUTION_UPGRADE.md#unconfirmed-maker-closes) with the database. An older application may ignore these holds. If a request might have been sent, stop new work and reconcile it before resuming on either version. Restoring a database cannot undo an external effect.

## 1. Record the starting state

- Record the exact revision, package version, active profile, data and result locations, environment, network and last successful reconciliation. Keep this record private.
- Check open positions, protective orders, pending requests, jobs, bots, scheduled tasks, automation settings and risk limits. If stopping would interrupt monitoring or leave an account in doubt, defer the update.
- Identify automatic restarts, launchers, watchdogs and other writers using this profile. Arrange a safe stop for all of them. Keep the old application, environment and source available for rollback.
- Record which services were intentionally stopped. Pause scheduled watchdogs and start-on-boot entries before shutdown. For a console launch, press Ctrl+C in the original console and wait for shutdown. The Windows desktop launcher cannot reliably identify older supervisors started with a relative script path. For a desktop launch, use **Stop Forven**. Closing the desktop window leaves services running. Verify that the old supervisor and workers have exited.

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

For release engineering, the [recovery rehearsal](RELEASING.md#upgrade-and-rollback-rehearsal) uses synthetic records. It supports v0.6.0, v0.7.0, v1.0.0, v1.1.0 and v1.2.0. Each run starts with 5,001 results, upgrades and adds one result, restores the 5,002-result copy, rolls back to 5,001 and verifies the independent newer copy still has 5,002. The drill checks stored records, files and bot memory. It cannot establish provider access, merge two ledgers or undo external activity.

## 4. Install and start the selected revision

### Prepare a v1.2.0 Git installation

Use this shortcut only for a clean v1.2.0 Git checkout with a working editable install in its own `.venv` or `venv`. Keep Forven and its watchdogs stopped. If you need to preserve the original environment in place, use the [fresh installation](#fresh-installation) instead.

From the approved release's [update helper](../scripts/prepare_v12_update.py) page, choose **Download raw file**. Save the file outside the checkout. In the existing checkout, use the command for your platform, replacing the example path with the saved file's path. Use `venv` in place of `.venv` if that is the environment your launcher uses.

**Windows PowerShell**

```powershell
.\.venv\Scripts\python.exe -I "$HOME\Downloads\prepare_v12_update.py"
```

**macOS and Linux**

```bash
./.venv/bin/python -I "$HOME/Downloads/prepare_v12_update.py"
```

The helper checks the installation, installs the pinned APSW wheel if missing and tests the SQLite snapshot reader in memory. It leaves the source and profile alone. If it fails, keep services stopped and use a fresh environment.

After a successful check, skip the fresh installation commands. Follow the [startup checks](#startup-checks), start v1.2.0 with the usual launcher and choose **Settings → System → Updates → Check now**. Open **See what's new**, review the release and choose **Update now**. Complete step 5 before resuming automation.

### Fresh installation

For a source installation, use Python 3.11.5 or later, plus Node.js 20.19+ on 20.x, 22.12+ on 22.x or 24+. Start in the approved checkout with a fresh shell and **no existing `.venv` in that checkout**. Keep the previous environment with its matching source. Creating a virtual environment over an old one can leave incompatible packages such as `orjson` installed. Stop at the first failed command.

**Windows PowerShell.** Both the Windows launcher and watchdog look for `.venv\Scripts\python.exe` in the checkout, even if another environment is active. Use the intended Python interpreter to create it.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m forven.preflight
npm.cmd ci --prefix .\frontend
.\.venv\Scripts\python.exe -m forven.frontend_deps verify
```

**macOS and Linux.** Keep the environment active in the shell used for startup.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m forven.preflight
(cd frontend && npm ci)
python -m forven.frontend_deps verify
```

Resolve every preflight failure before starting. If the dashboard install was interrupted, rerun the npm command with services stopped, then repeat dashboard verification. A partial `node_modules` directory can prevent automatic installation on Windows. Keep the databases intact. For a packaged installation, use the matching backend and dashboard from the same approved build.

### Startup checks

**Before starting an existing exchange profile**, verify the original wallet, network, books, positions and open orders against the venue. Older recovery records may lack a wallet identifier. If you cannot confirm the account and network, defer the upgrade. Switching to Paper does not disconnect wallets used by existing live strategies or bots.

- For an environment wallet, set `FORVEN_HL_USE_TESTNET` in the launch environment. Use `true` for Testnet or `false` for Mainnet to match the verified network. Saving just the network in Settings can make Forven ignore the environment wallet, even without a saved key. Check which source is active before relying on the environment.
- For a wallet saved in **Settings → Exchange**, confirm the original network there. Keep the existing wallet and signer in place.

Check the destination paths, launcher environment and startup settings before starting one instance. The Bash launcher sources a repository `.env` if present. Keep the bind local with `FORVEN_BIND_HOST=127.0.0.1` and automation disabled during verification. Use the [launcher instructions](FIRST_RUN_CHECKLIST.md) for your operating system. The example environment overrides are for an isolated paper setup. For an existing profile, keep the verified launch settings and skip the installation steps already completed above.

**If you used Stop Forven on Windows**, the same checkout remembers the stop. Both `start_all.ps1` and the batch file can exit successfully without starting services. Leave the stop markers intact. When ready to resume both the API and dashboard, use the intended account and profile. If the [desktop launcher](desktop-launcher.md#windows) needs elevation, open PowerShell as administrator under that account and restore the verified launch environment. Open the updated launcher from that shell and choose **Start Forven**. This clears both individual service stops as well. Keep the installation stopped if either service must remain off.

```powershell
powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File .\launcher.ps1
```

Allow time for backup verification before the API opens its port. A direct pre-migration backup gets nine minutes per 3 GiB of database size, with a nine-minute minimum and a 30-minute maximum. Scheduled backups keep their existing limit. On large profiles, indexing task history can take additional time. Wait for the launcher to finish. If the archive is unavailable or verification fails, restore access and retry with the same profile. Do not delete locks or migration records.

### Expected changes

- **Schema and recovery.** Startup applies outstanding schema changes. Recorded one-time migrations stay recorded. Check Diagnostics and Operations for interrupted replays, validation recovery, stale locks and pending jobs before resubmitting work.
- **Interrupted work.** Startup resumes eligible tasks from their last completed round, with at most two automatic restart attempts per task. Review blocked runs, outstanding provider receipts and uncertain tool outcomes before retrying. An already registered strategy should not be submitted a second time.
- **Scheduled jobs.** Check that disabled jobs remain off and custom schedules are unchanged. Missing default jobs are restored individually. The next scheduled Binance Vision import rechecks coverage because older versions could mark a failed download complete. Failed imports can retry on the next run.
- **Backtest engine 15.** Screening and parameter selection must finish before independent confirmation. Old reports retain their provenance. Eligible evidence can queue for revalidation. Overlapping or unverifiable periods need separate review. Check marked returns, drawdown, fees, funding coverage and the dates scored before comparing results. See [strategy progression and rollout](ALPHA_PIPELINE.md).
- **Existing live strategies.** A stale engine or an unverified admission can pause new entries. Check position reconciliation and exits first. An older, otherwise identical verified contract can still supply protective exit settings. Review the unchanged live configuration under **Execution check** before resuming entries. Paper-only rechecks cannot approve real-money exposure. Inspect the probation record and its sizing history even when the strategy label says live.
- **Automatic paper rechecks.** With the scheduler running, Forven replays unchanged paper settings on the original scored dates. In Manual mode, checks already in progress can finish and new automatic checks wait. Forven retries earlier history holds caused by warmup dates once. Open positions keep their exits and wait for closure. Follow progress in the Forge or under **Paper rechecks** in Operations. A pass applies only to paper. Probation and live trading still require their own evidence and approvals.
- **Wallets.** Reload the dashboard after upgrading. Open Settings and verify the account, network and sub-account addresses before confirming any action. Direct API clients must include the reviewed `wallet_scope` from `GET /api/wallets` as `expected_wallet_scope` in wallet POST bodies or the DELETE query. A missing or outdated review returns HTTP 409. Refresh and review the current destinations before proceeding. If a transfer response was interrupted, reconcile it before trying again.
- **Live wallets without a network.** In Live mode, a missing or unrecognized wallet network holds new entries. Confirm the original network at the source described above, restart with the original account and check reconciliation in Live Trades. If Settings blocks the change, keep the hold in place and verify the original wallet, positions and orders before continuing.
- **Outstanding orders.** Keep the original account, network, books and registered wallets in place while positions or orders are open. If startup recorded orders that have since cleared, verify them at the venue and restart on the same account to refresh the order count before changing routing.
- **Historical funding.** A funding history backfill can repair gaps within a saved series using verified monthly archives. Overlapping timestamps and rates must agree. Inspect remaining gaps and errors before retrying a data hold. Preserve both the original evidence and the matching market files. Backfills can change the data fingerprint even when the strategy and dates match.
- **Existing probation positions.** An execution report ready for review requires a separate operator decision. A new approval can resume real entries. Check exits and protective orders first. The monitor keeps historical losses while size increases need verified trades from the current approval period. Review automatic size settings before checking costs for shared positions. See [paper rechecks and live cost verification](ALPHA_PIPELINE.md#which-live-trades-can-earn-a-larger-size).
- **Recheck speed.** Forven can run two paper rechecks at once when both the Gauntlet worker limit and backtest subprocess budget are at least three. The second check uses spare capacity on hosts with at least eight logical CPUs and 4 GiB of available memory. Smaller installations continue one at a time.
- **Market identity.** With automatic Quick Screen enabled, Gauntlet can correct a conflicting internal asset parameter when the saved market, screen, confirmation and source agree. It records the correction and restarts validation from Quick Screen. Conflicting evidence, pending approvals and existing held-back tests stay on review.
- **Strategy evidence.** A demonstration, experiment or diagnostic run cannot qualify as an ordinary baseline. Pending work, unavailable evidence and infrastructure issues are separate from measured failures. An `untestable:<code>` archive identifies a testing problem. Review approvals, paper capacity, probation state and mandatory graduation checks before changing any automation.
- **Bot memory.** Place the complete stopped Chroma 1.x snapshot under `chroma/bots` before the first regular read for each bot. Forven imports materialized observations once per bot into `bot-memory.sqlite3`. FTS5 keyword recall can change order and relevance. Search alone does not start an import. Preserve the archive and the new store. They do not synchronize. See [bot memory migration](BOT_MEMORY.md).
- **Agent guidance.** Startup preserves nonempty workspace instructions. Review local role documents and provider destinations before resuming paid work. New defaults do not replace existing operator guidance.

### Review older installations, including the June 2026 migrations

- Keep `~/.juddex` and `~/.judex` in your backup if present. On first launch, the default profile imports legacy SQLite databases into `~/.forven` using committed snapshots. It keeps existing databases and can recover an old `juddex.db` left in that folder by an earlier rename. A separate `FORVEN_HOME` uses its own workspace. If the old profile keys disagree or a database has only a journal left, recover the matching files before restarting.
- If an empty default database already exists and hides your legacy work, stop both versions and back up both profiles. Run `python scripts/migrate_juddex_home.py` from the checkout to import data from `~/.juddex`. It can replace a populated database when the older database contains more strategies. It backs up a replaced database beside the original and preserves the legacy folder. Check records, keys and workspace files before removing any copy. The optional `--cleanup` deletes the old folder only on a complete import.
- Existing operational strategy IDs stay attached to workflows, reports, positions and probation. Standalone built-in and ad-hoc report references can still receive an S number. If a Gauntlet step lacks its workflow, preserve the original evidence and compare against a matching backup. Do not assign it to another strategy.
- If a database predates schema version 10 and contains live strategies or open positions, startup pauses for reconciliation. Keep the original application and the matching snapshot available. Never change a schema number to bypass this check.

- An existing paper book without a cutoff can receive a go-live timestamp to prevent a historical flood of duplicate trades. Pre-upgrade trades can remain visible while fresh qualifying evidence accumulates. Do not clear the book to advance a gate.
- Check pending requests in Agents after upgrading. Older task numbers can change. A request follows its original task only when the link is unambiguous. A task with several open reviews stays blocked until the reviews are resolved. If two historical tasks share a number, compare the original records in your backup before acting.
- A one-time migration can rewrite pure indicator imports in custom source from `forven.scanner` to `forven.strategies.indicators`. Compare the files against your backup. Strategies that fetch their own series or import unsupported modules can be refused. Rework them to use data supplied by the engine before testing again.
- If the upgrade detects duplicate open trades while adding the unique index, it stops without closing those positions or freeing their reservations. Keep the snapshot and reconcile against the original account before retrying. Never mark a position closed just to make the migration pass.
- **Review the live position cap even if you previously set it yourself.** An older migration could change a saved `max_concurrent_positions` of 1 to 5. Version 1.0.0 preserves saved caps when first applying the migration. It does not reverse a change already recorded by an older release. An absent live count defaults to 5.
- **The old mainnet ceiling of 10 positions no longer applies.** Outside shared-coin netting, a saved limit above 10 now applies as entered, and an explicit zero removes the fixed count. The main wallet uses slot capacity under [shared-coin netting](live-netting.md). Portfolio risk limits still apply. Verify the effective value in Settings before any exchange activity.

## 5. Verify before resuming

Confirm the intended release version, revision, profile, execution mode and health. Open saved reports and strategy links. Compare counts, settings and risk limits. Check jobs, pending approvals, bots and per-bot observations. Compare behavior in simulation before resuming any automation.

Restore only previously intended automatic starts, pointing to the verified checkout and environment. For an existing Linux [start-on-boot setup](desktop-launcher.md#start-on-boot), rerun `./launcher.sh autostart on` there to refresh the saved path and startup timeout. On Windows check the scheduled watchdog's account and script path before re-enabling it. Leave old registrations disabled, including during rollback.

**Paper is the only supported execution mode.** Testnet submits exchange orders. Mainnet can risk real funds during probation. Keep automatic entry and graduation disabled during the upgrade. If the installation previously used an exchange, independently reconcile orders, fills, balances, positions, stops and wallet identity. A stale or empty reading cannot confirm closure.

### Optional research pilot

Keep both Phase 4 processes stopped during migration. The additive `2026_12_research_authority` and `2026_12_research_recovery` migrations preserve existing mission ownership, assign earlier work the operator initiator and add policy, worker, decision and runner records. Verify prior mission IDs, evidence and receipt totals on the isolated copy. Check the saved grant and effective restrictions before any restart. A copied profile may already contain an active grant. Do not launch a second consumer against a restore.

For rollback, [revoke the grant and reconcile work](agent-research/phase-4-pilot.md#recovery-and-rollback) before removing switches. Verify the legacy schedule and pending independent workflows. Restore the complete matching backup when reverting binaries. Keep the original and restored schedulers from running together.

## If anything differs

Stop the rollout. Preserve the failed installation and a second, current snapshot before restoring anything. Keep a record of all activity since the earlier snapshot. Restore the old revision **with its matching pre-upgrade snapshot** in a separate location. Never open a new schema in old code or copy an old database over the only newer ledger.

Compare the independent snapshots and reconcile external activity before resuming. Do not replay an uncertain request. Retain the newer snapshot for forward recovery. See [when an update fails](RELEASING.md#when-an-update-fails).

## Future updates

For eligible Git installations, **Settings → System → Updates** offers Stable release tags by default. Latest tracks the configured branch head. `FORVEN_UPDATE_CHANNEL` can lock the selection. Use a clean checkout on the expected branch. The updater only fast-forwards and checks the target’s Python requirements first. If dashboard dependencies change, the launcher prepares a separate npm tree before switching. The first update after a manual `npm ci` can also require this step because the manual install lacks the launcher's lockfile stamp.

After a restart, the dashboard checks for a different backend boot on the same installation and the requested revision. Stable also checks the release tag. Verify health, jobs and account state separately.

If dependency preparation fails after the checkout advances, an older process can still be running. Check the actual revision and launcher logs. At **Restart unverified**, **Retry** only checks for the replacement backend. If startup was deferred, follow the maintenance steps above, resolve dependency failures with services stopped and start the selected revision once before retrying verification.
