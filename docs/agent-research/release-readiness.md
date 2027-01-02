# Release readiness and recovery

[Five-phase plan](../agent-research-implementation-plan.md) · [Development gate D](../phase-0-implementation-plan.md#development-gate-d) · [Release guide](../RELEASING.md) · [Upgrade and rollback](../UPGRADE.md)

**P0-11 · Release owner, platform engineering and QA · Proposed across all phases.** Use this checklist on any candidate proposed for distribution or broad autonomous research. Qualify the features actually included. For example, a Directed-only candidate can ship after its own review with later features absent or provably inaccessible. Run qualification again for a changed candidate. Preserve the official release process and its explicit approvals.

## Release gate R

- [ ] **Freeze.** Record the full commit, versions, dependency pins, package hashes, profile manifest, modes, migration IDs, included feature switches, reviewer, recovery point and target platforms. Confirm D and the [phase demonstrations](../agent-research-implementation-plan.md#delivery-order) for that scope. Revisit every excluded or unresolved finding. A capability still affected by an open blocking finding stays out.
- [ ] **Verify.** Complete the matrix below, record all commands and skips and reconcile the data before and after each fault. Keep production data, credentials, external traffic, payment and actual order submission out of testing.
- [ ] **Sustain.** Pass the official 24-hour check on the candidate and the additional proposed seven-day integrated paper exercise on the same build. Use independent profiles. Record starts, interruptions, failures and verifier outputs. The integrated exercise is a project proposal for this redesign, separate from the official verifier.
- [ ] **Rehearse containment.** Turn features off during work. Verify unlinked tasks and protection still work. Reconcile outstanding calls, restore and re-enable in Directed mode on an isolated copy. Retain history and protected counters.
- [ ] **Decide.** Record pass or hold for the tested scope, unresolved lower-severity issues with owners and review dates, last known-good revision, first recovery action and escalation owner. A pass supports a release recommendation. Follow the [release guide](../RELEASING.md) for publication authority. Neither publication nor broader autonomy is automatic.

## Qualification matrix

Run against a locked build with a new and an upgraded profile. Use separate SQLite files, keys, market data, results, workspace, custom strategies and bot memory. Compare enabled and disabled operation. Record affected task IDs, snapshots, receipts and resource deltas in a sanitized evidence bundle outside the checkout.

### Data, bots and integrations

- **Replay and parity.** Reproduce all six shipped series using [wheel parity](../../scripts/verify_release_parity.py). Inspect the 72 gap intervals observed at audit time across markets and timeframes. Several intervals can describe the same market outage. Classify gaps and enforce the declared policy. Add matched fixtures for long, short, multi-market, stop and target in one bar, partial fills, slippage, funding and final exits. Compare vectorized, per-bar, sandbox and paper replay signals on the same closed bars.
- **Bot Factory and integrations.** Test grid, DCA, follower and AI replay with fake providers. Distinguish configuration revisions, execution environment, replay data, funding and omitted approvals. Verify process stop and resume, duplicate fills, FTS rebuild and per-bot isolation. Exercise notification retries, disabled destinations, offline webhooks, stale provider configuration and reconnects with local transports only.

### Storage and operator controls

1. **Backup and restore.** Re-run [recovery](../../scripts/release_recovery.py) from v0.6.0 and v0.7.0 and add an immediately prior supported build. Cover main and lab databases, sidecars, custom source, keys, bot memory, workspace, external market data and result artifacts. Verify consistent snapshots, integrity checks, receipt identity and retained prior recovery point after low disk, a failed remote write, interrupted transfer and concurrent process start.
2. **Runtime recovery.** Kill an isolated worker before and after each durable write, interrupt a migration and restart twice. Verify that scheduler ownership, pending approvals, unresolved fills, protective state and usage receipts survive. Confirm foreground health reports degraded dependencies honestly. Verify shutdown of one profile does not affect another.
3. **Operator boundary.** Re-run the existing protected API, websocket, CLI, agent, sandbox, credential-redaction and packaged-access suites. Confirm control operations require the expected authority, readbacks reveal no secrets, and rejected actions leave state unchanged. Include disconnected local providers, expired approvals, stale tabs and simultaneous operator edits.
4. **Execution and incident handling.** Replay partial, duplicate, unknown and late execution results against recording fakes. Test reconciliation mismatch, missing prices, stale balances, kill switches, account routing, live netting, shared-pool reservations and emergency closures. Verify that a request never becomes a claimed fill or flat position without evidence. Preserve Propr isolation, hidden-feature behaviour and separate account identities.
5. **Recovery runbook.** Document stop order, evidence preservation, verified restore, post-restore reconciliation and restart criteria. A failed remote backup cannot displace the previous valid recovery point. Prevent both original and restored workers from writing concurrently. Never replay an unresolved request to discover whether it succeeded.

**Exit.** The recovery owner restores a disposable profile using only the runbook and independently verifies every class of data. No pending action, sealed-history record or protection disappears.

### Full interface coverage

- **Route coverage.** Map all current page files (41 at audit time), parameterized links, redirect targets and packaged fallbacks. Exercise dashboard, Data, Creator, backtest, Forge, strategy detail, all desks, calendar, Risk, Bot Factory, Agents, Brain, task history, Integrations, Operations, Diagnostics, settings, profile and conditional Propr views. Use both a new and upgraded paper profile. Verify direct load, internal navigation, refresh, history, malformed ID, empty state, stale read and backend outage.
- **Operator interactions.** Verify keyboard-only use, readable errors, focus on dialogs, long strategy names, mobile widths, side-by-side windows and reduced motion. Confirm a slow response cannot overwrite a newer selection, draft or reviewed action. An unknown account, mode, stale limit or lost response must never look like success. Reconnect without replaying mutations.
- **Reliability under load.** Reproduce the two first-pass UI timeouts with controlled latency and profiling. Replace timing assumptions with readiness assertions where appropriate. Keep meaningful time bounds, single-flight assertions and visible loading states. Avoid globally increasing timeouts.

**Exit.** Full frontend tests, Svelte checks, built-asset verification and both Playwright projects pass on the same revision. The QA record shows at least one direct-load result for every supported route family, including gated and unavailable states.

### Research features included in the release

| Scope | Exercise on the release candidate |
| --- | --- |
| Baseline | Replay repaired defects, incomplete evidence, budget holds, restart and disabled features |
| Directed | Close a negative mission, block missing data, race the last reservation, cut the worker mid-call and collect a late receipt. Verify no legacy task becomes mission-owned |
| Review | Challenge a misleading winner and accept a valid null. Verify blind first review, direct tool denials, bounded retries and unchanged protected counters |
| Memory and portfolio | Rebuild the permitted index, withdraw a source and suppress stale citations. Recompute a proposal and prove the book, strategy stages and risk settings are unchanged |
| Coordination | Shadow replay, Assisted approval, isolated Autonomous with fakes, explicit expiry and stop, scheduler cutover and reversal, day and week rollovers, provider outage, silent idle periods and no duplicate starts |

Every included phase must pass its chapter’s negative, degraded, upgrade and rollback cases. For omitted capabilities, demonstrate the disabled boundary on a fresh profile and after upgrade. Exercise an autonomous policy only on an explicitly configured disposable profile during qualification.

## Candidate checks and sustained operation

1. Build the wheel and packaged frontend from the same clean commit and lockfiles. Verify the commit-bound CI and full Windows results required by the release guide at the appropriate publication step. Verify version alignment, resources, packaged path handling and runtime dependency checks. Use the [release guide](../RELEASING.md) and [CI definitions](../../.github/workflows/ci.yml). Run the complete backend suite and serial lane, any new regression tests, Ruff, formatting ratchets, import graph, UI checks, Playwright and platform-specific Windows and macOS launchers. Record skip reasons and tested architectures.
2. Run the supported 24-hour release soak on that SHA. Use the [official launcher and verifier](../RELEASING.md#uninterrupted-stability-check) without altering their duration or outputs. It covers simulation, history queries and SQLite restores. Its scope is narrower than full application operation.
3. Run a separate **seven-day integrated paper pilot** on an isolated, always-on test host. Use fixture or replayed market streams, recording fakes for providers and venues, and a disposable monitoring destination. Exercise real scheduling, storage, recovery and UI read paths. The control-plane-only browser backend cannot provide this evidence. The official soak and the pilot may run on separate hosts against the same frozen build.
4. Record revision, profile layout, settings digest, event IDs, approved test clock, environment, fixture versions, counter baselines and recovery procedure. Sample process and queue metrics at least once a minute. Keep structured incident notes and daily summaries without secrets. Establish latency and resource budgets from a quiet and representative loaded baseline on the chosen host before starting the qualifying run.

### Proposed pilot schedule

| Day | Exercise | Proof |
| --- | --- | --- |
| 1 | Start from an empty profile, acquire offline data, register and replay fixture strategies | Reproducible inputs, valid IDs, measured load baseline and reconciled ledger |
| 2 | Run concurrent research, scheduled jobs, bot replays and repeated reads | No duplicate jobs, missing receipts, leaked tasks or starvation of protected work |
| 3 | Interrupt feeds, withhold a dependent stream and reconnect clients | Unknown evidence is surfaced, stale work held and clean recovery verified |
| 4 | Inject provider timeouts, unknown pricing, UTC rollover, quota failures and interrupted callbacks | No duplicate spend or action and no uncontrolled retry growth |
| 5 | Restart workers at claim, effect and settlement boundaries. Rehearse disk pressure and restore | No lost state, intact protected history, correct ownership and valid last recovery point |
| 6 | Replay fake partial fills, stale wallet reads, drawdown, kill switch and approval conflicts | No unauthorized addition, second close or false flat status. Confirm protective paths remain available |
| 7 | Run mixed workload, drain queues, reconcile every receipt and rebuild reports | No unexplained differences, growing backlog or outstanding high-severity incident |

**Unattended research demonstration.** On the same seven-day paper schedule, start with the permitted research scope and no typed investigation. Replay a persistent gap, a data outage, excessive overlap and a setting with a measurable tradeoff. Trace each action to its evidence, review and cost. Verify one eligible candidate reaches its actual paper decision, a failed candidate stays out, and removing two apparent duplicates together gets challenged. Check that settings and retirement recommendations leave operational state unchanged. Use separate mature fixtures and recording fakes for existing probation permissions. Never shorten evidence windows to fit the week. The [weekly report](phase-4-coordination.md#b5-integrate-agents-and-brain) must distinguish expected gains from observed ones and call out unresolved outcomes. Fakes establish workflow behaviour. Assess model judgment separately under S6.

**Pilot acceptance.** Zero lost or duplicate effects, unapproved transitions, unexplained accounting differences or protected-test changes. Every injected failure has a visible state, correct containment and verified resolution. Include scheduled versus completed jobs, missed scans, blocked queue age, restart count, RSS, CPU, SQLite busy time, WAL and disk growth, API p50/p95/p99 and browser error counts. Report by workload and evaluate against the predeclared host budgets. For suspected leaks, repeat an equivalent workload after draining and compare retained resources. A process staying alive is insufficient.

### Stop and recovery rules

Stop the affected pilot lane on an unexplained balance, position, evidence, permission or budget mismatch. Preserve receipts and the failure timeline before cleanup. Keep the production profile untouched. Reconcile outstanding simulated requests before any retry. Restore only to a new disposable location and verify it cannot run concurrently with the original writer. Preserve the failed run, apply the fix, rerun the relevant fault matrix and restart the qualifying period on the corrected build. Never splice evidence from separate candidates.

## Containment and rollback

1. **Observe.** Expose queue age, blocked reason, outstanding and unknown spend, overdue leases, suppressed duplicates, stale findings, review backlog, delivery failures and routing fallbacks in diagnostics. Use IDs for correlation. Do not log raw prompt content, secrets or sealed evidence.
2. **Contain.** Disable autonomous starts first, then mission dispatch and new paid calls. Keep reconciliation, audit reads and protective trading services running. Mark queued mission tasks ineligible at claim and resume. Record any in-flight side effects and verify completion before retrying.
3. **Restore behaviour.** Return scheduling ownership to the previous saved configuration only after reconciling accepted tasks and creation capacity. Disable new context injection, routing and UI independently. Preserve mission history and legacy links. Never recreate tasks from titles or erase trial histories.
4. **Recover storage.** Prefer an additive forward fix. Before a binary downgrade, verify the old worker cannot claim unfamiliar tasks, stop affected workers and follow the [profile backup and rollback procedure](../UPGRADE.md). Restore a consistent profile only when necessary. Preserve newer evidence and protected-test usage. Rehearse on an isolated copy first.
5. **Re-enable.** Compare task IDs, reservations, usage totals, strategy links, workflow receipts and pending decisions. Resume in Directed mode with an explicit operator choice. Do not automatically replay missed autonomous work.
