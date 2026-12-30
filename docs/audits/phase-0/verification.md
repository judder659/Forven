# Phase 0 verification record

[Audit](README.md) · [Repair plan](../../phase-0-implementation-plan.md) · [All failing backend node IDs](backend-failures.txt)

## What ran

Local Linux run begun on 28 December 2026 Atlantic time. Base commit `4781bd38efd6aae1c4716dd9e59b76e7a804bbbc`. The test export contained 2,669 source, test, documentation and packaging files, including tracked and non-ignored untracked work. Before adding these audit artifacts, each file matched the working tree byte for byte. The file-set SHA-256 was `4ba571a98226602c6c748b0027a513e63b8e2762d4dd1f3525f816836b696faf`. It hashes the concatenation of sorted Python Path strings in UTF-8, a NUL byte per path and each file's binary SHA-256 digest. It excludes Git metadata, ignored local configuration, private strategies and installed dependencies.

The disposable environment used Python 3.12.3, pytest 9.2.0, xdist 3.9.0, Ruff 0.17.2, Node 24.24.0, Vitest 4.1.12 and Playwright 1.66.0. The shell's Node 18 was outside the supported range. The offline dependency cache did not contain the full frozen environment. The run used a private copy of available runtime packages, the declared test extras and a fresh editable installation from the export. The frontend used copied installed dependencies. A clean online lockfile install remains a release check.

| Check | Observed result | Interpretation |
| --- | --- | --- |
| Python dependency check, preflight, residual orjson check, Ruff | Passed | Separate architecture and whitespace tests still failed |
| Main pytest lane with six workers and file distribution | 14,970 passed, 64 failed, 10 skipped, 6 warnings in 666.86s | Warnings concerned the Discord dependency's deprecated audioop import |
| Worker parity and portability lane without xdist | 22 passed in 21.04s | Ran in a separate process while other checks were running |
| Exact serial rerun of the initial failures | All 64 failed again, same node IDs in 19.44s | Reproducible independently of parallel distribution |
| Base revision comparison | 868 passed, 1 failed, 1 skipped in the 25 overlapping files | The pool ownership file is new in the working tree |
| Exact base comparison | 62 passed and 1 failed among 63 shared node IDs | The same startup retention case failed on both. Test bodies and defaults can differ between trees |
| Frontend type and Svelte checks | Zero errors and warnings | Settings contract tests are separate |
| First Vitest pass | 1,557 passed and 3 failed | Two 5-second timeouts under concurrent load and one bounds failure |
| Targeted rerun, then second full Vitest pass | Both timeout cases passed. Full rerun had 1,559 passed and 1 failed | The settings bounds failure reproduced. Retain a loaded-run check for the Propr roster and strategy detail timeouts |
| Static package build and verifier | Passed, 35 HTML pages, 35 inline scripts and 169 local assets verified | Dynamic pages and redirects do not each correspond to an HTML file |
| Packaged Playwright | 77 passed, including protected access and first run | Disposable control-plane backend and local Google Chrome 159.0.8154.112 with two workers |
| Development Playwright | 76 passed, including first run | Same browser override. Many scenarios use mocked data |
| Wheel build and standalone resource probe | Passed, version 1.0.0 | Locally built candidate wheel SHA-256 `016423d34ef3cd965f1b938fc014fa33de3aa131bb8dea1ea1d666d6f01503da` |
| Installed-wheel sample parity | 196,253 rows, 492 overlapping windows, 10,926 closed-trade comparisons, 72 gap intervals | Engine 14. BTC and ETH over 1h, 4h and 1d. Equal sample paths do not prove complete market history |
| Portfolio bounds verifier | Passed on 3,000 synthetic input batches | Independent allocator checks cannot validate the scanner's dynamic basis |
| Recovery from v0.6.0 and v0.7.0 | Both passed upgrade, restart, restore, rollback and forward checks | Verified 5,001 original and 5,002 upgraded records, four portfolio receipts and an unresolved hold using the local-source option |
| Short synthetic exercise | 31 cycles over 300.13s, one result digest, 23 fixture trades per cycle, two restores | 5,001-record search median 39.04ms, maximum 160.56ms. RSS range 189,370,368–192,348,160 bytes. Other suites ran concurrently |
| Working-tree whitespace | Failed | Extra blank lines in live fleet, paper retry and scanner midbar tests, plus trailing whitespace in the parameter jitter sweep test |

**Total backend result across the two primary lanes: 14,992 passed, 64 failed and 10 skipped.** Diagnostic and comparison runs are excluded. The skipped cases were not individually adjudicated by this run. Record their reasons with `-rs` before release.

## Failure triage

The 64 cases span 26 files. The groups below partition them by the next investigation, without assuming one defect per test.

| Group | Count | First repair or decision |
| --- | ---: | --- |
| Probation, confidence, demotion and end-to-end probation journeys | 23 | Resolve confidence and demotion defaults, partial configuration and operator consent (F12) |
| Drawdown, kill switch, daily loss, paper separation and related logging | 16 | Review changed network ceilings and independently test temporary halt and persistent kill-switch transitions (F04) |
| Confirmation, validation, robustness, paper admission and revalidation | 13 | Compare frozen versus effective policy. Fixtures encounter walk-forward, jitter, cost stress and thin-edge decisions earlier than expected (F05) |
| Protected family allowance | 2 | Old allowance expected exhausted, current status missing (F04) |
| Execution review and venue ownership | 2 | Restore consistent evidence binding and reviewed close ownership (F13–F14) |
| Scanner call contract | 2 | Exercise explicit and default live-only selection and retain single-flight checks (F17) |
| Startup maintenance | 1 | Time-relative retention and interrupted receipts (F15) |
| Settings manifest | 3 | Reconcile declared fields and backend literals before regeneration (F16) |
| Import graph and formatting | 2 | Reduce the cycle and fix E303 without raising baselines (F17) |

**Diagnostic intervention.** A throwaway pytest fixture set only the global deflated-Sharpe default to the previous enabled value for the 23 failing probation cases. Seventeen passed. Also supplying the previous automatic demotion default raised this to 22. The remaining partial-config test calls the entry checker without a robustness section. No source or operator setting was changed. These runs do not count toward a pass.

## Reproduction

Use a fresh export without `.git` or `.env`, never an operator installation. Follow [project isolation requirements](../../../AGENTS.md). Set an empty home, separate profile, custom source, market and results paths, disable mainnet and remove inherited credentials before Python imports. Install the declared test environment and frontend lockfile in the export. The probe itself requires isolated Python and creates its own temporary profile. Run the following from that export.

```bash
python -I docs/audits/phase-0/probes.py
python -m forven.preflight
python -m ruff check forven tests
python -m pytest -q -rs -n 6 --dist loadfile --ignore tests/test_strategy_worker_parity.py --ignore tests/test_strategy_portability.py
python -m pytest -q tests/test_strategy_worker_parity.py tests/test_strategy_portability.py
mapfile -t cases < docs/audits/phase-0/backend-failures.txt
python -m pytest -q --tb=short "${cases[@]}"
python -m scripts.verify_portfolio_bounds
(cd frontend && npm run check && npm test -- --maxWorkers=4)
(cd frontend && FORVEN_PACKAGE_BUILD=1 npm run build && python ../scripts/verify_release_frontend.py build)
(cd frontend && FORVEN_E2E_PACKAGED=1 npm run test:e2e -- --workers=2)
(cd frontend && npm run test:e2e -- --workers=2)
```

These commands assume Bash and the normal Playwright browser installation. This machine used a temporary Playwright configuration overriding only the browser executable. Use [release instructions](../../RELEASING.md) for installed-wheel parity and clean-candidate verification. For both recovery runs the repository script used `--working-tree` and trusted local source from the original checkout, with disposable version-specific profiles and test data. The five-minute exercise invoked the simulation function from [release_soak.py](../../../scripts/release_soak.py) with 300 seconds and a 10-second interval in the isolated export. It is a smoke test. The official 24-hour clean-revision verification, seven-day integrated pilot, platform builds, live services and private account reconciliation remain unverified.
