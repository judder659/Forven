# Phase 0 independent review

**29 December 2026 · Gate D is on hold. Keep Phase 1 off.**

The reviewed build can register a paper strategy without two required checks, repeat a completed agent write after an interruption and attempt a paid call after the configured daily budget is exhausted. Those three findings are sufficient to hold the integrated paper pilot even if every exchange path is excluded.

The execution review also found that an authorized operator repair could request an exposure increase during a halt. A later group-renewal feature accepted conflicting evidence and a stale protected cutoff. **Hold exposure-increasing repair and group renewal on the reviewed builds pending correction.** Keep existing monitoring, protective exits and emergency risk reduction available.

This was an independent review of the combined development work, conducted by Codex with separate reviewers and counterchecks. It is not maintainer sign-off. The only deliverables are audit documentation, checks and local evidence. No application source, project tests, settings, access grants or live profiles were changed by this review. No actual order, paid provider call, outbound notification or protected trial was sent.

[Core findings](findings.md) · [Live engine review](engine-review.md) · [Test record and replay](verification.md) · [Machine-readable results](checks.json) · [Core cases](cases.csv) · [Engine cases](engine-cases.csv)

## What changes the decision

| Priority | Reproduced result | Required proof before reopening |
| --- | --- | --- |
| Paper policy | Ordinary approval wrote a paper event after either Monte Carlo or cost stress was missing or failed. The other five checks passed their controls. | Block all four bad cases at final commit, report the correct reason and retain the good controls. [D01](findings.md#d01-paper-admission) |
| Operator limits | An invalid enabled cutoff became effectively off. A startup helper or unrelated save widened stricter legacy limits. | Reject invalid policy and preserve the tighter saved limit through two startups and unrelated writes. [D02–D03](findings.md#d02-invalid-protected-cutoff) |
| Agent authority | A nested model call escaped an exhausted cap. Brain repeated an append, ran while disabled, and sent a reply to a recording webhook with Discord Off. | Enforce authorization and budget at every dispatch. Recover a committed effect exactly once or hold an uncertain one. [D14–D18](findings.md#d14-paid-work-inside-a-local-agent-task) |
| Evidence and sizing | A substituted series cleared a correlation rejection. Identical dated retries scored different inputs. A changed pool share left the old order size intact. | Bind accepted data and account state through scoring, fresh review, sizing and every retry. [D08–D10](findings.md#d08-evidence-identity-at-review) |
| Returns and permission | Reports showed a measured +$0.94 winner when verified net was −$0.28. A 25% trial confirmation could register changed 75% terms. | Reconcile measured returns and bind consent, current policy, account and receipts at commit. [D11–D13](findings.md#d11-confirmation-and-policy-changes) |
| Orders and reconciliation | A four-unit non-reduce adjustment reached the recording signer under halt. Stale reconciliation could erase an unresolved exit claim. | Deny new exposure during holds, serialize competing writes and settle against the original account and verified fill. Preserve reductions. [D04–D07](findings.md#d04-exposure-during-a-halt) |
| Later engine review | A review could renew both grants after a cutoff change or operator Stop. The import cycle rose from 179 to 182 against a ceiling of 180. | Revalidate both reports and current controls in the renewal transaction. Restore the existing architecture bound. [E01–E05](engine-review.md) |

**Correction to the prior implementation assessment.** The seven paper checks appear as enforced in the policy display. Only five behaved as required under the shipped defaults in these controls. Explicitly requiring all the tests did block the two omitted checks. The ordinary approval step was still necessary. Nothing here authorizes changing stored policy, spending another protected trial or retroactively promoting or demoting a strategy.

## What held up

- All 64 original failing selectors passed, expanding to 66 cases. The 157 short-review checks passed. The original synthetic observations, portfolio bounds and generated defaults matched the implementation evidence.
- On the first reviewed export, two full backend runs each passed 15,532 tests with four explained skips and one failure. Two different archive tests hit the same status-read race. The transfer outcomes were recovered and verified. The later full engine-review run passed 15,546 tests with four skips and one import-cycle failure. [D20](findings.md#d20-archive-status-race)
- The first and later frontend builds passed 1,613 and 1,617 unit tests respectively. Both passed 87 packaged and 86 development browser tests. The new page probes still found gaps in navigation, loading, access errors and comparison.
- The installed-wheel checks, access denials, engine comparisons, historical upgrades, rollbacks and short simulations passed on the builds identified in the [verification record](verification.md). The startup harness reported missing scheduler and worker heartbeats. Sustained operation was not qualified.
- The approved hard ceilings remained 20% drawdown and 6% daily loss on mainnet, and 25% and 8% on testnet. Confidence enforcement and automatic demotion still default off. The family budget remains five per cutoff. The operator deferred changes to those defaults.

**How to read the added tests.** On the reviewed exports, 92 of 174 independent core cases failed their proposed safety or correctness expectations. The separate live-engine sample had 26 failures in 38 cases. These include multiple variants of the same issue, deliberately inconsistent old records and proposed stricter behavior. They are not counts of production incidents or regressions introduced by Phase 0. Of the 174 core cases, 163 also ran on the prior implementation archive with identical outcomes. The [case register](cases.csv) marks unrun comparisons explicitly. All 194 independent Python outcomes matched again after the later data changes.

## Repair order

1. **Containment and decisions.** The maintainer and policy owner should select a single reviewable source inventory. Preserve current receipts, configuration and protection. Keep mission scheduling off. Any excluded path must be demonstrably inaccessible in the pilot. The existing authority for exchange work was narrow. Additional changes to that package need explicit scope.
2. **Execution and policy.** Execution owns D03–D07, D09 and E02. Validation owns D01–D02, D11–D12 and E01. Put failing tests around the actual final writes and sends first, then repair them. Rehearse lost replies, account changes, overlapping workers, disabled controls and ordinary approvals with fakes. Do not spend a holdout to manufacture evidence.
3. **Agent runtime.** In parallel, runtime owns D14–D18. Start with paid tool calls, recovery after a confirmed write, stale claims and disabled workers. Check both workers, scheduler and operator callbacks against the same durable records.
4. **Evidence and operators.** Data, reporting and interface owners address D08, D10, D13, D19–D20 and E03–E05. Reproduce the same results at a fixed pin, separate modeled from verified performance, retain user consent only while terms match, and make status reads reliable through replacement.
5. **Requalification.** Move accepted cases into the normal suites. Document any alternate design with equivalent controls. Rerun both complete test lanes, the independent probes, packaged and development journeys, installation, access denial, recovery and drift checks on the same export. Obtain maintainer review of remaining exclusions and the combined change before D can open. Gate R remains separate.

## Disposition against the original audit

| Original items | Independent disposition |
| --- | --- |
| F01–F03, F13 | Keep open for evidence identity, partial inventory, pinned data and final sizing. The original missing-peer and sparse-data examples stayed fixed. |
| F04–F05, F10, F12, F16 | Decisions retained. Keep enforcement, legacy settings, invalid-cutoff handling, migration and display follow-ups open. |
| F06, F09 | Ordinary net examples stayed fixed. Shared-wallet cost attribution and first-trial explanations remain open. |
| F07 | Distinct ideas and identified retries passed. Extend the same protection to scheduled work and tool effects. |
| F08 | The direct cap path passed. Nested paid work and uncertain effects remain open. |
| F11 | Exact local exports and patches were verified. The base commit alone cannot reproduce this working tree. No release revision was designated. |
| F14 | Hold overlapping exits, mismatched-account settlement and exposure-increasing repair until corrected or proven isolated. |
| F15 | Clock-based retention and recovery controls passed. Separate replay causality findings remain. |
| F17 | Resolve the archive read race and the later import-cycle failure without weakening either guard. |

**Scope and effort.** The original plan allowed three to five engineer-weeks. The [implementation record](../implementation/README.md#development-decision) reports roughly 2 hours 45 minutes of assisted work. This independent pass took about an hour with concurrent reviewers. Those elapsed times cannot establish human effort or qualification. The two broad source revisions and later focused checks are separated in the [verification record](verification.md#reviewed-sources).

**Recovery starts with stopping new submissions in the affected lane and preserving the original evidence.** Keep position monitoring and emergency exits available. Reconcile any ambiguous effects before resuming older writers. Use a consistent matching snapshot in a separate location for rollback. No production rollback was performed.

[Phase 0 plan](../../../phase-0-implementation-plan.md#development-gate-d) · [Original audit](../README.md) · [Earlier implementation evidence](../implementation/README.md) · [Release gate](../../../agent-research/release-readiness.md#release-gate-r)
