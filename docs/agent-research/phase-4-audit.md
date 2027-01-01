# Phase 4 independent audit

**30 December 2026 UTC · Forven 1.0.0 · Hold unattended use**

[Coordination plan](phase-4-coordination.md) · [Pilot](phase-4-pilot.md) · [Reproductions and timings](phase-4-audit/README.md) · [Release requirements](release-readiness.md#release-gate-r)

**The first repair is reliable revocation.** On a 15-strategy paper fixture, Stop returned HTTP 423 while selection held the SQLite writer. The check admitted one mission. Separately, a simulated disagreement between receipt records rolled back a stop during recovery. Both left the grant Autonomous. Neither case involved an acknowledged stop being ignored, a real order or a paid request.

Keep the pilot off outside supervised disposable rehearsals. During a rehearsal, verify the saved mode and outstanding work after a stop. If Stop fails, interrupt the separate foreground research runner, leave it off, preserve receipts and retry revocation once the writer is free. A process exit alone leaves the saved grant intact. Keep independent validation, legacy schedules and risk controls under their existing owners.

## Scope and confidence

Four independent reviewers examined accounting, dispatch, paper evidence and reporting. The coordinating review traced the queue and interface, replayed the findings in fresh isolated copies and checked the operator routes. The target was the uncommitted working tree based on `36fdd09d56553c7ec1b1ce146f2b28e1b47c7ae7`. Checking out that commit alone omits this pilot. All [175 selected source, test and configuration files](phase-4-audit/source.sha256) matched the original copy at verification.

| Evidence | Result |
| --- | --- |
| Existing checks | 411 selected backend tests and 196 frontend tests passed. Svelte reported zero errors and warnings. The inventory matched 22 workflows. |
| Additional checks | 21 backend cases including fault injections and controls, four timing exercises and three Svelte component probes. The [replay instructions](phase-4-audit/README.md) distinguish symptom assertions from timings. |
| Boundaries | Synthetic data, paper fixtures, controlled clocks, recording adapters and local SQLite. No operational profile, external model, trading venue or protected evaluation. No application code changed. |

The existing tests cover versioned acceptance, ordinary stops, restart, outbox deduplication, disabled workers and receipt checks. The clean interruption control released its reservation. The review found no duplicated trade, actual charge or new trading authority. We did not repeat the full application suite, browser builds, human walkthrough, real provider qualification or sustained release exercises. Source observations and timings apply to this snapshot.

## High priority for the pilot

### F01 · B2, B3, B6 · Selection blocks Stop and can time out after saving proposals

[Selection](../../forven/research_missions/research_pilot.py#L253) · [Scan commit](../../forven/research_missions/portfolio.py#L341) · [Timed reproduction](phase-4-audit/volume.py#L47)

The scan saves its results before selection starts a second transaction. Selection takes an immediate writer lock, then passes an empty cache to each paper verification. A 15-member Autonomous check measured the same two weeks six times each. Stop waited 1.01 seconds and returned 423. The check finished in 5.44 seconds with one active mission. The operator panel also [disables Stop during an ordinary report refresh](../../frontend/src/lib/components/agents/missions/ResearchCoordination.svelte#L31), as the [component probe](phase-4-audit/policy.fragment.ts) shows.

On a fresh 30-member Assisted book, the check returned 408 and said no partial report was saved. The database held 235 proposals and zero decisions. The timeout also occurred without concurrent Stop. Ordinary two-week scans succeeded on both books. [Recorded measurements](phase-4-audit/README.md#recorded-measurements) include the control runs.

**Acceptance.** Measure each distinct window once per consistent read snapshot. Keep the admission writer short, rechecking the grant, original revisions and evidence before committing. Allow revocation while reports load. On a 15-, 30- and 64-member book, race Stop against selection and verify a committed stop prevents subsequent admission. Report committed scans separately from failed selection. Retry must reuse saved records.

### F02 · B3, B4, B6 · A disputed reservation can undo revocation

[Policy transaction](../../forven/research_missions/research_pilot.py#L203) · [Lease cleanup](../../forven/research_missions/mandates.py#L164) · [Receipt release](../../forven/research_missions/ledger.py#L92) · [API reproduction](phase-4-audit/policy.py#L55) · [Clean control](phase-4-audit/runner.py#L76)

We interrupted the worker after reserving and before sending. For the damaged case we independently marked the profile receipt held, leaving the mission receipt reserved. After lease expiry, Stop attempted to release it. The disagreement raised an uncaught `Blocked` exception. The transaction rolled back the stop itself. Readback still showed Autonomous v1. With matching journals, the same interruption ended in Stopped and released the unsent reservation.

**Acceptance.** Commit revocation even if cleanup fails. Keep disputed effects visible and their capacity unavailable until reconciled. Stop unrelated delegated work independently. Repeat both variants through the API, reopen the database and verify no fresh claims, sends or publication under the old grant.

### F03 · B2, B6 · A superseded runner can still authorize work

[Runner](../../forven/research_missions/research_runner.py#L43) · [Check](../../forven/research_missions/research_pilot.py#L253) · [Reproduction](phase-4-audit/runner.py#L23)

Runner A paused after saving its scheduling token. Six simulated minutes later B acquired the next slot and admitted a paper check. A resumed and admitted the synthetic comparison before discovering it had lost ownership. A returned failed. The dashboard retained B's successful result. Both grant slots were consumed and one comparison remained queued. These were two different missions within the grant ceiling.

**Acceptance.** Verify the current runner token inside each writer that can save a scheduled observation, record a decision, debit capacity or claim work. An obsolete runner must leave no new effects. Preserve deliberate manual checks and allow reconciliation of already committed effects.

### F04 · B2, B6 · A transient outage can permanently strand a frozen week

[Observation errors](../../forven/research_missions/portfolio.py#L95) · [Settlement](../../forven/research_missions/mandates.py#L145) · [Actions](../../forven/research_missions/portfolio.py#L464) · [Reproduction](phase-4-audit/paper.py#L32)

One injected SQLite read failure at the day-eight observation became a stale-evidence block. The decision moved to held, the mission exposed no actions and another check after service recovery produced no outcome. The [repeat rule](../../forven/research_missions/portfolio.py#L208) can then suppress the issue until 14 days after its mission deadline.

**Acceptance.** Distinguish unavailable infrastructure from revised evidence. Permit bounded retries of the identical frozen week while authorized, with a clear cancel or close path. Never select a later week or spend another experiment to recover from the outage.

### F05 · B2, B5 · Corrected evidence can starve other research

[Candidate query](../../forven/research_missions/research_pilot.py#L176) · [Mandate checks](../../forven/research_missions/mandates.py#L29) · [Slot probe](phase-4-audit/paper.py#L64) · [Selection probe](phase-4-audit/paper.py#L110)

- After a baseline correction on day one, the paper proposal showed stale. The active decision still occupied the only slot on days one, three and seven. The funded synthetic comparison started only on day eight.
- A corrected same-day book had four stale open proposals followed by one valid revision. The query selected only the first four before checking freshness. Two cycles created zero decisions.

**Acceptance.** Recheck active baseline revisions during settlement. On confirmed withdrawal, end the affected assignment and release its slot safely. Preserve temporary outages as retryable. Filter by current observation IDs or advance a bounded cursor beyond invalid rows. The valid fifth proposal must receive a decision once.

## Medium priority for the pilot

### F06 · B2, B3 · Assisted can ask for decisions that cannot succeed

[Offer and admission](../../forven/research_missions/research_pilot.py#L107) · [Deadline check](../../forven/research_missions/mandates.py#L105) · [Token probe](phase-4-audit/policy.py#L16) · [Time probe](phase-4-audit/paper.py#L148)

An Assisted grant of 15 daily tokens offered a 16-token task as actionable. Acceptance put it on hold without a mission. Correcting the grant to 16 produced “No new evidence” because the first decision permanently occupied the source key. Separately, a seven-day grant issued through the API prompted for a full forward week on three successive days. Each acceptance was guaranteed to fail. The UI checks time when saving a grant, but the remaining horizon also shrinks as a grant ages.

**Acceptance.** Check known costs, current capacity and the earliest possible completion before offering or selecting work. Explain the shortfall. Allow a newly authorized attempt after proving no effect occurred. Preserve decline suppression, identical command receipts and one execution per consumed source.

### F07 · B1, B2 · Long waits can age out despite fresh observations

[Pressure history](../../forven/research_missions/shadow_signals.py#L108) · [Freshness check](../../forven/research_missions/shadow_backlog.py#L306) · [Probe](phase-4-audit/queue_delay.py#L76)

The same pair waited at minutes 0, 5, 10, 15 and 20 with healthy service records. Confirmation emitted a signal at minute 5 and subsequent checks updated only the last observation. One original task completed just before minute 25. Selection used the 20-minute-old signal and missed the slot despite a matching observation five minutes earlier. The short-wait control admitted the comparison.

**Acceptance.** Bind the most recent matching confirmation to the original pair, grant and configuration. Preserve it when one slot drains. Recheck freshness at approval. Keep the single-use identity and reject genuine gaps, replacements and outages.

### F08 · B5 · A settings result can look current after its baseline changes

[Stored baseline](../../forven/research_missions/shadow_backlog.py#L201) · [Displayed diff](../../forven/research_missions/research_reports.py#L55) · [Decision card](../../frontend/src/lib/components/agents/missions/ResearchCoordination.svelte#L276) · [Backend](phase-4-audit/queue_delay.py#L93) and [UI probes](phase-4-audit/policy.fragment.ts)

After a completed queue study, changing the daily creation budget from 12 to 1 changed the recorded configuration comparison. The detail still returned `stale=false` because the slot count remained two. Separately, an expanded card continued showing two after an overview refresh. Closing and reopening history showed the current value of three and its warning. The simulation itself remained historical evidence. No setting was applied.

**Acceptance.** Separate validity of a historical calculation from applicability today. Compare the complete saved configuration with the current one. Refresh or invalidate expanded details when the overview refreshes. Show unavailable context explicitly.

### F09 · B5 · Brain and Missions can disagree about completed or cancelled work

[Brain projection](../../forven/api_domains/brain_console.py#L345) · [Mission command](../../forven/research_missions/commands.py#L161) · [Report probes](phase-4-audit/reporting.py)

A settled comparison returned completed with a contradicted hypothesis and a done task. Brain's pending filter still returned it. The generic Brain query expects a legacy cycle or later strategy outcome. Separately, cancelling a queued mission cancelled both task and attempt. The decision remained dispatched, the report counted a pending worker assignment and one active slot, and the reason still said “One comparison queued.” Another mutating cycle corrected it.

**Acceptance.** Use the latest linked research event for Brain lists, filters and detail. Keep execution status distinct from scientific outcome. Reconcile terminal operator commands in the same transaction where safe. Keep genuinely in-flight claims occupied until acknowledged. A read must never trigger work.

### F10 · B3, B5 · Some operator choices and accounting explanations are missing

[Approval controls](../../frontend/src/lib/components/agents/missions/ResearchDecisionCard.svelte#L60) · [Decline service](../../forven/research_missions/research_pilot.py#L231) · [Grant usage](../../forven/research_missions/research_policy.py#L286) · [Worker totals](../../forven/research_missions/research_reports.py#L125)

- Disabling the selected worker removed both buttons. The [same valid decline](phase-4-audit/policy.py#L92) succeeded through the API. Expose acceptance and decline eligibility separately. Continue rejecting revised evidence.
- A [stop before the first claim](phase-4-audit/policy.py#L41) left zero pending and zero settled tokens. A replacement 16-token grant had zero daily tokens remaining. Carrying forward the committed ceiling is intentional. Show the amount, source and reset alongside usage. This does not establish a charge.
- An [injected timeout](phase-4-audit/reporting.py#L79) appeared as one attempt, one hold and zero failed attempts. Separate operational interruptions from scientific negatives and make the failed-attempt definition explicit.

## Blockers for capabilities that remain off

### F11 · B4 · Conflicting usage does not consistently stop further spending

[Settlement and rejection](../../forven/research_missions/research_routes.py#L502) · [Integrity check](../../forven/research_missions/research_routes.py#L167) · [Recording probes](phase-4-audit/planning.py)

1. A simulated rejection released the first request. Later matching positive usage raised an error without persisting a dispute. The fallback could dispatch.
2. Conflicting receipts for 16 and 116 tokens held the research planner. The shared profile still counted 16 micro-USD and allowed another 84 against a 100 micro-USD cap.
3. Moving one token from input to output in the simulated call record preserved the total. The planning check missed the disagreement. A new reservation was possible after midnight.

**Acceptance.** Persist contradictory receipts and hold the affected planning and profile budgets atomically. Compare the exact receipt fields. Reconcile before fallback, replacement grants or resumed spending across UTC boundaries. Test definitive rejections and matching late returns separately. These findings apply to the recording adapter. No money moved.

### F12 · B4 · The planner can ignore Brain's saved model

[Brain precedence](../../forven/brain.py#L3640) · [Planner precedence](../../forven/research_missions/research_routes.py#L213) · [Recording probe](phase-4-audit/planning.py#L94)

With a local Brain selection, a remote global default, both destinations permitted and fallback disabled, Brain resolved locally. Setup and the recorded dispatch selected the remote primary with zero fallbacks. No remote request occurred and the test did not violate a local-only grant.

**Acceptance.** Share the same explicit selection precedence across Brain, preview, reservation and dispatch. Test a missing pinned model, a changed preference, permitted fallback and a local-only grant.

### F13 · B2, B6 · A pre-transfer plan can outlive handback

[Transfer limitations](../../forven/research_missions/creation_owner.py#L1) · [Legacy insertion](../../forven/strategy_creation.py#L2065) · [Reproduction](phase-4-audit/ownership.py#L19)

A legacy Brain plan paused at owner revision 0. The fixture transferred to missions at revision 1 and restored legacy at revision 2. The original planner then queued one task without seeing revision 2. This confirms the documented internal limitation. The test did not produce a duplicate charge or use a public transfer endpoint.

**Acceptance.** Capture ownership before planning and check the same revision inside the insertion writer across scheduler, Brain and CLI. Keep handback internal until that works or all earlier producers are demonstrably quiescent.

## Repair and retest order

1. **Runtime and storage** own F01–F03. Prove durable stop, short admission transactions and current scheduling ownership before unattended testing. Reproduce writer contention, loss of a response, inconsistent journals and two concurrent runners.
2. **Research and operator controls** own F04–F10. Repeat correction, outage, recovery, admission, queue and report probes against fresh and upgraded disposable profiles. Verify the same status in Brain, Missions and Decisions, including stale tabs. Repeat the keyboard and packaged walkthroughs.
3. **Routing and scheduler owners** own F11–F13. Keep paid planning and ownership transfer disabled while testing receipts, model precedence and handback. Require a separate independent recheck before widening the scope.

These repairs cannot qualify the failed reviewer, activate trusted guidance or grant autonomous strategy creation. The current candidate exercise still uses a separate operator idea and directed handoff. Custom authors, competing designs and broader model routing remain outside the implemented pilot. Retain [independent review and activation](phase-2-experiment-review.md#s6-review-proof-and-rollback) and the [locked-build 24-hour and seven-day exercises](release-readiness.md#release-gate-r).
