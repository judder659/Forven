# Forven Phase 0 audit

**28 December 2026 · Local working tree · Release recommendation: hold**

The first priority is to correct the evidence feeding portfolio decisions. The current calculation can award the maximum sizing multiplier when an open peer has no measured correlation. It can also count 90 days of returns from two observations and select a what-if result excluded by the normal evidence rules. These are reproducible with synthetic data. The scanner uses this calculation when the shared pool is active. Downstream admission checks still apply. There is no evidence here of an actual order, loss or affected operator account.

The [implementation plan](../../phase-0-implementation-plan.md) sequences the fixes and the tests required to clear them. The [observations](observations.json) are actual outputs from the [reproduction script](probes.py). The [verification record](verification.md) records the automated runs and limitations.

## Scope and interpretation

The unit of review is the local **working tree**, based on `4781bd38efd6aae1c4716dd9e59b76e7a804bbbc`. It includes 202 modified and 270 untracked files before this audit. A clean checkout of that commit lacks important dependencies of the changes, including portfolio, execution, archive and UI modules. The audit covers 701 Python modules in the package, 50 router files, 41 Svelte page files, the test suites and release tooling at inventory level. It combines full-suite execution with targeted code tracing and synthetic experiments. It does not establish line-by-line review, coverage of every route or approval for deployment.

- **Reproduced** means a local fixture exercised the behaviour. **Source** means a code path was inspected without asserting a real incident. **Decision** identifies a change in policy that needs an explicit disposition. **Open** identifies unverified behaviour.
- **P0** blocks release of the affected path. **P1** blocks autonomous research or the affected operational workflow. **P2** covers consistency and maintainability. A test failure is classified independently from a confirmed product defect.
- No operator database, market history, installed strategy, wallet or provider credential was used. All financial examples are synthetic. Read-only inspection of exchange-related source was limited to application behaviour and release differences. No trading controls were changed.

## Findings

### F01 · P0 · Missing peer data can increase the sizing basis — reproduced

In [portfolio_fit.py](../../../forven/gauntlet/portfolio_fit.py), `open_book_correlation_multiplier` returns neutral when the candidate lacks a series. If the candidate has a series and its only open peer has none, the loop records zero matches, leaves the sum at zero and returns the ceiling. The probe returned **1.25× with zero matched peers**. [shared_pool.py](../../../forven/shared_pool.py) turned a synthetic $1,000 equity input into a $250 sizing basis versus $200 at the fixture's base share. This is a sizing input, not an order amount.

[Scanner](../../../forven/scanner.py) around lines 8418–8462 replaces sizing equity before deriving full units. It still applies stage ceilings, sizing checks and account admission. The shared-pool setting is conditional and its module default is slots. The separate [asset correlation budget](../../../forven/portfolio_correlation.py) does not establish whether the strategy-level data was complete.

**Required outcome.** Distinguish verified empty book, complete measured overlap, partial coverage, missing history, stale snapshot and read failure. Incomplete evidence must never earn an uplift. Preserve stricter existing reductions. Verify the routed wallet, exposure snapshot and allocator revision used for the final decision.

### F02 · P0 · Portfolio evidence selection can disagree with the accepted run — reproduced

[Portfolio fit](../../../forven/gauntlet/portfolio_fit.py) around lines 120–189 selects by available file and trade count. The fixture inserts a current BTC baseline with 20 trades and an older ETH what-if result with 50. The [canonical visibility predicate](../../../forven/transition_evidence.py) returns only `current1`. The fit selector chooses `older1`. It also lacks a check against the exact strategy revision, parameters, market, timeframe and bound confirmation. This selector feeds both peer comparison and shared-pool correlation. It can combine metrics from one run with the equity series of another.

**Required outcome.** Resolve a specific admissible result and its verified artifacts through the shared evidence layer. Reject deleted, trashed, demonstration, what-if, stale or mismatched inputs. A missing bound result must stay missing. Re-evaluation must not consume a protected test.

### F03 · P0 · Sparse data creates false coverage and stale results — reproduced

In [portfolio_fit.py](../../../forven/gauntlet/portfolio_fit.py) around lines 191–222, the daily loader carries the last equity over every absent date. Two equity points on 1 January and 1 April generated **90 returns**. Two such series produced **1.0 correlation**, enough rows to clear the 60-day overlap check. The same module caches a cohort by strategy IDs for up to six hours. After a missing series was added, a normal read remained empty until forced refresh. The probe also supplied an explicit Sharpe of zero and got 2.01 back because a truth-value fallback replaced zero with a series-derived value.

The scope of the defect depends on the artifact contract. An explicitly verified flat day can be valid. An unexplained gap or downsampled chart cannot establish a daily observation. Current portfolio aggregation also changes the denominator as members drop out of history.

**Required outcome.** Carry observation masks, missing reasons, revision IDs and member weights. Use verified common intervals and finite values, including zero. Invalidate on data, artifact, strategy, cohort and profile changes. Demonstrate results on real-format synthetic full and compact artifacts.

### F04 · P0 · Risk and research policy changes need an explicit release decision — decision

Compared with the base commit, [exchange risk](../../../forven/exchange/risk.py) raises the mainnet drawdown ceiling from 5% to 20% and the daily loss ceiling from 3% to 6%. Testnet values also change from 10% to 25% and 5% to 8%. [Research defaults](../../../forven/research_contract.py) and the [holdout module](../../../forven/research_holdout.py) raise the family allowance from three to five tests per cutoff. Modified tests and settings text indicate deliberate edits. They do not establish operator authorization or the effective limits of an existing profile.

**Required outcome.** Review each change separately from technical fixes. Demonstrate the effective values for a fresh profile, missing fields, saved tighter limits, legacy fields and upgraded installations. Preserve all prior test consumption. Do not grant new attempts to clear a review. An unaccepted widening stays out of the release candidate.

### F05 · P1 · Enforced checks can lose their evidence without a clear outcome — source

In [policy.py](../../../forven/policy.py) around lines 5780–5816, missing cost coverage skips that comparison. Any exception evaluating portfolio fit becomes `None`, dropping the peer and losing-side checks together. A null verdict also skips those branches. [Paper door settings](../../../forven/paper_door.py) mark all three as enforced by default. [Gauntlet status](../../../forven/gauntlet/status.py) can fall back to strategy metrics when the workflow lookup raises. Other gates can still block the strategy. This audit did not demonstrate an end-to-end promotion.

**Required outcome.** Give each check its own measured, unavailable, not applicable or operational status. No applicable peers is a legitimate case. An unreadable cohort is different. Use one versioned decision for dry runs, actual evaluation, UI and explanations. A missing required input must defer with a structured reason. Preserve advisory settings, existing gates and operator holds.

### F06 · P1 · Trade summaries can reverse the sign of a result — reproduced

The probe inserts one legacy-style closed trade with $1 gross, $2 costs and −$1 net. [Canonical trade accounting](../../../forven/trade_accounting.py) returns −$1. [Overnight summary](../../../forven/jobs/overnight_summary.py) reports +$1, and [strategy performance](../../../forven/api_domains/analytics.py) reports +$1 and one win. Both sum raw dollars. The latter uses raw percentages for wins and groups by strategy label across execution types. The summary also combines environments. The discrepancy concerns reporting, with no evidence of a changed ledger balance.

**Required outcome.** Expose gross and net explicitly, identify environment and population, and reconcile one trade through journal, calendar, dashboard, summary and performance API. Preserve already-net kernel rows and distinguish incomplete receipts from real zero costs.

### F07 · P1 · A second operator idea can disappear behind a successful response — reproduced

[Strategy creation](../../../forven/strategy_creation.py) uses a title, text prefix or URL as its label. [Task creation](../../../forven/db.py) deduplicates active, strategy-less work by agent, type and title. Two different texts titled “Pullback” both returned success with task ID 1. Only the first text was persisted. A shared first 80 characters can produce the same issue.

**Required outcome.** Bind retries to a submission ID and normalized request digest. Distinct ideas with the same display title need distinct records or a visible conflict. Return created, reused, blocked or rejected with a durable receipt. Preserve automatic creation limits and duplicate protections on existing strategy tasks.

### F08 · P1 · Spending controls and reporting disagree under missing data — reproduced

[Execution state](../../../forven/agents/execution_state.py) retained 11,000 tokens for an unpriced model. The task and yield views showed $0. [Billing guard](../../../forven/billing_guard.py) counted a $0.07 estimate and blocked against a test cap of $0.05. When the spend reader raised, the same check returned allowed with $0.00 spent. This is the documented best-effort fallback in that module. The result establishes a guard decision only. No provider was contacted. Read-before-call checks also cannot by themselves reserve remaining capacity for concurrent workers.

**Required outcome.** Report recorded, estimated, unknown and genuinely free usage separately. Hold new chargeable work when an enabled limit cannot be evaluated. Keep repair, reconciliation and protective services available. Establish single-counted call receipts now and leave mission-specific envelopes for Phase 1.

### F09 · P1 · Portfolio and stage explanations overstate the evidence — reproduced and source

- The [coverage brief](../../../forven/gauntlet/portfolio_fit.py) reported two effective independent bets, zero mean correlation and balanced 50% long share with no history or side counts. [Strategy creation](../../../forven/strategy_creation.py) can pass that summary to a developer. Display unknown and include pair and side coverage.
- A −0.05 return fraction was printed as −0.05% in a losing-side explanation. The [engine](../../../forven/strategies/backtest.py) uses fractional returns, so the display should read −5%. Preserve units in the typed response.
- [Paper pool](../../../forven/paper_pool.py) defines coverage as gross movement divided by round-trip cost. The [Gauntlet card](../../../frontend/src/lib/components/robustness/GauntletStatusCard.svelte) calls it net coverage. At 0.13% net and 0.13% reference cost the gross multiple is 2× and the net multiple is 1×. Label the fixed reference assumption explicitly and decide whether policy intends a reference benchmark or the run's own fee model.
- [Agent yield](../../../forven/api_domains/agents_fleet.py) uses rolling timestamps for ideas and strategies and UTC calendar dates for spending. At 01:00 UTC a previous-evening strategy was counted but the prior day's $4.50 spend was omitted. [The UI](../../../frontend/src/lib/utils/agentsHub/yield.ts) divides period spend by strategies created. Align windows and distinguish total agent activity from attributable creation cost.

### F10 · P1 · The numeric settings contract is incomplete — reproduced

[Settings bounds test](../../../frontend/src/tests/settingsBounds.test.ts) found 198 entries for 200 numeric fields. The missing fields in [bounds.ts](../../../frontend/src/lib/settings/bounds.ts) are `pipeline.paper_door.max_peer_correlation` and `pipeline.paper_door.min_cost_coverage`. Backend normalization sets a 0.05–1 range for the former and a nonnegative floor for the latter. Exercise the form, API and effective value after save, including zero coverage and invalid input. Keep the exact manifest test.

### F11 · P1 · The candidate cannot yet be reproduced from its base commit — source

The working tree imports modules that are currently untracked. Examples include [portfolio schema](../../../forven/portfolio/schema.py), [trade payload parsing](../../../forven/trade_payload.py) and [archive storage](../../../forven/storage_archive/store.py). The local wheel passed its resource probe. That does not prove that a partial commit will build. Keep the scope explicit and review related changes as coherent groups. Include the corresponding tests and packaging assets. Avoid staging unrelated private or local files.

### F12 · P0 · Probation policy differs from the tested contract — reproduced and decision

[Policy](../../../forven/policy.py) now defaults the deflated-Sharpe gate to disabled. [Probation](../../../forven/probation.py) also defaults a missing field to disabled. [Probation rules](../../../forven/probation_rules.py) change automatic demotion from enabled to disabled. In the isolated default-preserving tests, low or unavailable confidence fixtures returned eligible and automatic demotion scenarios stayed unchanged. Existing profile overrides and the [readiness migration](../../../forven/readiness_checks.py) can produce different effective settings.

Of 23 failing probation tests, 17 passed when the earlier global confidence default was supplied in a disposable test fixture. With the earlier automatic demotion default as well, 22 passed. The remaining test passes a partial configuration directly and expects the confidence check. These experiments isolate the contribution of the defaults. They are neither a fix nor authority to change an operator's choices.

**Required outcome.** Decide the intended defaults, explicit overrides and upgrade semantics. Define the safe action while demotion awaits a person. Keep stop and exit monitoring active. Compare status, gate report, manual action and watchdog in each mode, including existing holds, missing measurements and pre-existing consent.

### F13 · P0 · Conflicting provenance can still appear in an execution review — reproduced

The stale-fingerprint case in [execution review](../../../tests/test_execution_review.py) returned a candidate after the stored fingerprint had been changed. [Data provenance](../../../forven/data_provenance.py) now allows a differing digest when the recorded detail is considered equivalent. The test stops at the failed candidate-list assertion. It does not establish that the report was accepted or any order sent.

**Required outcome.** First verify that the stored digest and its own recorded details agree. Then assess any permitted change in current semantics separately, with explicit reason and version. Exercise genuine scale changes, unchanged data, missing metadata and conflicting records. Confirm both candidate listing and the commit-time check use the same contract.

### F14 · P0 · The execution ownership test no longer describes every submission site — reproduced

[Pool ownership test](../../../tests/test_pool_owner.py) fails because `_try_maker_close` calls the submit helper but is outside the approved set of venue-acquiring functions. [The close path](../../../forven/exchange/hyperliquid.py) receives an existing client. This is an architectural test failure. It does not establish unauthorized execution.

**Required outcome.** Review who owns submission, cancellation, reconciliation and fallback on that path. Test a partial fill, an indeterminate cancellation, ownership handoff and external account mismatch with recording fakes. Require evidence that a second request cannot repeat an unresolved close. Preserve the guard and require explicit authorization for any exchange code edits.

### F15 · P1 · Startup can immediately prune the interruption receipt — reproduced on both trees

[Recovery](../../../forven/dataeng/jobs.py) marks jobs interrupted on restart. Pruning compares creation time against 90 days. The [startup test](../../../tests/test_data_next_ops.py) uses a fixed 28 September 2026 creation time, now beyond the retention window. It counts two interruptions and then cannot find their records. The fixture ages over time and the implementation can also discard a newly recorded interruption for a genuinely old job.

**Required outcome.** Specify retention from terminal time for newly recovered jobs, with a documented fallback for legacy data. Pin a test clock and cover fresh, old, exact-boundary, routine and still-owned jobs. Retain enough history to diagnose an interruption.

### F16 · P1 · Settings fallback differs from the effective engine values — reproduced

The [manifest suite](../../../tests/test_finish_manifest.py) found fallback values of 50 bps for both spread and price impact versus backend defaults of 20 and 25 respectively. The generated snapshot also contains `paper_door.min_replacement_sharpe_lift` without a corresponding declared path. The generated file and its expected shape disagree. The running settings overlay can hide a mismatch.

**Required outcome.** Resolve declared versus intentionally internal settings before regenerating defaults. Verify startup, offline, successful read and stale-read states. Do not present a fallback as an effective live limit.

### F17 · P2 · Structural and test maintenance debt — reproduced

The [import layering test](../../../tests/test_finish_db_layering.py) reports a 208-module cycle against a ceiling of 180. The formatting ratchet identifies [paper retry tests](../../../tests/test_paper_retry.py). Two scanner tests use the old call shape after the addition of `live_only`. Check forwarding in both modes and preserve the original concurrency and timeout assertions. Standard Ruff passing does not cover these separate checks.

## Cross-application review

| Surface | Evidence reviewed | Remaining work before sign-off |
| --- | --- | --- |
| Data, catalog, jobs, source alignment and freshness | Data suites, F13 and F15, six packaged market series | Feed interruption, stale caches, gap classification and time-of-availability tests |
| Strategy Creator, strategy imports, Forge, replay, optimization and execution parity | Engine and sandbox suites, installed wheel, protected browser and first-run journeys | Cross-market and regime fixtures, exact accepted artifacts, parity beyond the sample SMA |
| Gates, lifecycle, evidence, paper book, probation and approvals | F02–F05, F12–F13, failing confirmation and holdout tests | Agree on shipped defaults, missing data, versioned decisions and all forward paths |
| Trading desks, calendar, risk, live accounting, execution pools and Propr | F01, F06, F14, simulated bounds, reconciliation and desk journeys | Isolated fault rehearsal, reviewed writer ownership and matched receipt reconciliation |
| Agents, Brain, tasks, Bot Factory, providers and MCP | F07–F09, model usage and queue code, worker and bot suites, deep links | Cross-provider cost caps, restart after effects, memory and identity separation |
| Operations, scheduler, notifications, diagnostics and integrations | Scanner and recovery tests, fake transports, dashboard and browser checks | Sustained multi-worker contention, slow providers, callback and reconnect recovery |
| Local storage, archival, backup, migration and release | Two recovery rehearsals, resource verification, backup journeys, short exercise | Remote outage simulation, current-to-current restore, platform matrix and clean-candidate soak |
| Settings, onboarding, authentication, CLI and navigation | F10, F16, packaged protected project and development journeys | Full packaged route inventory, stale state, accessibility, Windows/macOS and native launchers |

A passing suite shows that the tested scenarios held. It cannot establish coverage of all account configurations, hardware, external integrations or long-running conditions. See the [failure register](backend-failures.txt) for every failing node.
