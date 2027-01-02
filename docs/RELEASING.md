# Releasing

Installs on the Stable update channel (the default) only see **releases**: annotated
`vX.Y.Z` tags on main. The `Release` workflow (`.github/workflows/release.yml`, script
`scripts/release.py`) cuts them; nobody tags by hand.

## Manual major release

Keep the candidate in draft until the release owner approves rollout. Weekly and
hotfix runs stop if either main or the selected commit crosses a major version.
A green check or a successful preview grants no permission to publish.

In a clean checkout with the previous release tags, preview the committed notes
and check the backend, dashboard and lockfile versions. Without GitHub credentials
this prints the notes and exits with a hold because hosted checks are unverified.

```bash
python scripts/release.py --kind major --candidate "$(git rev-parse HEAD)" --dry-run
```

Record the exact commit with the test results, recovery and stability evidence.
If the commit changes, repeat the checks on the new revision. Verify that the
same commit is at the tip of main and passed both main CI and the full Windows
suite. In Actions, preview **Release** on main with kind **major**, the full
commit SHA, **dry_run** selected and **approve_major** blank. The hosted
preview verifies both workflows without publishing anything.

Only after explicit release-owner approval for that exact version and revision,
use a separate manual dispatch on main with **dry_run** cleared and
**approve_major** set to `vX.Y.Z@<full SHA>`. Leave **urgent** off. This
publishes the tag and GitHub Release and can send the Discord announcement.
Direct existing installations to the [maintenance procedure](UPGRADE.md).

### Full Windows checks

The **Windows full suite** workflow distributes test files across four runners.
Every runner must pass. Each file stays on a single pytest worker. Runner 1
also runs the strategy worker parity and portability suites serially after its
parallel tests finish. A new candidate push cancels older pushes on that branch.
Nightly and manual runs remain independent.

To reproduce a runner's parallel tests in an isolated checkout, replace `1/4`
with the runner number and total from the workflow run.

```bash
python -m pytest -q -n auto --dist loadfile -p tests.ci_shards --ci-shard=1/4 --ignore tests/test_strategy_worker_parity.py --ignore tests/test_strategy_portability.py
```

Run the serial tests separately with `python -m pytest -q tests/test_strategy_worker_parity.py tests/test_strategy_portability.py`.

## Weekly release (automatic)

Every Monday at 09:00 UTC, after the nightly Windows full suite, the workflow:

1. Picks the newest commit on main that passed both the normal CI and the nightly
   Windows full suite. If nothing new has passed since the last release, it skips the week.
2. Bumps the minor version (0.2.0 → 0.3.0).
3. Builds the notes from the titles of the PRs merged since the last release, sorted into
   New, Fixes and Safety (Safety: titles about live trading, risk, orders, probation or
   security; Fixes: titles starting with Fix, Stop, Keep, Restore and similar).
4. Pushes the tag (its message holds the notes the app shows), publishes a GitHub
   Release, and posts one message to Discord.

PR titles become the release notes, so write them as plain sentences a user would follow.
To write a release's notes by hand instead, commit `docs/release-notes/vX.Y.Z.md` (same
`New:` / `Fixes:` / `Safety:` layout, see `v0.2.0.md`) before the release runs.

When a weekly release or hotfix first requires APSW, the publisher adds a maintenance
notice to the in-app notes and links the versioned [upgrade guide](UPGRADE.md)
and [v1.2.0 helper](../scripts/prepare_v12_update.py) on the release page.
Check both links in the preview, including for handwritten notes.

## Urgent hotfix

Actions → Release → Run workflow → kind `hotfix`, tick `urgent`. It tags the newest main
commit with green CI as a patch version (0.3.0 → 0.3.1). The app shows an amber pill and a
one-line banner, and Remind me tomorrow doesn't hide it.

Tick `dry_run` to see the version and notes without tagging anything.

## Discord

Add the changelog channel's webhook URL as the repository secret
`DISCORD_RELEASE_WEBHOOK` (Settings → Secrets and variables → Actions). If it is
unset, publication skips the Discord post.

For 1.0.0 the publisher reads the [announcement](release-notes/announcements/v1.0.0.md)
and [detailed notes](release-notes/v1.0.0.md) from the exact candidate commit.
The major dry run above prints the Discord preview without sending it. Check the
title, upgrade link and closing paragraph. Missing copy, a mismatched title, a
missing upgrade link or an oversized description stops the workflow before tagging.

After approval and successful GitHub publication, the publisher sends one Discord
embed with the release link. The GitHub release shows the announcement and an
expandable changelog. The in-app updater uses the structured notes from the tag.
Weekly and hotfix announcements continue to use the standard summary.

## What an update does on each install

The in-app updater checks the target Python requirements before fast-forwarding.
If the running environment cannot support the target, follow the
[maintenance procedure](UPGRADE.md). The launcher
does not replace Python packages underneath a running backend.

After the fast-forward, the launcher rechecks Python dependencies. If dashboard
dependencies changed, it prepares a separate package tree with `npm ci`, then
stops Vite to switch directories. Preparation failures leave the running services
alone. Inspect launcher logs and the actual checkout before retrying. The dashboard
requires a different backend boot on the same installation, the exact target commit
and, on Stable, its release tag. Verify account state, health and jobs separately.
An older launcher still runs its original update logic until replaced. Include
the [maintenance procedure](UPGRADE.md) in the release notes. Stock v1.2.0
environments lack APSW, so their in-app update stops before the fast-forward.
Rehearse the [one-time preparation](UPGRADE.md#prepare-a-v120-git-installation)
on a stopped, disposable v1.2.0 checkout. Check that only the pinned APSW wheel
was added, a second run leaves packages unchanged, and the original updater
accepts the reviewed release. Keep the fresh installation path for other cases.

Source downloads without git history (Download ZIP) get their version from
`forven/_release_version.txt`, which git fills in when it builds the archive.

## Clean installation check

Build the static frontend in a clean checkout. Install the wheel and its declared dependencies into an empty virtual environment so an editable install cannot supply missing packages. Use the same wheel for artifact review and the smoke test. The following commands use Bash on Linux.

```bash
work="$(mktemp -d)"
export SOURCE_DATE_EPOCH="$(git show -s --format=%ct HEAD)"
python -m pip wheel --no-deps --wheel-dir "$work" .
python -m venv "$work/install"
installed="$work/install/bin/python"
"$installed" -m pip install "$work"/forven-*.whl
"$installed" -m pip check
(cd frontend && npm ci && FORVEN_PACKAGE_BUILD=1 npm run build)
python scripts/verify_release_frontend.py frontend/build
"$installed" -I scripts/verify_release_install.py frontend/build
"$installed" -I scripts/verify_release_parity.py
"$installed" -I scripts/verify_release_json.py
```

The install check runs the API in two isolated processes with one disposable profile. It checks the version, static files, deep links, missing routes, SQLite integrity and preservation of a test row and workspace edit. The scheduler and task workers stay off, so their missing heartbeats can produce degraded health. Verify normal worker health separately. This check uses the app in process. It cannot replace browser, listener or desktop checks.

The parity check reads all six shipped BTC and ETH price files. It compares closed trades from the vectorized and per-bar SMA implementations in 400-row windows. The last window can overlap the previous one so every input row is covered. Repeated runs on identical inputs should produce identical digests. Review data gaps separately. A match does not validate funding, profitability or the suitability of a dataset for live use.

The dependency check fails if the frozen manifest, active dependencies, installed packages or import path still include orjson. A successful `pip check` alone only confirms consistency. Review the [security disclosure](https://blog.trailofbits.com/2026/12/10/unpatched-critical-vulnerabilities-in-orjson/) and rerun the dependency audit on every release target. Keep the release on hold until the affected dependency paths are resolved.

## Upgrade and rollback rehearsal

Use a clean clone with the test dependencies and full release history. Run the rehearsal for each supported starting point. Each invocation extracts both versions into temporary directories, sets private test homes and uses synthetic records. It never starts a daemon or connects to a venue.

```bash
git status --short
git rev-parse HEAD
for base in v0.6.0 v0.7.0 v1.0.0 v1.1.0 v1.2.0; do
  python -I scripts/release_recovery.py --base "$base" || exit 1
done
python -m pytest -q tests/test_managed_backups.py tests/test_harden_data_ops.py tests/test_direct_backups.py
```

Before committing a trusted checkout, add `--working-tree` to test the pending edits. Repeat without that flag on the release commit. The script checks both workspace databases, legacy observation import, SQLite bot memory, settings, portfolio receipts, custom source and external market and result paths. The 1.x cases also exercise pending named migrations where the bulk schema version is unchanged. Authentication uses a synthetic file with no credentials. Provider access needs separate verification.

The rehearsal should report five successful stages. An unexpected count, source change, settings difference, schema mismatch, integrity failure or missing phase blocks release.

| Stage | Code | Expected evidence |
| --- | --- | --- |
| Original | Selected base | 5,001 results, original workspace note, settings and custom source |
| Upgrade | Candidate | Original files verified before adding one result and editing the source, settings and note |
| Restore | Candidate | 5,002 results and the edited files recovered from a separate snapshot |
| Rollback | Selected base | 5,001 results and the original files in a fresh directory |
| Forward | Candidate | The independent newer snapshot still contains 5,002 results and the edits |

The extra record proves that newer work survives **in the separate candidate snapshot**. It is absent from the rolled-back copy. This drill does not merge databases, run a custom strategy, restore credentials or reconcile external activity.

### What to preserve before an approved update

1. Record the exact revision, release label, package hashes, settings locations, active network and last successful reconciliation. Keep private information outside the release log.
2. Schedule a maintenance window. Account for open positions, pending requests and all writers before stopping any process. Keep automatic restarts from opening either recovery copy.
3. Save a consistent SQLite snapshot. For a whole-directory copy, first stop writers and verify that no process still has the databases open. A managed database snapshot only covers `forven.db`. A raw copy of that file while writes continue can omit transactions in the write-ahead log.
4. Preserve the complete private `FORVEN_HOME`, including `forven_lab.db`, configuration, workspace, bot memory and authentication files if present. Also preserve custom source under `forven/strategies/custom/`, the active market data tree and saved result files. Check the actual `FORVEN_DATA_DIR` and `FORVEN_REPO_RESULTS_DIR` overrides. A source checkout may store data and results under the repository. Keep an access-controlled copy separate from managed retention and exclude it from issue reports.
5. Restore into an isolated directory with no credentials, external connectivity, scheduler or execution workers. Compare file hashes, result counts and identifiers, then require SQLite integrity and foreign-key checks to pass. Verify that the packaged app opens saved links directly and reports the expected version and mode.

### When an update fails

Stop the rollout on a version mismatch, missing or changed records, unreadable strategy, unexplained account change, failed reconciliation or integrity error. Preserve the failed installation and a new snapshot of its data before restoring anything. Record the time range and IDs of operations since the earlier snapshot.

Restore the prior revision and its matching pre-upgrade snapshot into a separate directory. Never open a newer schema in the older application or copy the older database over the only current copy. Compare the newer records with the rollback copy while both are isolated. Keep external execution disabled until the operator has reconciled pending actions, orders, fills, balances and positions against current external records. A local restore cannot undo external activity. Do not replay an uncertain request. Escalate unresolved differences and retain both copies.

## Uninterrupted stability check

Run on an always-on machine with sleep disabled, in a clean Git checkout with Python 3.11 or newer and the candidate test dependencies installed. Use an isolated test account and a terminal or job that can remain open for 24 hours. The evidence directory must be new and outside the repository. Replace COMMIT with the full 40-character candidate SHA in both commands.

```sh
python -I -B scripts/run_release_soak.py --revision COMMIT --evidence ../forven-evidence-COMMIT
```

The launcher creates a private clone at that revision. The simulation uses temporary data, compares two execution paths, searches a 5,001-record history and checks restored databases. It writes progress directly to the evidence directory. To inspect progress from another terminal, run the following command.

```sh
python -I -B scripts/verify_release_soak.py ../forven-evidence-COMMIT/soak.jsonl --revision COMMIT
```

The verifier returns 2 while incomplete, 1 for invalid evidence and 0 for complete coverage. A partial log marked stale has missed its expected heartbeat. If the job was interrupted, preserve the directory and rerun from the beginning in a new one. Never append samples from another process.

Require a successful launcher exit, a complete report in `report.json` and an independently verified log whose SHA-256 matches that report. Review `stderr.log`, the memory trend and filter latency against the base build. The report covers the stability exercise only. It does not authorize deployment.
