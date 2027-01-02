# Phase 3 remediation · 30 December 2026 UTC

**Decision · Keep the pilot isolated.** This pass addresses the [independent audit](phase-3-audit.md) on the shared development snapshot. The [first verification](phase-3-verification.md) and audit replay describe earlier code. The replay intentionally asserts the original defects. Use the regression tests below for the repaired behavior.

The operator can inspect a paper issue, create one draft, and separately start a forward observation. No new step can change strategy membership, allocations, settings, trading, validation or spending authority. Publication, unattended commissioning and general proposal use remain off.

## What changes for the operator

- **Check both weeks again.** The new calculation is `paper-week-v2`. Old observations and decisions retain their links. A v1 comparison cannot authorize a new draft or start. Some pre-upgrade records lack the evidence needed to reproduce a week. Wait for complete new observations where needed.
- **A corrected follow-up can reopen a question.** Two fresh eligible weeks are required. The earlier mission and decision remain attached to their original version. If the previous week changed, checking only the latest week saves it and explains why it cannot be paired.
- **A new review cannot clear a measurement dispute.** Keep the concern attached to its original finding and withhold all reviews of that experiment from reuse. This pilot has no automatic resolution path.
- **New admissions can be compared separately.** Use the original admission time to assign roles before comparing performance. Keep strategies that entered paper at least seven days before the window in the control. Test each newer admission present by the start against the same control. A revalidation cannot reset the clock. This is a retrospective simulation with an idle cash slot. It supplies no evidence that a change would have executed or improved a live portfolio.

## Evidence and decisions

| Audit | Repair and regression evidence |
| --- | --- |
| A1 | [Scanner-to-reader tests](../../tests/test_research_scanner_marks.py) exercise quiet, executed, forced and pooled fallback paths. Require the source bar, matching interval, candle price and explicit environment and test flags. Count one bar per interval, reject conflicting closes and preserve full candle precision when a built-in rounds to four places. |
| A2 | [Paper receipts](../../forven/research_missions/paper_records.py) reconcile entry and exit, opening time, units, equity, leverage, fees, slippage, funding and net return. [Decision tests](../../tests/test_mission_paper_decision_inputs.py) withhold a draft on a size mismatch or superseded measurement. |
| A3 | [Observation tests](../../tests/test_mission_paper_observation.py) cover pending orders, both paper lanes, departures and later incidents. Risk review precedes the completeness check. |
| A4 | Coarse SQL bounds retain dates across midnight and alternate ISO forms. Resolve ordering and membership using exact UTC instants. [Boundary tests](../../tests/test_mission_paper_decision_inputs.py) require no draft or start after a departure. Regime distance also accepts the exact 20% boundary using integer counts. |
| A5 | [Source rules](../../forven/research_missions/references.py) distinguish missing defaults from malformed explicit settings and enforce creation and cache cutoffs. [Reference tests](../../tests/test_research_review_sources.py) check authorization at declaration and reuse. |
| A6–A8 | [Proposal tests](../../tests/test_research_portfolio_proposals.py) cover changed follow-ups, unavailable evidence, two new weeks, single-week recovery, expiry, rollback and duplicate confirmations. Verify before taking the short write lock, then check the latest decision, database revision and clock. Exact repeats return the original receipt. Contention gives a retryable response. |
| A9–A10 | [Page checks](../../tests/test_research_findings.py) recheck local files after preview and before the transaction commits. [Historical imports](../../tests/test_historical_research.py) inspect both halves of ordinary backtest metadata and omit incomplete or conflicting jobs without publishing raw metrics. |
| A11 | [Discoveries tests](../../frontend/src/tests/researchFindings.test.ts) invalidate delayed reads on hide, fetch current permission on return and never resend a decision on focus. |
| A12 | [Shared verification](../../forven/research_missions/retrieval.py) checks review chronology, event order, saved versions and links across readers. Equal instants can have different timestamp precision. [Prior evidence](../../tests/test_research_prior_evidence.py) uses the freeze time for declaration and retains disputes across review-only changes. |
| A13 | The [recording provider](../../tests/test_research_guidance.py) exercises the actual worker loop with simulated qualification. Save the exposure before the first guided call, including a first-call rate limit. Verify the exact ordered references before every dispatch. A change blocks the next round, retry, fallback or resumed claim. Guided tasks cannot enter an external provider loop with hidden rounds. |
| A14 | [Native kernel exercise](../../tests/test_mission_paper_observation.py) opens and closes 14 trades for a newly admitted strategy against two fixture incumbents. All fills remain paper. The [browser journey](../../frontend/paper-research/portfolio.spec.ts) checks the control and replacement on a seeded book. A separate challenger lane remains unavailable where its own receipts fail verification. |

## Verification

Two additional reviewers checked the paper and history changes independently. Follow-up probes identified rounded signal prices, alternate ISO dates and a queued retry before the first tool checkpoint. The repaired cases have repository regressions. The exercises used temporary Linux profiles, separate data and results, fixture candles and recording providers. No live profile, exchange, real model, paid request or held-back evaluation was used.

| Check | Observed result |
| --- | --- |
| Final backend selection | 491 passed across scanner, paper, history, guidance, proposal and comparison suites. Nine additional reviewer probes passed against the final code, including withdrawal after reload. |
| Broader backend selection | 1,167 passed with five instances of the same dependency deprecation warning. This earlier selection overlapped the final run and preceded the last refinements. The full backend suite was outside this pass. |
| Frontend | All 1,849 tests in 163 files passed. Svelte reported zero errors and warnings. The packaged build succeeded. |
| Browser | Paper discovery passed on development and packaged builds. Four of five development mission cases passed together. The remaining provider-free Discoveries case timed out during the concurrent run, then passed separately on both builds at the original timeout. |
| Static checks | Ruff, whitespace and the 22-workflow operator capability inventory passed. |

## Remaining decisions

The [pilot switches](paper-observations.md#scope-and-freshness-under-paper-week-v2) are cumulative. Turning off history disables portfolio checks and proposals. Turning off proposals alone preserves observation. Existing missions can still be cancelled during rollback.

Keep [trusted guidance](guidance.md) unbound until [S6](phase-2-experiment-review.md#s6-review-proof-and-rollback) demonstrates an independently reviewed measured negative, followed by a qualified withdrawal exercise and explicit activation. Private history ordered by save sequence does not demonstrate quality-ranked retrieval. The [coordination phase](phase-4-coordination.md) still needs to enforce changed conditions before commissioning repeated work. Neither that phase nor automated portfolio changes are enabled by this pass.
