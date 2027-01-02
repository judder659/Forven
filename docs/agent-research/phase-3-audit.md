# Phase 3 independent audit

**30 December 2026 UTC · Forven 1.0.0 · Decision to hold**

[Phase 3 plan](phase-3-memory-and-discovery.md) · [Original verification](phase-3-verification.md) · [Snapshot replay](phase-3-audit/replay.py) · [Review qualification](phase-2-experiment-review.md#s6-review-proof-and-rollback)

**Keep Phase 3 in disposable paper profiles. Reopen the evidence checks before Phase 4 can use these proposals.** An inconsistent trade size moved measured BTC exposure from 75% to 93.75%. The resulting concentration question passed both weekly checks and became a mission draft. Separately, an old price could fill a missing hour, and a correction could permanently suppress a valid new question. A coordinator using these results could spend a week investigating a recording error or miss a genuine gap.

The separation between a question, a draft and a start worked. No automatic dispatch, change to a portfolio, order or protected evaluation occurred in these exercises. The findings concern the reliability of research evidence and operator decisions. They establish no loss or incident on any installation.

The [remediation record](phase-3-remediation.md) tracks subsequent changes and reruns. This audit and its replay describe the original snapshot.

## Scope and independent checks

Three reviewers worked separately on history and retrieval, scanner measurements and simulations, and proposal persistence and recovery. The coordinating review traced the worker and interface, exercised the draft API, and repeated the reviewers' probes in a fresh profile. All used the same uncommitted source snapshot based on `36fdd09d56553c7ec1b1ce146f2b28e1b47c7ae7`. Checking out that commit alone omits Phase 3. The 109 selected research, agent, scanner and UI source files still matched the snapshot at review time. Concurrent Gauntlet archive and Forge edits were outside the audit.

The audit used isolated Linux homes, generated paper observations, local fixture candles, a controlled clock, disposable SQLite databases, a recording provider and component tests. No live profile, exchange, model endpoint, paid call or held-back evaluation was used. The original full-suite, browser and packaging results remain in the earlier verification record. This audit did not repeat those runs or qualify an independent reviewer.

| Check | Result and scope |
| --- | --- |
| Focused existing tests | 309 backend and 160 frontend passed. Another 33 backend checks covering proposals and archive separation passed on the snapshot. The selections overlap. |
| Additional checks | 28 backend probes completed together, including positive controls and multiple ways to trigger the same issue. One additional Svelte test reproduced the in-flight read problem. |
| Reusable replay | All ten cases in the linked replay reproduced the behavior described below. These are observations of defects. A successful replay does not certify a fix. |
| Static checks | Ruff passed. The operator inventory matched 22 workflows. Whitespace checks passed. |

## High priority before relying on the pilot

### A1 · K4 and K6 · Scanner receipts can misstate coverage and exposure

[Scanner evaluation](../../forven/scanner.py#L10224) · [Fallback receipt](../../forven/execution_observations.py#L70) · [Paper marks](../../forven/research_missions/paper_records.py#L215)

The scanner knows the simulation flag and the source candle time. Quiet evaluations omit those fields. The fallback execution record also loses forced-test provenance. The paper adapter accepts an untagged print and assigns it to an interval using the recording time.

We removed the 02 UTC print, which blocked a proposal. We then passed a candle that had closed at 01 UTC through the scanner's evaluation writer and recorded it at 02:15. It restored eligibility and changed that hour's ETH share from the fixture's usual 25% to 50%. The simulated variant also restored the proposal. A separate forced execution changed the evidence digest and made a regime comparison unavailable.

**Acceptance.** Persist source time, price origin, lane and test status on every path, including quiet evaluations and fallback records. Count distinct, sufficiently fresh source observations. Omit known simulations before hashing. An unverifiable old print must leave a stated gap. Test the producer and reader together with late, duplicated, forced and normal inputs.

### A2 · K4 and K5 · Inconsistent fills create actionable questions

[Paper close reader](../../forven/research_missions/paper_records.py#L280) · [Shared checks](../../forven/execution_results.py#L88) · [Kernel sizing](../../forven/scanner.py#L7467)

Changing ETH trade size from 0.25 to 0.05 while recorded sizing still said 0.25 created new BTC and long concentration questions with no limitation. The BTC question could be drafted. In a separate check with kernel cost calculations, changing ETH short exits to 200 against entries of 100 left the entire report unchanged. A negative fee paired with an offsetting gross adjustment also passed. The reader checks internal dollar totals but omits exit prices and does not reconcile recorded units with the fill.

**Acceptance.** Bind the relevant entry, exit, sizing, cost and funding fields to the evidence revision. Reconcile units and economics to the recorded execution model using its rounding rules. Unsupported, inconsistent or incomplete economics must withhold the affected measurements and prevent conversion. Update the metric version and retest old proposals when calculation rules change.

### A3 · K4 and K5 · Some unsettled paper receipts miss risk review

[Receipt handling](../../forven/research_missions/paper_records.py#L320) · [Risk routing](../../forven/research_missions/paper_observation.py#L143)

An open incumbent with a pending close recorded before cutoff produced only a data coverage warning. The early return skips the pending flag. In a challenger-only fixture a pending close or a scanner halt left three eligible questions and no risk warning. The incident loop considers incumbents only. This finding concerns the research report. Actual execution controls remained separate.

**Acceptance.** Check evidence of incidents known by the cutoff before filtering incomplete trades. Surface in-scope incidents across both paper lanes. Withhold affected research and point to the existing risk controls. Prove that a later incident cannot rewrite an earlier clean week.

### A4 · K4 through K6 · UTC conversion can miss a departure

[Historical membership](../../forven/research_missions/paper_records.py#L140) · [Current check](../../forven/research_missions/paper_records.py#L120) · [Draft and start](../../forven/research_missions/portfolio.py#L373)

With the decision at 1 November 00:00 UTC, a departure dated `2026-10-31T20:00:00-04:00` occurred at the decision. A second fixture dated `2026-11-01T02:00:00+04:00` occurred two hours before it. Each independently allowed the obsolete draft and its separate start. SQL excluded the raw date before the timestamp parser could normalize it. Native writers normally use UTC. Valid offset-bearing records expose the mismatch.

**Acceptance.** Normalize timestamps at storage or retrieve a conservative range and apply exact UTC bounds and ordering. Exercise admission, departure and revalidation on both sides of midnight. Apply the same time convention to marks and fills. Stale conversions and starts must leave no new mission or start event.

### A5 · K1 through K3 · Current source restrictions and chronology disagree across readers

[Registered references](../../forven/research_missions/references.py#L47) · [Contract fallback](../../forven/research_contract.py#L239) · [Historical reader](../../forven/research_missions/historical.py#L54)

A registered study using two paper sources disappeared from search and detail when allowed sources were limited to `["book"]`. Malformed stored values of `"book"`, `null` and `{}` each restored the study through a permissive default. Separately, a local comparison whose source creation and cache dates were in 2999 completed, saved and returned HTTP 200 on the 2026 fixture clock. These were private operator reads. The sources carried no authority to guide agents.

**Acceptance.** Share strict validation across the source readers. Distinguish an absent setting with a documented default from an invalid explicit setting. Require verifiable source and cache dates within the authorized time window at declaration and reuse. Verify consistent exclusion across preview, save, search, detail, comparison and prior evidence.

## Recovery and history defects

| ID | Reproduction and impact | Required regression |
| --- | --- | --- |
| A6 · High · K5 | A completed follow-up said the issue persisted. Correcting one follow-up price hid the outcome, but [proposal creation](../../forven/research_missions/portfolio.py#L189) continued trusting the original decision. Two subsequent scans after the waiting period each found an eligible pair and returned only stale drafted version 2. | Use the same [outcome verification](../../forven/research_missions/portfolio.py#L443) for suppression and display. After two fresh weeks, permit one new version if the old evidence is invalid. Preserve the original decision and links. Do not treat a temporary read failure as proof of invalidation. |
| A7 · Medium · K5 | After an earlier week was corrected, [checking just the latest week](../../forven/research_missions/portfolio.py#L318) returned 404 and discarded a valid current report. | Save the verified current week and explain why it cannot be paired. Require a new check of the previous week before proposing. |
| A8 · Medium · K6 | During a 2.6-second verification, simultaneous identical confirmations returned 200 and 500. The [decision writer](../../forven/research_missions/portfolio.py#L360) waits two seconds. An exact retry returned the original mission and only one existed. | Keep the idempotency guarantee. Bound the write section and report contention as a controlled retryable response. Check the latest receipt before asking for a new decision. |
| A9 · Medium · K2 | Removing the first study's candle file while a later item was being verified left it in [preview](../../forven/research_missions/retrieval.py#L162). Repeating the change during [save](../../forven/research_missions/retrieval.py#L227) returned two saved and just one visible on the next search. | Recheck accumulated file stamps at the end of preview and before committing the page. A change must invalidate the entire confirmation and leave no partial receipt. |
| A10 · Medium · K2 | [Historical import](../../forven/research_missions/historical.py#L95) accepted failed and queued jobs with status in metrics, an offline example and a conflicting window as ordinary references. Cancelled metrics left the pointers visible. These are identifiers only. | Check bounded status and error fields on both sides of the [job record](../../forven/transition_evidence.py#L60), offline markers and competing window declarations. Keep raw performance out of the projection. |
| A11 · Medium · K3 | With a delayed detail response, hide and return to Discoveries while the request is pending. [Refocus](../../frontend/src/lib/components/agents/discoveries/DiscoveriesView.svelte#L183) skips the busy view. The old claim rendered after return. Only a second focus requested the new denial and cleared it. | Invalidate stale read generations on hide or queue a mandatory fresh read after focus. Reject the delayed reply. Never resubmit a write on focus. |
| A12 · Medium · K1 and K3 | A deliberately damaged restore dated an import before its review. [Comparison](../../forven/research_missions/retrieval.py#L375) returned 404 while detail and search showed the later review and prior evidence counted it. This required disabling an append-only guard in a throwaway database. | Validate review chronology in [common verification](../../forven/research_missions/retrieval.py#L263). All readers should exclude inconsistent restored evidence. |

Two smaller discrepancies warrant regression tests. [Declared time](../../forven/research_missions/retrieval.py#L417) uses authoring time while prior evidence uses the later freeze. Label both or use the freeze for declaration. The [regime distance check](../../forven/research_missions/paper_observation.py#L116) rejects exactly 20% for counts (1, 1, 2, 16) versus (1, 2, 5, 12) because the float rounds upward. Compare integer ratios at the inclusive threshold.

## Before any agent can use the results

**A13 · Activation blocker · K2 and K3.** The [publisher is unbound](../../forven/research_missions/guidance.py#L28). Using the existing simulated qualification fixture and a recording provider, we flagged a source during round one. The tool went from one citation to zero. The [second model dispatch](../../forven/agents/runner.py#L773) reused a system prompt containing the withdrawn ID. No real provider saw a reference. Revalidate the exact exposure before each round, retry, fallback and resume. Stop the assignment before another dispatch if the permitted set changed. Exercise the real worker loop with a recorder and retain the existing atomic declaration checks. This confirms an open requirement in the [guidance release criteria](guidance.md#release-evidence).

**A14 · Evidence gap · K4 and K5.** The [matched challenger test](../../tests/test_mission_paper_observation.py#L240) relabels kernel receipts. The [kernel writer](../../forven/scanner.py#L7484) writes `paper`. The [classic path](../../forven/scanner.py#L5791) can write `paper_challenger` but does not supply the required kernel proof, and [verified entries](../../forven/scanner.py#L10638) cannot silently switch to legacy sizing. Code tracing found no demonstrated native route for a matched addition or replacement. Keep the unavailable state. Require a producer-to-reader fixture with an independently recorded candidate role before claiming this works on ordinary data.

**Decisions to record.** A correction attaches to one finding version. A scripted review created a successor with identical disputed measurement IDs that reappeared as prior evidence. Decide how a concern about the measurements survives a review-only change. I recommend carrying it forward until resolved. The private history search sorts by save sequence and the comparison panel separates repeat inputs. This does not demonstrate quality-ranked trusted retrieval or enforce changed conditions for a new agent investigation. Also, [portfolio availability](../../forven/research_missions/portfolio.py#L44) depends on the history switch. Document that dependency for this pilot or provide the independent rollback described in the plan.

## Remediation order and exit checks

1. **Repair evidence production first.** Close A1–A5, version the measurements, and rebuild from authorized receipts. For missing provenance, return a limitation. Recheck the original two weeks, conversion and start. Confirm no portfolio, execution, approval, protected use or agent spend changes.
2. **Repair recovery and operator history.** Close A6–A12 and the two boundary discrepancies. Repeat withdrawal during save and tab return, a damaged restore, two simultaneous commands, cancellation with switches off, midnight expiry and two fresh weeks after correction. Preserve earlier receipts and links.
3. **Prove the intended product path.** Resolve A14 and the decisions above. Repeat the development and packaged walkthroughs with native-format evidence. Obtain a fresh independent review of the fixes. Keep A13 and [S6](phase-2-experiment-review.md#s6-review-proof-and-rollback) as separate prerequisites for trusted publication. Demonstrate an independently accepted measured negative, complete the withdrawal exercise and record the explicit activation decision before general proposal use.

## Replaying the evidence

The [ten-case snapshot replay](phase-3-audit/replay.py) covers A1, A2, A3, A4, A5, A6 and A13. It reuses repository fixtures, records no model spend and deliberately asserts the observed **pre-fix** behavior. The other rows give the inputs and expected regression checks. During remediation, move the corrected expectations into the regular suites.

Use a fresh disposable copy containing the uncommitted implementation, with the [isolated test setup](phase-3-pilot.md#try-it-on-a-disposable-paper-profile), its own strategy tree and Python test dependencies. From its root run the following commands. The copy places the probes under the existing test fixtures for this exercise only.

```bash
cp -n docs/agent-research/phase-3-audit/replay.py tests/test_phase3_snapshot.py
python -m pytest -q tests/test_phase3_snapshot.py --tb=short
```

The ordinary suite excludes the archived replay. Retain the generated file only in the disposable copy. No application behavior, profiles, release switches or reviewer qualifications were changed by this audit.
