# Verification and replay

[Decision](README.md) · [Core findings](findings.md) · [Live engine supplement](engine-review.md) · [Results](checks.json) · [Replay helper](replay.py)

**29 December 2026 · Linux · Development gate D held.** The operator requested a final independent review following the Phase 0 implementation. Separate reviewers exercised the affected domains and challenged the strongest claims. The integrating reviewer rebuilt the inputs, reran the checks and recorded failures, passing controls and limitations. A maintainer has not approved the combined work.

## Reviewed sources

The working tree was already modified. All samples were based on `4781bd38efd6aae1c4716dd9e59b76e7a804bbbc`. Git HEAD alone omits required files. Each identifier below is the prefix of a SHA-256 over sorted UTF-8 paths, a NUL byte per path and each file’s binary SHA-256. It identifies the exported files. The Git commit is recorded separately. The [results file](checks.json) contains the full hashes, capture times, byte counts, dependency inputs and local archive and patch checksums.

| Source | Captured UTC | Files | Coverage |
| --- | --- | --- | --- |
| `7d2b5e0f` | Before implementation | 2,689 | Selected historical comparisons only. Reconstructed from the implementation archive and prior patch. |
| `21eb7311` | Implementation archive | 2,730 | Verified prior inventory. 163 comparable independent cases. |
| `748264ef` | 17:38:59 | 2,730 | Main review. [Manifest](manifest.sha256) and [25 changed files](delta.csv) against the implementation archive. Two complete backend runs, both frontend lanes, packaging, restoration and core probes. |
| `3d588cbb` | 18:12:41 | 2,736 | [Engine review additions](engine-delta.csv) with 14 modified and six new files. Full backend and frontend runs, core and supplemental cases. |
| `fc5a0bed` | 18:19:37 | 2,736 | [Engine follow-up](recheck-delta.csv). Two replay modules and their tests changed after `3d588cbb`. Focused project checks, core and supplemental cases, wheel, restoration and simulation. |
| `db524f5d` | 18:28:08 | 2,736 | [Data and scheduler sample](data-delta.csv). Six more changes since `fc5a0bed`. Focused backend and independent Python checks. Frontend inputs were unchanged. |

All three supplementary CSVs are relative to `748264ef`. A blank old hash denotes a new path. The reviews exclude the earlier implementation receipts, this review directory, two standalone desk design previews, ignored files, private custom strategies, profiles, data, generated assets, credentials and databases. The verified reference includes `.env.example`. No profile or ignored strategy was copied from the operator’s machine. A later scheduler-history test file was checked separately. No application source was changed by the reviewers.

**Comparison limits.** The starting sample used 49 comparable Python cases. One diagnostic assertion about the then-absent measurement-status field was removed in its throwaway copy. The earlier startup retention test failed there and passed on the later samples. The implementation archive ran all 163 compatible cases with the same results as the main review, 84 failed and 79 passed. Eleven cases about later graduated-strategy cost reviews did not have the same behavior to test on that archive. Do not attribute shared defects to the later 25-file change. Other historical runs that could not collect the same fixtures were excluded from the comparison.

## Existing tests

| Check | Result |
| --- | --- |
| `748264ef` full backend, first pass | 15,510 passed in parallel and 22 serial, one archive failure, four skips, five warnings. |
| `748264ef` full backend, second pass | 15,510 passed in parallel and 22 serial, a different archive failure, identical skips and warnings. |
| `3d588cbb` full backend | 15,524 passed in parallel and 22 serial, one import-cycle failure, four skips and five warnings. Archive cases passed on this run. |
| Original failures | All [64 selectors](../backend-failures.txt) passed, 66 collected cases. Their 26 complete files passed 972 tests with the Windows junction skip. |
| Additional selections | The [157-case list](../implementation/review-tests.txt) passed. A 95-case selection including the integrated data journey passed. Risk controls passed 25 cases. Bot, approval and worker controls passed 92 cases. Counts overlap the full runs. |
| Supplemental project checks | `3d588cbb` passed 461 with one architecture failure. `fc5a0bed` passed 52 with that failure. A two-file intermediate data sample passed 139 with the same failure. `db524f5d` passed 267 with the same failure. Three additional scheduler-history tests passed. |
| Static checks | Python dependency checks, preflight, Ruff, generated settings, portfolio bounds and whitespace checks passed. The first export’s architecture test passed. The later [cycle failure](engine-review.md#e05-import-cycle) is separate from lint. |
| Frontend on `748264ef` | Svelte 0 errors and 0 warnings. Vitest 1,613 passed in 150 files. Playwright 87 packaged and 86 development passed. |
| Frontend on `3d588cbb` | Svelte 0 errors and 0 warnings. Vitest 1,617 passed in 151 files. Playwright 87 packaged and 86 development passed. |
| Packaged frontend | Both builds verified 35 HTML pages, 35 inline scripts and 173 local assets. Browser tests used two workers, zero retries and a temporary config selecting installed Chrome. |

Three skips reflect absent private Bollinger/RSI, ADX Trend and OBV divergence strategy files. A directory-junction case requires Windows. The warnings were from the Discord dependency’s deprecated `audioop` import. The original [synthetic observations](../implementation/observations.json) matched after replacing only the two distinct generated submission IDs with stable labels. The [portfolio bounds](../implementation/bounds.json) matched exactly.

The full passes and local reruns are reported separately. The first archive failure was `test_damaged_snapshot_stays_local` and the second was `test_direct_schedule_moves_only_results_and_manual_review_can_move_old_backups` in [the transfer suite](../../../../tests/test_archive_transfer.py). Each passed alone. The file passed 29 of 29 once, then failed on the same status guard in the removal-verification and replaced-preview tests on a later run. Six restored synthetic archives matched their respective catalogs. The damaged original, changes to the preview, active paper data, manual backup and offline copy were preserved. See [D20](findings.md#d20-archive-status-race). The fault injection demonstrates the status error. Its production frequency is unknown.

## Independent checks

These files live outside normal test discovery. Each replay puts them into a new copy of the reviewed tree and runs them by name. Failures express a safety expectation or recommended contract. A few passing cases, particularly the bounded archive retry tests, characterize the observed behavior. A future fix may satisfy an invariant differently. Evaluate the new behavior and preserve controls when promoting a case into the project suite. No skipped or expected-failure markers were added to suppress a failure.

| Selection | Failed | Passed | Evidence |
| --- | ---: | ---: | --- |
| Core Python | 91 | 81 | [Python probes](probes/) and [case register](cases.csv) |
| First-live confirmation component | 1 | 1 | [Svelte test](probes/offer.test.ts) |
| Additional engine approval and recovery | 17 | 5 | [Engine probes](engine/) and [register](engine-cases.csv) |
| Additional engine UI and pool pages | 9 | 7 | [Review component](engine/surfacedelta.test.ts) and [routes](engine/surfacedelta_routes.test.ts) |

The same 174 core outcomes reproduced on the main, engine and follow-up samples. The 38 engine outcomes matched across the engine and follow-up samples. On `db524f5d`, 108 of 194 Python cases failed and 86 passed. Every outcome matched. The 18 UI cases were not run again on the unchanged frontend. The architecture failure belongs to the existing suite. It is outside these totals.

The approval and order probes use disposable SQLite records, recording transports, simulated dispatch permissions and synthetic account state. An HTTP test may invoke an operator domain function directly when testing its business rules. Authentication and the real operator’s role remain distinct. Access denials were exercised separately. Clock changes and staged stops simulate particular interruption boundaries. They do not reproduce every OS failure. No claim here establishes a production incident or the frequency of a race.

## Packaging and recovery

Both the first review and the engine follow-up built and installed a Forven 1.0.0 wheel in a new environment. The wheel verifier and dependency checks passed, including exclusion of `orjson`. Installed first-run and restart checks covered 240 files, 35 pages, five dynamic routes and three rejected paths. The health response was degraded with only missing scheduler and stale API worker heartbeats in this harness. The protected-access exercise counted six denied HTTP actions, checked both WebSocket paths and confirmed checkpoint redaction and unchanged work with zero network connections.

Both installed-engine comparisons covered engine 15, 196,253 rows, 492 windows, 10,926 closed trades and 72 known gaps. These are comparison inputs. They are not production trades. Both historical fixtures, v0.6.0 and v0.7.0, completed original, upgrade, restore, rollback and forward steps with 5,001 → 5,002 → 5,002 → 5,001 → 5,002 records. Four portfolio receipts and the outstanding hold survived the upgrade, restore and forward checks. Each five-minute simulation completed 31 cycles, two restores and one repeated result digest with 23 synthetic trades per cycle.

This is a development review. Cross-platform launchers, real provider invoices, actual venue behavior, private custom code, the complete manual route sweep and the official 24-hour and seven-day exercises remain outside this demonstration. Do not infer release readiness, autonomous-mode approval or live activation.

## Reproduce safely

For a short local check of group renewal, use the isolated Python test environment at the project root. The command below reproduced 17 failures and five passes in about 20 seconds on the matching checkout. It verifies the selected source and runs only from a new temporary copy. If the working tree has changed, use the archive instructions below.

```bash
python -I docs/audits/phase-0/independent-review/replay.py --revision db524f5d --engine
```

Use a separate Linux test environment with the approved frozen packages and test extra. The review used Python 3.12.3, pytest 9.2.0, xdist 3.9.0, Ruff 0.17.2, Node 24.24.0, npm 9.2.0, Vitest 4.1.12, Playwright 1.66.0, installed Chrome 159 and PowerShell 7.7.1. No tests use the real profile. The helper clears inherited application settings, uses a fresh temporary home, verifies the inventory, copies only listed files and discards the temporary copy when finished.

The local artifacts are private and ignored by Git. They must be present on this machine or supplied alongside the review. The following verifies the recorded archive and extracts it to a new directory. Run it from the repository root.

```bash
set -eu
umask 077
audit="$PWD/docs/audits/phase-0/independent-review"
bundle="$PWD/.tmp/phase-0-review-748264ef0f9b825a"
archive="$bundle/forven-phase-0-review-748264ef0f9b825a.tar.gz"
work=$(mktemp -d)
printf '%s  %s\n' 4e860cde38b40595ef7c5089d692fd2853a0157da8cdcb60ec3b433c4de44ec7 "$archive" | sha256sum -c -
tar -xzf "$archive" -C "$work"
python -I "$work/source/docs/audits/phase-0/export_candidate.py" --export "$work/review"
```

The archive contains the named source plus two verification files under `implementation/`, generated only for that copy. The export command omits both from the test tree. The clean source digest must start with `748264ef0f9b825a`. The companion patch from the earlier implementation archive was independently applied and verified, too. The next block recreates the later review follow-up without touching the checkout.

```bash
cp -a "$work/review" "$work/followup"
patch="$bundle/forven-review-748264ef0f9b825a-to-fc5a0bed8247e55a.patch"
printf '%s  %s\n' 187ce618cc5d2e2c6de2be45a313a8f445e678ddcabc001aa1d4d5d3334126c3 "$patch" | sha256sum -c -
(cd "$work/followup" && git apply -p2 "$patch")
```

Run each probe command separately in a shell that permits nonzero test exits. They return the actual test exit status. A failure exit is expected on these snapshots. The UI lane needs a populated offline cache for the lockfile, passed in `npm_cache`. Copy the cache to a disposable location if its logs must also be isolated.

```bash
python -I "$audit/replay.py" --source "$work/review"
python -I "$audit/replay.py" --source "$work/review" --component-cache "$npm_cache"
python -I "$audit/replay.py" --source "$work/followup" --revision fc5a0bed --engine
python -I "$audit/replay.py" --source "$work/followup" --revision fc5a0bed --engine --component-cache "$npm_cache"
```

Omit `--engine` to replay the core cases on a later revision. The same procedure supports `3d588cbb` and `db524f5d` by applying the matching patch from [checks.json](checks.json) to a separate, pristine `748264ef` export. Verify each recorded patch hash before applying it. All patches start from the main review. Never stack the supplementary patches. If the checkout still matches a reviewed revision, omitting `--source` checks the listed files there and copies them to a temporary directory. Additional unlisted files are never imported from the checkout.

**Existing suites.** Follow the isolated environment and [complete commands](../implementation/verification.md#full-checks) using the chosen verified export. The principal backend commands were the following. Run only in a clean disposable test shell with a new home, profile, results, data and strategy directories. Use a separate fresh export for each frontend, wheel and recovery lane.

```bash
python -m forven.preflight
python -m ruff check --no-cache forven tests
python -m pytest -q -rfEs --tb=short -n 5 --dist loadfile \
  --ignore tests/test_strategy_worker_parity.py --ignore tests/test_strategy_portability.py
python -m pytest -q -rfEs --tb=short tests/test_strategy_worker_parity.py tests/test_strategy_portability.py
python -m pytest -q --tb=short -rfEs @"$audit/../implementation/review-tests.txt"
python -I docs/audits/phase-0/probes.py
PYTHONPATH=. python scripts/verify_portfolio_bounds.py
python -m forven.settings_manifest
```

The focused engine runs used `tests/test_live_engine_review.py`, `tests/test_scheduler_background_jobs.py` and `tests/test_finish_db_layering.py`. The 462-case run also included `tests/test_finish_*.py`, `tests/test_arch_formatting.py`, `tests/test_live_netting.py`, `tests/test_paper_revalidation.py` and `tests/test_pool_owner.py`. The latest 268-case selection used the following command. The separate three-case scheduler-history fixture has its own checksum in [checks.json](checks.json).

```bash
python -m pytest -q -rfEs --tb=short -n 2 --dist loadfile \
  tests/test_data_manager.py tests/test_engine_provenance.py tests/test_engine_upgrade_queue.py \
  tests/test_gauntlet_separation_upgrade.py tests/test_gauntlet_upgrade_integrity.py \
  tests/test_gauntlet_worker_ownership.py tests/test_gauntlet_workflow_engine.py \
  tests/test_gauntlet_stage_ownership.py tests/test_scheduler_background_jobs.py \
  tests/test_gauntlet_detached_recovery.py tests/test_gauntlet_history_and_worker.py \
  tests/test_finish_db_layering.py
```

The broad checks used a fresh editable install and offline dependency cache for each full run. Browser, wheel and recovery commands are in the linked record. The PowerShell subprocess tests ran against a temporary PowerShell distribution. The installation check used the [in-process access probe](../implementation/verify_installed_access.py). The historical exercises used the repository’s Git history with a disposable work tree and optional locks disabled. No deployable binary or release branch was produced for distribution.
