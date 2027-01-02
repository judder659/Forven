# Phase 0 verification record

[Review and decisions](README.md) · [Repair plan](../../../phase-0-implementation-plan.md) · [Initial audit](../verification.md) · [Source checksums](manifest.sha256) · [File changes](inclusion.csv) · [Failure register](failures.csv) · [Machine-readable results](checks.json)

**29 December 2026 · Local Linux demonstration · Development sign-off pending.** This record concerns the exact candidate below. The starting checkout included significant uncommitted work. The operator profile, venue, provider accounts and private strategy files were outside the exercise. All submitted orders, provider calls and protected-test records were fixtures.

## Source and reproducibility

| Identity | Value |
| --- | --- |
| Base commit | `4781bd38efd6aae1c4716dd9e59b76e7a804bbbc` |
| Starting export | 2,689 files, SHA-256 `7d2b5e0f1528f1c2f5e985947e55f189e2d260e9a97a30893a72c523145e73aa` |
| Development candidate | 2,730 files, 97,835,278 bytes, SHA-256 `21eb7311bf0177fa119ce0e0be7f06f9dfbbe8fa673455b33a7a753f12752a73` |
| Local source archive | `.tmp/phase-0-21eb7311bf0177fa/forven-phase-0-21eb7311bf0177fa.tar.gz`, 70,907,557 bytes. This local artifact is ignored by Git. |
| Archive SHA-256 | `72df1785278da80423ee9bba512659769480eac4987311d6aea96053d000408b` |
| Platform | Ubuntu 24.04.5 LTS x86-64, CPython 3.12.3, pytest 9.2.0, pytest-xdist 3.9.0, Ruff 0.17.2, uv 0.13.5 |
| UI | Node 24.24.0, npm 9.2.0, Vitest 4.1.12, Playwright 1.66.0, Google Chrome 159.0.8154.112 |
| `pyproject.toml` | `e8c0fe18ba8b9f116cf323e2e9228b6a692c286ac5b12f527a6bd2aa1375dab3` |
| `packaging/requirements-frozen.txt` | `997a41e378860981351c4c1b4f0d1df54eb273b44edd1a44b849e568c9bc8353` |
| `frontend/package.json` | `162865b0ce5031704d8c9c86f6aa9332cd1a67eaa7d74fbed7fcef44cb28219b` |
| `frontend/package-lock.json` | `16be5a49bc7c2fbdab094850b4d2fea55b70362fe1876c3e97c715015185a1ee` |

The source digest covers the UTF-8 relative path, a zero byte and the raw 32-byte SHA-256 of the file, repeated in sorted path order. It identifies names and contents. It does not attest to filesystem permissions or constitute a signed release. The archive also includes its manifest and the [untracked file list](untracked.txt). Verification records under this directory are outside the source hash to avoid circular checksums.

All paths present at the base commit remain represented. The [inventory](inclusion.csv) identifies 339 modified files and 331 additions relative to that commit. Seven of the additions were marked for addition by another editing session and 324 were untracked at freeze time. Of these 670 paths, 401 already had the same contents in the starting export, 228 changed during the session and 41 were added. These counts describe bytes, including parallel edits. They do not assign authorship. Of the files in the exchange package, only `risk.py` and `hyperliquid.py` differ from the starting export.

**Comparison with the starting export.** The local review patch `.tmp/phase-0-21eb7311bf0177fa/forven-phase-0-since-start.patch` covers the 269 changed paths recorded during the session. It includes parallel desk work. Its SHA-256 is `28d8698f23385a0052fe4797f01054cb109ac755a6e27428be7cbb9e7f376bea`. The 228 modifications and 41 additions account for 16,895 added lines and 4,447 removed lines. No file was deleted. Applying it in a new disposable copy of the exact starting export reproduced all 2,730 file hashes with no extra files. It starts from the uncommitted snapshot. Do not apply it to the working checkout or assume it applies to the base commit.

**Scope of the desk.** The integrated export includes the concurrent chart, desk, selection and portfolio edits present at 17:16 UTC. The frontend tree was compared byte for byte with the copy that passed its unit and Svelte checks. Two independent HTML mockups, `docs/live-trades-preview.html` and `docs/live-trades-hybrid-preview.html`, are outside this build. No edits in progress were reverted. Recover the named archive if the workspace has moved. A checksum failure on later source means the evidence cannot be applied directly to it.

## Test results

**The integrated runs had zero test failures.** Backend totals include the serial files once. Smaller groups are shown to make individual findings reproducible. They overlap the full runs and must not be added to those totals.

| Check | Observed on this candidate |
| --- | --- |
| Backend | **15,527 passed**, 4 skipped. Main run with five workers and file distribution, 15,505 passed in 783.59 seconds. Serial parity and portability, 22 passed in 10.42 seconds. 5 warnings. |
| Backend quality | Preflight, dependency check on 130 packages, Ruff, whitespace, configuration generation, architecture and formatting checks passed. The largest import cycle fell from 208 modules at audit time to 179. Its limit remains 180. |
| [Original regressions](failures.csv) | All 64 node IDs passed in 66 cases. Their 26 files passed 972 tests with one Windows-only skip. |
| [Short review](review-tests.txt) | 157 passed in 66.13 seconds. Includes 72 cases from the three new ownership and reconciliation suites. |
| Portfolio sizing | [Independent allocation checks](../../../../scripts/verify_portfolio_bounds.py) passed 3,000 deterministic batches with seed 20261223. Both flat and committed books were checked with three allocation methods. See the [decision counts](bounds.json). |
| Synthetic observations | The [observations](observations.json) match the stated [examples](README.md#demonstrated-behavior). Two random submission IDs are labeled synthetic-A and synthetic-B. |
| Data acquisition and simulation | The [integrated test](test_data_journey.py) passed in 9.18 seconds. It follows a repaired 2,005-bar input into eight offline runs. |
| Frontend | Svelte reported zero errors and warnings. Vitest passed **1,609 tests across 150 files**. Asset verification checked 35 HTML pages, 35 inline scripts and 173 local assets. |
| Browser | **87 packaged** in 3.5m and **86 development** in 3.0m, two workers per run. No browser test required a retry in either run. |
| Wheel and startup | Installed `forven-1.0.0-py3-none-any.whl` in a separate environment with 119 packages. No `orjson`. The installed app read 240 files, checked 35 pages, served five dynamic links and rejected three invalid paths on both startup and restart. The portfolio report digest matched. Mainnet stayed disarmed. |
| Installed access | The installed API denied all six reads and resume requests with absent or incomplete credentials. The task stayed interrupted. Authorized reads returned redacted checkpoint metadata. Both WebSocket paths denied missing credentials and accepted an ephemeral test key. The probe opened no network connections. |
| Installed engine | Engine 15 matched six BTC and ETH reference cases at 1h, 4h and 1d across **196,253 market rows, 492 windows and 10,926 closed trades**. The test data contained 72 gap intervals. Per-input hashes and normalized result hashes are in [checks.json](checks.json). |
| Historical recovery | The v0.6.0 and v0.7.0 fixtures each started at 5,001 records, upgraded to 5,002, restored 5,002, rolled back to 5,001 and moved forward to 5,002 again. Four portfolio receipts and the unresolved hold survived each applicable stage. |
| Five-minute simulation | 31 cycles in 300.12 seconds, 2 restores and a single result digest for all 23 trades each cycle. The synthetic search took 34.17 ms at the median and 56.50 ms at the slowest sample. This is a short consistency exercise. Longer paper runs remain open. |

**Installation limit.** The release smoke test entered the FastAPI lifespan without starting a scheduler or execution worker. Health was `degraded` on both starts. The only health issues were `scheduler heartbeat missing` and `api task-worker heartbeat stale`. The keyless in-process check also logged the two expected notices about unset API and operator keys. The [installation verifier](../../../../scripts/verify_release_install.py) checks this allowlist. Operational worker health and live venue compatibility remain outside this check.

**Repeatable build.** The first wheel came directly from the local export, with SHA-256 `e4ac97dc1c6e22e895e793f10994d068e4e02566caad92a51a5c127b8b5913d7`. The source archive normalizes file permissions to 0644 or 0755. Across all 736 ZIP members, file names, order and payloads matched. Only 19 Unix permissions differed in the central directory. Eighteen entries changed from 0664 to 0644 and one from 0600 to 0644. Comparing the two ZIP streams with those 19 fields normalized in memory left no differences. Three wheel builds from the archive were byte-identical. Both builds passed installation, restart and all six engine comparisons with identical results. A second fresh extraction passed all 157 short-review cases in 78.43 seconds.

The archive-built wheel measured 7,344,091 bytes with SHA-256 `2c0202bf582f48611b87341b22e56326abc255d81c76187871d113f3d4b13b07`. It was used only for verification. The named source archive and [source inventory](manifest.sha256) identify the review candidate.

**Review of platform coverage.** Six [infrastructure checks](../../../../tests/test_harden_infra.py) initially skipped because the host lacked PowerShell. All 40 tests in that file passed with PowerShell 7.7.1 extracted under a temporary prefix. The signed Microsoft Ubuntu 24.04 package index was verified against the system keyring. The index file and package matched the listed SHA-256 checksums. The `powershell_7.7.1-1.deb_amd64.deb` file had SHA-256 `1ffa95b01af211cfaa694874125ed8944bae4003d08dc62aa000da9913b745da`. No system package was installed. The [junction check](../../../../tests/test_data_next_ops.py) still requires Windows. Three tests import private, unshipped strategy files named `bollinger_rsi_mean_reversion`, `ADX_TREND` and `obv_divergence_mr`. The source export excludes custom strategies except for the package initializer. None was copied in to make a test run. Python warnings concerned the Discord dependency's deprecated `audioop` import. npm emitted a `url.parse()` deprecation notice. No test was marked as an expected failure to change the result.

## What changed during investigation

- The starting export reproduced all **64** named failures in one run. The original 26 files span policy, risk, confirmation, accounting inputs, startup, ownership, scan contracts, settings and architecture. The initial two complete backend lanes gave 14,992 passes, 64 failures and 10 skips.
- A throwaway fixture restored the earlier risk defaults, enabled both probation switches, set three family shots and made all seven paper checks advisory. It produced 49 passes and 15 failures. This diagnostic helped separate policy assumptions from defects. The [register](failures.csv) maps every old node to a domain, severity, disposition, earlier-default result and current result. The original scanner time-budget node now runs three modes. A 66-case run covers all 64 original IDs.
- Intermediate regressions included a paper session tested with a live record, unavailable confidence settings being mistaken for a measured value, and a confirmation fixture with inconsistent splits. Affected fixtures now carry the real execution binding or explicitly isolate a single gate. Default-preserving tests, strict checks and end-to-end workflow checks remain in place.
- The first frozen full run found one further failure. Generic receipt handling hid a scheduler outage from the idea API. The unmodified node reproduced independently. Recognized queue states now reach the operator. Arbitrary error text, private paths and SQLite details stay hidden. All 26 submission and URL tests passed after the correction.
- A second ownership review reproduced five timing races, one wrong-account cleanup and two missing direct-order claims. All eight failed before repair. The [ownership suite](../../../../tests/test_pool_owner.py) also covers manual settlement, partial fills and a replaced claim. Its 54 tests and the wider 1,632-case execution selection passed. An independent accounting review reproduced premature rounding, a legacy paper scope omission and a flat-trade denominator mismatch. The corrected 300-fill sample reports $0.012 and 300 wins. The two paper engines together report −$2 on +$4 and −$6.
- A resumed legacy task could lose its previous charge, and contradictory usage fields could understate exposure. The billing follow-up reproduced 14 failures before fixes. Its wider selection passed 322 tests. The recovery guide explains which ambiguous attempts continue to hold capacity and why an interrupted Brain turn may still need review.
- One earlier UI unit process exited with status 143 without reporting an assertion failure. The cause was unconfirmed. A fresh isolated run on the same export completed all 1,606 then-current tests. The audit's Propr and strategy-detail timeouts were also exercised under concurrent load. A separate packaged browser failure exposed stale simulation controls during refresh. Delayed response tests now cover the successful reload, failed read and retry without resubmission.
- A later in-progress desk revision produced two Svelte prop errors and failed desk journeys. The desk parent passed `filters` before its child components accepted it. After both sides of the change arrived, the desk bound the blotter control and passed `showFilters` to the strategy rail. The UI tests use the visible filter control. The earlier working desk also passed 87 packaged and 86 development browser checks. The archived build includes the newer desk.
- The first billing recovery fix introduced an upward dependency from storage into cost reporting. The original architecture test caught it in both the grouped and full runs. The database now snapshots raw task usage and time under the queue writer lock. One reporting function handles pricing in both the daily and task readers. The focused 152-case selection passed with the unmodified import tests.
- Several concurrent local verification processes exited with signal 15. The cause is unknown. The affected partial outputs were discarded as acceptance evidence. Only orphan test servers traced to the temporary export were stopped. Each interrupted check was run again from a verified copy.
- A pre-final snapshot passed 15,455 backend cases with four exclusions. Additional recording fakes then showed that an accepted two-unit IOC with a lost reply could be repeated against a peer's two units. A price missing from another acknowledgement could be replaced with a midpoint. The original shared-position lock expired independently of the signed order. The order now has a durable receipt requirement on both sides of zero. An order number containing 429 caused a timeout to be retried in the original adjustment test. Only an explicit HTTP 429 can authorize this retry now.
- Four races reproduced an account switch or a competing order while acquiring the signer for a manual repair. Three more exercised a changed account before selecting the first order. The repair rechecks pending ownership and the recorded wallet. A changed owner can also intervene between a staged fill and settlement. The final writer validates the receipt and the current lot again. Six synthetic finalizer calls using a price and a source label were rejected after the fix. An emergency settlement keeps its own price and costs.
- The new order bindings exposed stale test adapters that accepted only the previous signatures or returned an extra protective-order acknowledgement for a single IOC. The test adapters now check the original lot, simulate only the orders actually requested and run the pre-signing check. The recording tests still traverse the production order path. No venue or provider was used to validate these behaviors.
- No blanket retries, wider global timeouts, restored legacy presets or relaxed import and formatting thresholds were used. Counts from scoped, diagnostic and repeated runs are excluded from the aggregate result.

## Changes after the archive

The shared checkout continued to change during verification. At 17:31 UTC a separate disposable copy differed from the source manifest at the four paths below. The changes cover cost verification, reminder handling and related tests. Only the four listed replacements were in the application and test code for this check. Later strategy-detail and probation UI edits were outside both copies. The source verifier correctly reported a mismatch in the checkout. Use the archive for the integrated results above.

| Replacement path | SHA-256 at the separate check |
| --- | --- |
| `forven/notification_policy.py` | `67234a16979b6d7c6b00336467df6992ba11d24f590d2a2db5cfe2992271249c` |
| `forven/notifications.py` | `82da8f68a6d922247ea929036cc116cb290e9885bddc79f6cff71544c4d303a0` |
| `forven/probation_costs.py` | `17d82967a91809e704081359e3acd64dc647879915a0eb2348ec7ee909f9cbc0` |
| `tests/test_probation_cost_verify_job.py` | `38f88d5ec60226f58718da879d8daf831c0590831acaf0f97ee9a13807931de6` |

The following selection passed 256 tests in 40.96 seconds with three dependency warnings about `audioop`. This count is separate from the integrated total. It checks interaction with Phase 0 close handling and accounting. The later revisions still require integrated verification if included.

```bash
python -m pytest -q -rfEs --tb=short -n 3 --dist loadfile \
  tests/test_probation_cost*.py tests/test_notification*.py tests/test_trade_report_accounting.py \
  tests/test_pool_owner.py tests/test_shared_close_ownership.py tests/test_close_emergency_ownership.py \
  tests/test_netting_mismatch_ownership.py
```

**Further compatibility check at 17:33 UTC.** This separate copy differed at nine paths. The earlier hashes for both notification modules and `tests/test_probation_cost_verify_job.py` still applied. The other six replacements are below. Using the same set of 2,730 manifest paths, the 17:31 copy had digest `bb253225236fdf68394015168850ebbfed12929c1bfcd0cf0268832c7cf6c941` and the 17:33 copy had digest `c42e8e48d6321268c8d52324aa4b88dff82f564e35f7aac017008ac8b3f474cf`. Review documents and the two standalone mockups are outside both digests.

| Replacement path | SHA-256 at 17:33 UTC |
| --- | --- |
| `forven/probation.py` | `4d698f7f58d888b4f2b14ac531e21e6f8c45beabe51d0ed20bc8a81de3ee2c10` |
| `forven/probation_costs.py` | `45f4436e4026e75cd607344e450fdc14d0c892c9265b866ed7d2a51e2d2ca823` |
| `frontend/src/lib/api/probation.ts` | `6e0b2d67ab4f92d7ae8e9e106ac3b336f2bda22ca2e293f778a79f09d5d9558e` |
| `frontend/src/lib/components/probation/ProbationPanel.svelte` | `8c606ab25460f72fac41fec41362e1c736cad9880f242e1946cdd14deed67e19` |
| `frontend/src/routes/lab/strategy/[id]/+page.svelte` | `465b2eaf79e9a54d6484bc62f24727d9c863138a44cd86bf36bf54063b4992e9` |
| `frontend/src/tests/probationPanel.test.ts` | `00eb30bee7d024beff2b065d7386e6110411704326c5138e1e72655aa13680f3` |

The wider selection passed 652 backend tests in 95.64 seconds with three dependency warnings. Svelte found zero errors and warnings. All 136 tests in the five selected UI files passed. These two compatibility runs overlap. Subsequent scheduler and manual edits are outside both checks. Rebuild the intended revision and rerun the integrated checks before sign-off.

```bash
python -m pytest -q --tb=short -rfEs -n 3 --dist loadfile \
  tests/test_probation*.py tests/test_notification*.py tests/test_trade_report_accounting.py \
  tests/test_pool_owner.py tests/test_shared_close_ownership.py tests/test_close_emergency_ownership.py \
  tests/test_netting_mismatch_ownership.py tests/test_paper_evidence.py
cd frontend
npm ci --no-fund --no-audit --offline
npm run check
npm test -- --maxWorkers=2 src/tests/{probationPanel,strategyDetailReadiness,strategyDetailRoute,deskNetMeasurement,netMeasurement}.test.ts
```

## Reproduction

Use Bash on a disposable machine or in an isolated working directory. Read [the project rules](../../../../AGENTS.md) and [the release guide](../../../RELEASING.md). The test environment must not inherit an operator home, credentials, data, active custom source or provider configuration. The installation and browser checks used cached dependencies. No real API access or wallet is necessary.

First recover the verified files. The following runs from the project root with the local archive. A recipient can substitute the path to a transferred copy with the same hash.

```bash
set -euo pipefail
project=$PWD
work=$(mktemp -d)
review="$project/docs/audits/phase-0/implementation"
mkdir "$work/review"
cp "$review/review-tests.txt" "$review/test_data_journey.py" "$review/verify_installed_access.py" "$work/review/"
archive="$project/.tmp/phase-0-21eb7311bf0177fa/forven-phase-0-21eb7311bf0177fa.tar.gz"
printf '%s  %s\n' 72df1785278da80423ee9bba512659769480eac4987311d6aea96053d000408b "$archive" | sha256sum -c -
tar -xzf "$archive" -C "$work"
python3 -I "$work/source/docs/audits/phase-0/export_candidate.py" --export "$work/verified"
```

On a matching checkout, `python3 -I docs/audits/phase-0/export_candidate.py --export "$work/verified"` also works directly. Use a fresh destination for each run. The reviewer fixtures are adjacent to this record and are copied separately. The verifier refuses missing, altered, duplicate, unsafe or indirect inputs. It ignores unrelated additions and checks the copied bytes again. Negative controls exercised these cases, an empty manifest, an in-tree destination and an existing directory.

Use a fresh copy of `verified` for each independent lane. The backend lane used a fresh virtual environment with the approved test dependencies, an offline editable install of the export and a dependency check. Use the project's test extra and frozen runtime pins. Confirm that `orjson` is absent. Keep the virtual environment outside the exported source. This shell fragment illustrates the process boundary after provisioning the dependencies. Put a supported Node binary in `$work/venv/bin` and supply PowerShell on `PATH` for the six cross-host script tests. Use a disposable process environment where the test fixture PID 999999 is absent.

```bash
lane=$(mktemp -d "$work/lane.XXXXXXXX")
cp -a "$work/verified" "$lane/src"
cp -a "$work/review" "$lane/review"
mkdir -p "$lane"/{home,profile,results,tmp,cache}
cd "$lane/src"
env -i HOME="$lane/home" USERPROFILE="$lane/home" LANG=C.UTF-8 \
  PATH="$work/venv/bin:/usr/local/bin:/usr/bin:/bin:$work/powershell/7" VIRTUAL_ENV="$work/venv" \
  TMPDIR="$lane/tmp" XDG_CACHE_HOME="$lane/cache" XDG_CONFIG_HOME="$lane/home/.config" \
  FORVEN_HOME="$lane/profile" FORVEN_REPO_RESULTS_DIR="$lane/results" \
  POWERSHELL_TELEMETRY_OPTOUT=1 POWERSHELL_UPDATECHECK=Off DOTNET_CLI_TELEMETRY_OPTOUT=1 \
  OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 \
  bash --noprofile --norc
```

## Short review

The [selectors](review-tests.txt) cover the highest-impact failure cases. Run in the disposable shell from the preceding section. The new ownership suites are included in full. This selection and the grouped checks overlap the backend total.

```bash
printf '%s  %s\n' a3decabb2dc2a042eb5dc589a0c2630d34a3ef8333192ee163f1b5ead1a24297 ../review/review-tests.txt | sha256sum -c -
python -m pytest --tb=short -q -rA @../review/review-tests.txt
```

| Failure exercise | Expected observation |
| --- | --- |
| Change or replace the selected result | Cache, listing and commit recheck the bound evidence. A newly arrived peer can stop an approval. |
| Remove one peer from the sizing input | At most the ordinary units reach the fake exchange. A measured reduction still applies. |
| Lose an order reply, change wallets or interrupt a close | The original lot stays claimed. Another strategy's lot keeps its units. A new emergency hold survives stale replies. The repair does not sign against a changed owner. |
| Compare a partial, cost-bearing or breakeven fill | Dollar values, unknown fees and the population counted in each rate agree with the reporting definitions. |
| Send two ideas with the same title and retry one | Two distinct requests produce two tasks. Reusing one request's key does not create another task. |
| Interrupt a tool, overlap workers or lose the spend ledger | No repeated tool effect, duplicate reservation or paid attempt without verifiable capacity. A late receipt is matched once. |
| Attempt protected actions without credentials | Operator and WebSocket access is refused. An absent workflow cannot grant admission or spend a trial. |
| Restore an interrupted profile twice | Saved settings, protected usage, unresolved holds, files and receipts survive. |

## Full checks

Run the following in the isolated shells. The two serial files run together after the parallel run. The grouped 26 files and exact nodes are separate regression proofs. The supplementary data test is copied into a separate test export to use the project's synthetic fixtures.

```bash
python -I -c 'import importlib.util as u; assert not u.find_spec("orjson")'
python -m forven.preflight
python -m ruff check forven tests
python -m pytest -q -rfEs --tb=short -n 5 --dist loadfile \
  --ignore tests/test_strategy_worker_parity.py --ignore tests/test_strategy_portability.py
python -m pytest -q -rfEs --tb=short tests/test_strategy_worker_parity.py tests/test_strategy_portability.py
mapfile -t cases <docs/audits/phase-0/backend-failures.txt
python -m pytest -q --tb=short -rA "${cases[@]}"
mapfile -t files < <(cut -d: -f1 docs/audits/phase-0/backend-failures.txt | sort -u)
python -m pytest -q --tb=short -rs -n 2 --dist loadfile "${files[@]}"
python -I docs/audits/phase-0/probes.py
PYTHONPATH=. python scripts/verify_portfolio_bounds.py
cp frontend/src/lib/settings/backendDefaults.generated.json ../before.json
python -m forven.settings_manifest
cmp frontend/src/lib/settings/backendDefaults.generated.json ../before.json
```

For the [integrated data test](test_data_journey.py), verify SHA-256 `c1ec0e9606c45dd9d273e45ba5695e3c5e4463c4efa512b19bfae1ef4112e164`, copy the file to `tests/test_data_journey.py` in another disposable copy and run `python -m pytest -q tests/test_data_journey.py`. The test starts with 1,200 incomplete rows, repairs an overlapping download, verifies 2,005 rows across storage, catalog and simulation, and checks 210 warmup and 1,795 scored bars. Two independent previews run eight kernel simulations across proposal, control and cost settings. The normalized trades, equity, reports and input digests agree. No strategy or result is registered.

Run UI tests inside an isolated frontend copy. Make the prefilled npm cache available explicitly by setting `npm_config_cache` to its absolute path in the disposable shell. The checks here used `npm ci --offline` with the existing cache, then `npm run check` and `npm test -- --maxWorkers=3`. The browser lane used another clean install, a packaged build, and both Playwright configurations. A temporary configuration imported the repository configuration and set only `use.launchOptions.executablePath` to `/usr/bin/google-chrome`. No retry count or timeout was changed.

```bash
cd frontend
npm ci --offline --no-fund --no-audit
npm run check
npm test -- --maxWorkers=3
# Repeat in a fresh copy for the browser tests
npm ci --offline --no-fund --no-audit
./node_modules/.bin/svelte-kit sync
FORVEN_PACKAGE_BUILD=1 npm run build
python ../scripts/verify_release_frontend.py build
cat > isolated.playwright.config.ts <<'CONFIG'
import base from "./playwright.config";
export default { ...base, use: { ...base.use, launchOptions: { executablePath: "/usr/bin/google-chrome" } } };
CONFIG
FORVEN_E2E_PACKAGED=1 npm run test:e2e -- --workers=2 --config isolated.playwright.config.ts
npm run test:e2e -- --workers=2 --config isolated.playwright.config.ts
```

Ensure the isolated shell can find the verified uv binary. For the offline wheel lane, use the verified source root in a separate clean copy. Point `build` at the packaged frontend directory from the browser lane, `wheelhouse` at the approved local distribution cache and `SOURCE_DATE_EPOCH` at the base commit timestamp. Pass the cache paths explicitly when using an empty environment. The target environment contains the frozen runtime pins and the wheel. Run the installed CLI from outside the source root.

```bash
export SOURCE_DATE_EPOCH=1797968141
python -m pip wheel --no-build-isolation --no-index --no-deps --wheel-dir .. .
python scripts/verify_release_wheel.py ../forven-*.whl
uv venv --offline --python /usr/bin/python3 ../install
py=$(realpath ../install)/bin/python
uv pip install --offline --find-links "$wheelhouse" --python "$py" \
  -r packaging/requirements-frozen.txt ../forven-*.whl
uv pip check --python "$py"
"$py" -I scripts/verify_release_json.py
"$py" -I scripts/verify_release_install.py "$build"
(cd .. && "$py" -I -m forven.preflight && "$py" -I -m forven --help >/dev/null)
"$py" -I scripts/verify_release_parity.py
```

The [installed access probe](verify_installed_access.py) uses the installed wheel with temporary per-process keys, a fresh profile and no network listener. It sends requests through FastAPI in process. Run it in the same wheel shell. Verify SHA-256 `17b893ccddf9cadf5f10a144c8ea5a4df6d218ff09ed296977fe94099cb0b91d` before use.

```bash
"$py" -I ../review/verify_installed_access.py
```

The recovery and short simulation scripts need local Git history. Point `GIT_DIR` at a trusted local clone containing the base revision and both historical tags, set `GIT_WORK_TREE` to the verified disposable source, and set `GIT_OPTIONAL_LOCKS=0`. The application under test reads the exported package and templates. The history supplies the older code. No release, service, deployment or trade is started by these scripts.

```bash
python -I -B scripts/release_recovery.py --working-tree --base v0.6.0
python -I -B scripts/release_recovery.py --working-tree --base v0.7.0
python -I -B scripts/release_soak.py --seconds 300 --interval 10
```

The short simulator reports a modified working tree because the export includes local edits. A clean-revision qualification must run the separate [release procedure](../../../RELEASING.md).

## Decision and recovery

Codex integrated and verified the source on 29 December 2026. Independent assistant reviews addressed ownership, admission, provenance, accounting, agent cost, role context and recovery. The operator supplied the risk ceilings and paper modes, and deferred the other defaults. These records support maintainer review. They do not authorize deployment.

**Keep gate D on hold** pending an agreed source revision, human review of the combined changes, a decision on deferred policy for activation, and review of the recovery record. Recheck any newer UI or policy revision before carrying these results forward. Keep [gate R](../../../agent-research/release-readiness.md) open for the clean platform and historical upgrade matrix, longer paper exercises, incident handling and full route and integration coverage. For rollback, stop new affected submissions, keep position protection active, preserve receipts and pending holds, and restore the matching complete source and profile to a separate location under the [rollback procedure](../../../UPGRADE.md).
