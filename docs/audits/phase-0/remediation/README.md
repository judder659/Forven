# Phase 0 remediation

**29 December 2026 · Paper development · Hold Phase 1 for maintainer review**

The [independent review](../independent-review/README.md) raised 20 findings and five live-engine issues. This pass repairs them in the combined working tree. The candidate is `78d17f04304d1437`. Its [source manifest](manifest.sha256) identifies the tested bytes. The base commit alone omits required files.

[Verification and replay](verification.md) · [Result register](cases.csv) · [Original failures](original-failures.csv) · [Checks](checks.json) · [Evidence checksums](evidence.sha256) · [Changed test files](test-files.csv) · [Changes since the start of remediation](delta.csv) · [Development gate](../../../phase-0-implementation-plan.md#development-gate-d)

## Verification at a glance

The regular suites passed 16,278 backend cases with four documented skips, 1,658 frontend cases and 177 browser cases across both builds. All 64 original selectors and 214 current review checks passed. The final UI change followed the full backend run. All 456 checks in Python test files that reference the frontend passed again on the final export. The [verification record](verification.md) distinguishes the two source inventories and explains the four historical assertions still failing.

## Review this first

- The integration uses synthetic wallets, candles, fills, provider responses, workspaces and disposable profiles. No operator profile was migrated. No real order, external notification, paid request or protected trial was sent. Nothing here starts a service, enables a mission or authorizes live trading.
- Review the [four superseded assertions](verification.md#original-and-current-contracts) explicitly. Three earlier calls omit the reviewed trial terms and evidence version, including the 75% display case. The fourth assumes three failed status reads end an archive operation. The [replay patch](contracts.patch) is applied only to disposable copies. The original review inputs remain unchanged.
- The [combined inventory](inclusion.csv) includes existing and concurrent changes, particularly receipt synchronization, account reporting, the dashboard and trading desk. Inclusion is evidence of what ran together. It does not assign authorship or approve deployment of those changes. A maintainer needs to select and review the revision to carry forward.
- For an interrupted order, keep monitoring and protection running. Preserve the original wallet, ledger, claims, order history and backups. Read [close recovery](../../../EXECUTION_UPGRADE.md#unconfirmed-maker-closes) before changing any execution owner.

## Decisions preserved

| Control | Development behavior | Evidence |
| --- | --- | --- |
| Drawdown and daily loss | Hard maxima of 20% and 6% on mainnet and 25% and 8% on testnet. A tighter valid saved limit still applies. | [Network profiles](../../../../tests/test_risk_network_profiles.py) and [startup and saves](../../../../tests/test_policy_settings_preservation.py) |
| Paper admission | Walk-forward, parameter jitter, Monte Carlo, cost stress, edge, peer correlation and losing-side checks are enforced by default. Explicit supported overrides and manual strict mode remain available. | [Policy and final approval](../../../../tests/test_paper_admission_requirements.py) |
| Confidence and automatic demotion | Policy changes deferred. Both switches default off. Explicit settings remain effective. | [Read order](../../../../tests/test_policy_settings_preservation.py) and [enabled lifecycle](../../../../tests/test_probation_journey.py) |
| Protected allowance | Policy change deferred. Default remains five per family and cutoff. Existing limits and prior usage remain authoritative. Invalid enabled configurations hold. | [Invalid policy](../../../../tests/test_holdout_configuration.py) and [reservation race](../../../../tests/test_pool_evidence.py) |
| Exchange scope | Existing authorization covered testnet maxima and close reconciliation. The operator also authorized narrow D04, D07 and D09 changes for halt checks, ambiguous retries and final sizing. | The [delta](delta.csv) from this pass includes only [entry guard](../../../../forven/exchange/entry_guard.py), [adapter](../../../../forven/exchange/hyperliquid.py) and [risk](../../../../forven/exchange/risk.py) inside the exchange package. |

## Repairs and acceptance tests

The [initial repair index](../implementation/README.md#repair-and-evidence-index) links F01–F17 to the original tickets. The [previous failure analysis](../implementation/failures.csv) explains their dispositions. The [current register](original-failures.csv) retains each original selector and its expanded cases. The tables below cover the additional issues. Unless a row says otherwise, the evidence links are permanent project tests.

### Admission, evidence and accounting

| Review | What changed | Verification |
| --- | --- | --- |
| D01 | Workflow creation, grade status, private replay and the paper commit use the effective requirements. Missing or malformed evidence holds the decision. An observed failure has its own disposition. A policy change during approval invalidates the earlier grade. | [Paper door](../../../../tests/test_paper_admission_requirements.py), [measured grades](../../../../tests/test_gate_measurement_integrity.py) |
| D02 | Invalid dates fail before save. Unreadable saved cutoffs hold private replay and admission. Deleting or disabling the policy cannot clear an existing configuration hold. After a saved repair, a paper recheck binds the displayed UTC cutoff and the saved holdout policy through pickup, automatic retry and publication. A change or quarterly roll requires fresh confirmation. Ordinary defaults and explicitly disabled policies remain distinct. | [Cutoff checks](../../../../tests/test_holdout_configuration.py), [private worker](../../../../tests/test_private_replay_provenance.py), [paper retry](../../../../tests/test_paper_retry.py), [queue display](../../../../frontend/src/tests/paperRevalidationQueue.test.ts) |
| D03, D19 | Resolve legacy units before defaults and preserve missing keys until migration. Unrelated reads, saves and repeated startup cannot widen a tighter limit or silently change confidence enforcement. | [Raw settings through two starts](../../../../tests/test_policy_settings_preservation.py) |
| D08 | The result writer binds the scored inputs, configuration and output ledgers. A fresh review cannot legitimize substituted equity or trades. Cache reuse and permission checks compare the accepted identity again. | [Writer and swapped series](../../../../tests/test_scored_artifacts.py), [private cache](../../../../tests/test_private_replay_provenance.py) |
| D10 | Exclude incomplete candles and later backfill at a fixed decision time. Preserve correction history and identity for the primary and minute series. A changed retry holds for review. Private replay can read stable source history without writing next to it. | [Pinned inputs](../../../../tests/test_pinned_research_inputs.py), [data journey](../../../../tests/test_data_journey.py), [read-only history](../../../../tests/test_private_replay_provenance.py) |
| D11 | First-live shared trials require the original displayed terms and evidence version. A changed offer, strategy, account, paper minimum or policy requires fresh confirmation before the transaction can succeed. | [Admission](../../../../tests/test_trial_admission.py), [operator view](../../../../frontend/src/tests/probationPanel.test.ts) |
| D12 | The paper sample must match the execution contract. Pending permission is tied to reviewed evidence. Settlement checks the actual order, cycle, fill, account and measured cost evidence. Corrections or ambiguous historical records require review. | [Trial authority](../../../../tests/test_trial_admission.py), [paper journey](../../../../tests/test_probation_journey.py) |
| D13 | Reports use measured net, keep original fields for inspection, and exclude unknown outcomes from wins and averages. Readiness follows executable tier and stop evidence. A recurring alert can reopen after automatic resolution. A demotion or conflicting receipt invalidates stale guidance. | [Shared-position reporting](../../../../tests/test_shared_position_reporting.py), [close notifications](../../../../tests/test_live_close_notification.py), [strategy detail](../../../../frontend/src/tests/strategyDetailRoute.test.ts), [trade history](../../../../frontend/e2e/workflows.spec.ts) |

A synthetic close illustrates the return basis. The original model recorded a positive $0.94. Verified costs produced a loss of $0.28. That is −0.56% of $50 entry margin in strategy detail and −0.28% of $100 entry notional in trade history. The measured fee was $0.08, or 0.160% of margin. With a missing fee the verified net is unavailable. A recorded zero remains a measurement.

### Orders, ownership and sizing

| Review | What changed | Verification |
| --- | --- | --- |
| D04 | Every exposure-increasing leg checks the live halt state again, including a crossing beyond flat and a retry after a rate-limit refusal. A genuine reduction remains available. | [Halt transitions](../../../../tests/test_order_reconciliation_guards.py), [through-zero dispatch](../../../../tests/test_netting_crossing_authority.py) |
| D05 | Stale entry and protection refreshes cannot erase a pending close or resize a settled residual. Settlement creates the partial child and reduces the original lot atomically. Sweep and confirmation keep the original order identity. | [Racing writers](../../../../tests/test_order_reconciliation_guards.py), [recovery](../../../../tests/test_netting_takeover_and_sweep.py) |
| D06 | Bind the original wallet, network, lot and receipt before signing, cleanup and local settlement. A testnet sizing receipt or earlier partial close can establish ownership without a strict mainnet entry. An unowned legacy carry stays held. A valid pending receipt can establish its owner. Emergency reduction stays available even if local attribution must wait. | [Entry wallet](../../../../tests/test_scanner_pool_sizing.py), [residual and emergency attribution](../../../../tests/test_dispatch_integrity.py), [carry upgrade](../../../../tests/test_order_reconciliation_guards.py) |
| D07 | Manual adjustments and carry writes record a durable request before dispatch. A timeout or order number resembling a rate limit leaves the request pending. Only a confirmed refusal can authorize a retry after rechecking the terms. | [Signed effects and restart](../../../../tests/test_order_reconciliation_guards.py), [receipt validation](../../../../tests/test_netting_mismatch_ownership.py) |
| D09 | At reservation, dispatch and retry, compare the current account, routing, positions, reservations, policy and scored peer histories. Unknown coverage cannot justify a bonus. Preserve measured reductions. | [Recording SDK](../../../../tests/test_pool_dispatch_recheck.py), [scanner](../../../../tests/test_scanner_pool_sizing.py) |

In the sizing fixture a $10,000 account, 20% share, 2% allocation, 2× leverage and $100 price give 0.8 units at neutral sizing. Valid empty and opposing books permit 1.0 unit. A measured correlated peer gives 0.666 units after venue rounding. Changes during pricing or before a retry invalidate the earlier decision. On the emergency path, a three-unit residual on a four-million-unit position still needs its own confirmed reduction.

### Agents, recovery and operator access

| Review | What changed | Verification |
| --- | --- | --- |
| D14 | Carry task identity and policy into nested model calls, including optional skill extraction. Reserve and settle paid work against the current cap. A claimed tool waits for its own skill receipt before starting another model turn. Independent jobs remain asynchronous. | [Agent dispatch](../../../../tests/test_agent_dispatch_safety.py), [independent work](../../../../tests/test_quant_skills_extractor.py), [billing guide](../../../agent-research/agent-billing-recovery.md) |
| D15 | Persist tool intents and outcomes across turns. Resume a proven effect once, recheck ownership and permission at the write, and hold an uncertain outcome for review. | [Interrupted tools](../../../../tests/test_agent_dispatch_recovery.py), [worker safety](../../../../tests/test_agent_dispatch_safety.py) |
| D16 | Keep disabled Brain work from dispatching through either worker. Preserve evidence when a pause interrupts an existing claim. | [Enablement and recovery](../../../../tests/test_agent_dispatch_safety.py) |
| D17 | Recheck delivery settings before sending, normalize the worker result, and require the current task and owner when finalizing approval and recording the callback. Stale work cannot dispatch. | [Delivery](../../../../tests/test_agent_dispatch_safety.py), [approval resumption](../../../../tests/test_task_approval_resumption.py) |
| D18 | Keep a stable scheduled occurrence across interruption and stale-owner recovery. Recheck operator mode before dispatch. Preserve a separate intentional later run. | [Schedule ownership](../../../../tests/test_scheduler_claim_ownership.py) |
| D20 | Reopen the status file after a proven replacement, at most six opens. Repeat all file checks. Invalid content, lost records and unsafe replacements fail closed. No transfer or write is repeated. | [Archive races](../../../../tests/test_archive_transfer.py), [boundary replay](contracts.patch) |
| E01 | Compare the accepted and replayed reports against the full contract, window, scored inputs and ledgers. Bind the cutoff in the grant transaction and hold a conflicting member. | [Real writer and replay](../../../../tests/test_live_engine_integrity.py) |
| E02 | Recheck Stop, halts, ownership, position reconciliation, settings and limits at renewal. Roll back the group on drift. | [Account state and commit](../../../../tests/test_live_engine_integrity.py) |
| E03 | Keep retained grants on the group review path. Isolate malformed members and recover a missing notice without repeating a completed replay. | [Recovery and consent](../../../../tests/test_live_engine_integrity.py), [group tests](../../../../tests/test_live_engine_review.py) |
| E04 | Link from live and risk pool views. Preserve the review target while loading and after clearing. Display both report IDs, dates, access errors and refresh state. | [Review and routes](../../../../frontend/src/tests/liveEngineReview.test.ts), [mounted route probes](../independent-review/engine/surfacedelta_routes.test.ts) |
| E05 | Remove the return dependency from scheduler registration, preserve scheduled worker behavior and retain the existing 180-module architecture limit. | [Import graph](../../../../tests/test_finish_db_layering.py), [scheduled replay](../../../../tests/test_live_engine_review.py) |

### Replay during concurrent work

The packaged run caught a missed click when another tab's comparison became visible during the initial request. [Replay controls](../../../../frontend/src/lib/components/portfolio/ReplayPanel.svelte) now wait for that read and keep the current job selected through polling and navigation. A read retry only reads. Opening an explicit report preserves that selection. [Four controlled tests](../../../../frontend/src/tests/portfolioReplayPanel.test.ts) exercise these states. The [shared-pool browser test](../../../../frontend/e2e/pool.spec.ts) checks that the opened report matches the ID returned by the actual submission.

## Development decision

The maintainer owns the decision on [gate D](../../../phase-0-implementation-plan.md#development-gate-d). Review the exact combined revision, current contract replays, exclusions, remaining holds and [recovery procedure](verification.md#recovery-and-scope). If the integrated revision changes, repeat its checks before reusing these results. No existing strategy is reclassified by this review. For previously admitted strategies with incomplete evidence, review the original result before relying on it. Do not spend another protected test to resolve an administrative hold.

Keep the directed-mission pilot off pending sign-off. If approved later, start it only on a separate opt-in paper profile. [Release qualification](../../../agent-research/release-readiness.md) remains separate and includes platform and long-duration checks.
