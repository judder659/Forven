# Phase 0 remediation verification

[Repair decisions](README.md) · [Checks](checks.json) · [Review cases](cases.csv) · [Original failures](original-failures.csv) · [Changed test files](test-files.csv) · [Development gate](../../../phase-0-implementation-plan.md#development-gate-d)

**29 December 2026 · Local Linux development · Awaiting maintainer review**

Review `78d17f04304d1437`. The parallel backend and independent checks ran on `1117096692004a5d`. Exactly three frontend files changed afterward. The [source comparison](checks.json) records the hashes. All Python, configuration, dependency, strategy and other source inputs match. The final export supplied the serial backend checks, frontend suite, installed package, recovery exercises and targeted reruns. The [unchanged review](../independent-review/README.md) and the [new contract checks](contracts.patch) have separate results. The original probes still produce four failures. Resolve their interpretation before accepting the development gate.

The operator set the account ceilings and paper defaults and deferred the confidence, demotion and family-allowance changes. Codex coordinated implementation and review. Separate reviewers checked execution, research evidence and the agent runtime. The research reviewer repeated the check after the worker cutoff repair. Human acceptance of the combined source and exclusions is pending. Phase 1 remains off.

## What ran

The smaller exercises overlap the full suites. Counts below use actual test cases. The Python counts include the two serial files once. The 18 independent component checks are outside Vitest's regular suite.

| Check | Observed result |
| --- | --- |
| Backend | **16,278 passed**, four skips, no failures. Five workers by file ran 16,256 passing cases in 1059.67 seconds. The serial [strategy parity](../../../../tests/test_strategy_worker_parity.py) and [portability](../../../../tests/test_strategy_portability.py) files passed 22 in 26.47 seconds. The 456 checks in all 15 Python test files mentioning the frontend passed again on the final export. |
| Project checks | Preflight, CLI help, Ruff, the formatting and architecture tests, dependency checks, generated settings comparison and whitespace checks passed. The largest import cycle has 180 modules, exactly at the unchanged limit. See [E05](../independent-review/engine-review.md). |
| Earlier failures | All [64 original selectors](../backend-failures.txt) passed in 66 cases. Their 26 complete files passed 979 with one Windows-only skip. The [short review](../implementation/review-tests.txt) passed 157. The failures of the three intermediate full backend runs are identified in [checks.json](checks.json). All passed on this revision. |
| Policy and worker | 221 passed across holdout settings, private replay, paper revalidation and retry. Eight more processes each ran 11 archive and synthetic family reservation cases. None failed. |
| Portfolio and observations | The [allocation checker](../../../../scripts/verify_portfolio_bounds.py) reproduced all [six sets of counts](../implementation/bounds.json) across 3,000 deterministic batches, seed 20261223. The synthetic [observations](observations.json) agree with earlier results apart from explicit evidence fields on the unmatched peer. |
| Frontend | Svelte reported zero errors and warnings. **1,658 Vitest cases** across 152 files passed. The packaged build verified 35 pages, 35 inline scripts and 175 local assets. |
| Browser | **89 packaged** in 4.6m and **88 development** in 2.7m. Two workers, zero retries and no timeout changes. See [the earlier timing investigation](#intermediate-results). |
| Installed package | Both source forms produced a verified wheel. A fresh runtime-only install checked 119 packages, resource access, JSON support, CLI, both starts, installed access controls and numerical parity. The in-process startup reported two missing heartbeats as described below. |
| Recovery | Both historical upgrades, automatic snapshots, restores, rollbacks and forward upgrades passed. A separate interrupted-installation test checks private files, ledgers, receipts and holdout use. |
| Short simulation | 31 cycles over 300.17 seconds with 2 restores. The same 23-trade digest recurred every cycle. The search took 39.95 ms at the median and 80.02 ms at the maximum. This exercise does not qualify sustained operation. |

**Skips and warnings.** The unshipped private strategies `bollinger_rsi_mean_reversion`, `ADX_TREND` and `obv_divergence_mr` were excluded. The [directory junction test](../../../../tests/test_data_next_ops.py) needs Windows. The Windows-specific read lock and file-replacement branches also need native qualification. PowerShell was available for the cross-host checks. The backend emitted 5 warnings about the Discord dependency's deprecated `audioop` import. npm reported `url.parse()` deprecation. The wheel build reported deprecated license metadata and the runtime-only Starlette test client reported its HTTP transport deprecation. No new dependency, warning suppression or test exclusion was added for these results.

## Original and current contracts

The two [original case lists](../independent-review/cases.csv) and [engine cases](../independent-review/engine-cases.csv) identify 212 unique cases. Each was run on the starting snapshot and the backend snapshot. The 18 independent component checks ran again on the final export. The [register](cases.csv) retains individual results. A blank cell means the case was outside that particular run.

| Run | Python | Mounted components | Combined |
| --- | --- | --- | --- |
| Before remediation, original checks | 86 passed, 108 failed | 8 passed, 10 failed | 94 passed, 118 failed |
| Candidate, original checks | 190 passed, 4 failed | 18 passed | 208 passed, 4 failed |
| Candidate, reviewed request and read contracts | 196 passed | 18 passed | **214 passed** |

**117 of the 118 original failures passed without changing the checks.** The remaining 75% case now stops before inspecting the display. Three other formerly green controls intentionally changed behavior. These counts are test observations and include multiple cases per issue.

| Unchanged case | Why it still fails | Evidence of the current behavior |
| --- | --- | --- |
| 50% and 75% tier visibility | Both call the domain start with only the word `PROBATION`. The new check raises `ProbationError` before the display is reached. The old 75% case had reported the wrong display stage. | Start with the originally quoted terms and evidence version, then check the actual permitted fraction and visible tier. Both pass. |
| Unchanged 25% trial offer | The old API request does not include the reviewed terms. It returns HTTP 400. | With the exact previously displayed terms and version, the command succeeds once. The same reviewed request fails if the offer, account or settings drift. This also prevents negative controls from passing simply because the request was incomplete. |
| Archive status after three replacements | The original case expected an HTTP 400 after three consecutive file replacements. A fourth, verified open now succeeds. | The [reader](../../../../forven/storage_archive/store.py) tries up to six opens for a proven replacement, sleeping at most 31 ms in this path. Zero, two, three and five replacements recover. Six return an explicit read error, and a later separate poll can read the saved error record. Corrupt content, lost records and linked replacements still fail. The Windows permission retry stays separately bounded. |

Only the disposable test copies receive the [patch](contracts.patch). The three affected modules passed 34 controls after adaptation, including the two new archive boundaries. The whole current Python suite was also run independently in one serial invocation. The component checks were repeated through the replay helper on both snapshots. No new product behavior depends on the helper, the patch or historical audit files.

## Failure exercises

| Exercise | Acceptance evidence |
| --- | --- |
| Substitute a result, correct a ledger or omit a peer | [Scored evidence](../../../../tests/test_scored_artifacts.py) rejects substituted outputs even after fresh review. [Dispatch](../../../../tests/test_pool_dispatch_recheck.py) checks the actual book and uses no positive multiplier for an unknown peer. The observations retain the neutral 20% share, `candidate_binding=null` and `peer_bindings={}`. |
| Interrupt a worker or change an execution owner | [Order reconciliation](../../../../tests/test_order_reconciliation_guards.py), [scanner routing](../../../../tests/test_scanner_pool_sizing.py) and [emergency ownership](../../../../tests/test_close_emergency_ownership.py) use recording fakes. A lost response preserves the original claim. Partial settlement, wallet changes and late callbacks cannot spend a second lot. |
| Change a saved research policy | [Paper retries](../../../../tests/test_paper_retry.py) and [private replay](../../../../tests/test_private_replay_provenance.py) cover a damaged cutoff, deletion, disablement, changed dates, a changed allowance and automatic quarter rolls. A restored policy binds an explicit paper retry through queueing, preparation, automatic retry and publication. The new nullable queue field `reviewed_holdout` stores a fingerprint. Only the scratch projection pins a rolling boundary to its reviewed date. Other held attempts and original settings survive upgrade. |
| Interrupt data acquisition | The [permanent data journey](../../../../tests/test_data_journey.py) sets the first synthetic observation to 16 December and the repaired one to 17 December. The earlier pin retains 1,200 bars even after backfill. The later one sees 2,005, of which 210 warm up the model and 1,795 are scored. Two previews run eight offline simulations and compare normalized outputs. The earlier [historical fixture](../implementation/test_data_journey.py) expected later backfill to appear at an earlier pin, so it is retained only for comparison. |
| Lose a spend ledger, repeat a tool or send two ideas with one title | [Agent safety](../../../../tests/test_agent_dispatch_safety.py) and [recovery](../../../../tests/test_agent_dispatch_recovery.py) hold unpriced or ambiguous work and keep proven effects single. The [observations](observations.json) distinguish two separate same-title submissions. Only their generated submission IDs were normalized to `synthetic-A` and `synthetic-B`. A $0.07 estimate stopped further paid work against a $0.05 fixture cap. |
| Deny a protected action and restore an interrupted profile | The [installed probe](../implementation/verify_installed_access.py) denied six HTTP actions and checked both WebSocket paths. Authorized reads redacted checkpoints. The interrupted task was unchanged and the probe opened no network connections. The [restore rehearsal](../../../../tests/test_local_restore_rehearsal.py) verifies settings, consumed trials, pending work, matched charges and unresolved receipts. |

## Intermediate results

The [check record](checks.json) lists failed selectors and the source ID for each run. These results are separate from the passing counts above.

| Source | What was observed and changed |
| --- | --- |
| `d24758fc1a04c4ba` | Fifteen backend failures covered account-bound fakes, context and callback assertions, timing of concurrent family reservation, report queries, coverage and a training fixture. The fixes preserved checks at the write and updated fixtures for current authority and evidence. A bounded wait for the family writer was increased from 0.25 to one second. The concurrent test still requires exactly one reservation at the final slot. |
| `061e3be0e8aae924` | Two CLI fakes missed the wallet argument. Seven probation journeys used a 2× paper fixture against a 1× execution contract. The valid fixture now matches and separate drift cases require rejection. |
| `5d81716d2652598f` | A paper retry could be offered after removal or disablement of the original invalid holdout. Restoring the missing configuration became an explicit requirement. A follow-up review also found that a worker could adopt a different date after confirmation. The current tests check both boundaries. |
| `f456fc65d589da13` | On a cold development launch, the first-run route appeared 149 ms after the 5-second assertion expired. The component request took 4,583 ms. A separate cold repeat on unchanged source passed in 3,027 ms for that assertion. The test deadline and retry count were unchanged. |
| `1117096692004a5d` | Packaged Chrome passed 86, failed one and left two unrun. Another tab's simulation was discovered between pointer down and release. The shared-pool request never arrived and the existing job opened a different report. Two of three new component cases failed before repair. All four now pass, including recovery from failed polling. The [browser test](../../../../frontend/e2e/pool.spec.ts) now requires HTTP 202 and matches the selected run against the submitted job. |

## Source and reproduction

The starting export at 18:41 UTC was `7125298efab74816` with 2,737 files. The backend export at 20:41 UTC had 2,766. The 20:53 UTC export has 2,767 files and 98,567,084 source bytes. These IDs hash sorted paths, a zero byte after each path and the binary SHA-256 digest of each file. The [manifest](manifest.sha256) lists the file digests. The [check record](checks.json) includes full IDs, snapshot times, package versions and the three changed paths since the backend export.

Relative to `4781bd38efd6aae1c4716dd9e59b76e7a804bbbc`, the [included files](inclusion.csv) contain 418 changes and 368 additions, of which 361 were untracked. Since the starting export there are [210 changes and 30 additions](delta.csv), including other work in progress. No file was removed. The source inventory omits ignored profiles and outputs, the implementation, independent review and remediation evidence directories, and two standalone live-trades HTML previews. The checks use the [listed audit inputs](inputs.sha256) separately. The source excludes custom operator strategies, private databases, credentials and build products.

Three private artifacts are in the ignored local directory `.tmp/phase-0-remediation-78d17f04304d1437/`. The archive contains just the source under `source/` with owner-only file permissions. The binary-capable patch describes the combined changes since the starting export. Reversing it on a disposable copy reproduced the entire starting inventory. Applying it again with whitespace errors forbidden reproduced the final inventory. The smaller `-frontend.patch` contains just the three later UI changes. On another fresh copy of the extracted source, reversing this patch with `git apply -p2 --reverse` reproduced the backend export, and reapplying it reproduced the final one. Preserve the directory with this evidence for local replay. The package is unsigned and no branch or release was published.

Run these commands from the repository root. Use Python 3.12 and keep audit files alongside the helper. If the working source still matches, the first check is sufficient for inspection. An unrelated extra file is ignored and will never be copied. After a checkout changes, skip the first verification command and use the archive route.

```bash
set -euo pipefail
umask 077
audit="$PWD/docs/audits/phase-0/remediation"
work=$(mktemp -d)
python3 -I -B "$audit/verify.py"
archive="$PWD/.tmp/phase-0-remediation-78d17f04304d1437/forven-phase-0-78d17f04304d1437.tar.gz"
printf '%s  %s\n' fa4681299f6b1808312f0de55af92aa0f3b1aae7dae70b23404950fd541bc39c "$archive" | sha256sum -c -
tar -xzf "$archive" -C "$work"
python3 -I -B "$audit/verify.py" --source "$work/source" --export "$work/verified"
```

The host used Ubuntu 24.04.5 x86-64, Python 3.12.3, uv 0.13.5, PowerShell 7.7.1, Node 24.24.0 and npm 9.2.0. Use a populated offline dependency cache. Use a new directory for each exercise. The [earlier isolation example](../implementation/verification.md#reproduction) shows the clean process environment. Use a fresh home, scratch profile, results path, temporary directory and exported strategy tree, with no inherited operator keys. Copy only the verified source to each lane. Keep npm's offline cache and a supported Node binary available in that environment. Use a separate test environment for Python.

```bash
# Inside the isolated shell at the root of a fresh source copy
uv venv --offline --python /usr/bin/python3 ../venv
export VIRTUAL_ENV=$(realpath ../venv)
export PATH="$VIRTUAL_ENV/bin:$PATH"
uv pip install --offline -r packaging/requirements-frozen.txt pip setuptools wheel \
  'ruff==0.17.2' 'pytest==9.2.0' 'pytest-asyncio>=1.3,<2' \
  'pytest-xdist>=3.6,<4' 'httpx2>=2.18.1,<2.19'
uv pip install --offline --no-build-isolation --no-deps -e "$PWD"
uv pip check
python -I -c 'import importlib.util as u; assert not u.find_spec("orjson")'
python -m forven.preflight
python -m forven --help
python -m ruff check forven tests
cp frontend/src/lib/settings/backendDefaults.generated.json ../generated.json
python -m forven.settings_manifest
cmp frontend/src/lib/settings/backendDefaults.generated.json ../generated.json
PYTHONPATH=. python scripts/verify_portfolio_bounds.py
python -I docs/audits/phase-0/probes.py
python -m pytest tests -v -rfEs --tb=short -n 5 --dist loadfile \
  --ignore tests/test_strategy_worker_parity.py --ignore tests/test_strategy_portability.py
python -m pytest -q tests/test_strategy_worker_parity.py tests/test_strategy_portability.py
python -m pytest -q tests/test_data_journey.py
python -m pytest -q tests/test_{paper_retry,private_replay_provenance,paper_revalidation,holdout_configuration}.py
mapfile -t linked < <(grep -lrw --include='*.py' frontend tests | sort)
python -m pytest -q "${linked[@]}"
```

For the independent replay, set `audit` to the original absolute audit directory, `work` to the temporary directory above and `npm_config_cache` to the prepared cache in the isolated environment. The verifier restricts inputs to its manifest and works on fresh copies. `legacy` exits with status 1 for exactly the four cases listed above. Check the selectors as well as the count.

```bash
python -I -B "$audit/verify.py" --source "$work/verified" --suite current
python -I -B "$audit/verify.py" --source "$work/verified" --suite controls
python -I -B "$audit/verify.py" --source "$work/verified" --suite components --npm-cache "$npm_config_cache"
python -I -B "$audit/verify.py" --source "$work/verified" --suite legacy
```

Use the [short review](../implementation/verification.md#short-review) and [full commands](../implementation/verification.md#full-checks) for the original selectors, grouped files, installed access, historical recovery and short simulation. The current data journey is already in `tests/`. Leave the historical data fixture outside the test tree. The concurrency exercise ran the following command eight times with fresh processes.

```bash
python -m pytest -q tests/test_archive_transfer.py tests/test_pool_evidence.py::test_family_race \
  -k 'damaged_snapshot or direct_schedule_moves or snapshot_error_survives or status_reopens or status_rejects or never_reads or family_race'
```

In a fresh isolated frontend copy with ports 4173, 8017 and 8018 free, use the following. The temporary browser config changes only the path to Chrome 159.0.8154.112. The original configuration keeps the simulation profile separate. The installed-package exercise used the verified packaged output from the same build.

```bash
cd frontend
npm ci --offline --no-fund --no-audit
npm run check
npm test -- --maxWorkers=3
FORVEN_PACKAGE_BUILD=1 npm run build
python ../scripts/verify_release_frontend.py build
cat > isolated.playwright.config.ts <<'CONFIG'
import base from "./playwright.config";
export default { ...base, use: { ...base.use, launchOptions: { executablePath: "/usr/bin/google-chrome" } } };
CONFIG
FORVEN_E2E_PACKAGED=1 npm run test:e2e -- --workers=2 --config isolated.playwright.config.ts
npm run test:e2e -- --workers=2 --config isolated.playwright.config.ts
```

## Recovery and scope

The wheel used `SOURCE_DATE_EPOCH=1797968141`. All 744 ZIP members matched in name, order and bytes. Only 18 file permission fields differed between the checkout export and owner-only archive. Building from the archive twice produced identical bytes. Both installed wheels passed the 15 engine checks and the six reference series covering 196,253 rows, 492 windows, 10,926 closed trades and 72 gaps. Both starts reported degraded health because the in-process harness had no scheduler heartbeat and a stale API task-worker heartbeat. No sustained service health is inferred.

Each of v0.6.0 and v0.7.0 began with 5,001 records. Upgrade, restore and forward upgrade each verified 5,002, four portfolio receipts and one unresolved hold. Rollback verified 5,001. The [release procedure](../../../RELEASING.md) remains separate. The short exercise cannot qualify the official 24-hour run or the proposed seven-day integrated paper pilot. Windows filesystem behavior, private strategies, the full manual route and platform matrix and sustained operation remain outside this pass.

**First rollback action.** Stop new submissions in the affected area. Keep existing monitoring, protection and emergency reductions available. Preserve unresolved receipts, wallet identity, charges, consumed trials and the original files. Reconcile later effects before any previous writer resumes. Use matching source and a complete consistent profile snapshot, including keys, SQLite sidecars, custom source, workspace, memory, external market data and results. Restore into a separate location following [upgrade and rollback](../../../UPGRADE.md). Never restore a test fixture into an operator profile.

**Decision.** Codex integrated the repairs with independent agent checks on 29 December 2026. This remediation pass took about 2 hours 20 minutes of elapsed assisted time from the starting inventory. The [original estimate](../../../agent-research-implementation-plan.md#delivery-order) was three to five engineer-weeks for Phase 0. Elapsed automation time excludes prior work, human review and release qualification. A maintainer still needs to accept the combined source, the changed contracts, the exclusions and the recovery evidence. Gate D remains on hold. Phase 1 is off. Gate R remains open.
