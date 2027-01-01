# Phase 5A · Independent recheck of Phase 4

**30 December 2026 UTC · Isolated paper rehearsal.** I reviewed the [13 original findings](phase-4-audit.md), traced the [repaired paths](phase-4-remediation.md) and ran the regression selections below. The original symptoms did not recur within those checks. An additional test of the new local overlap study found a race after verification. See the separate retest below. These results grant no authority to activate unattended research.

## Original findings

| ID | Finding | Outcome and evidence |
| --- | --- | --- |
| F01 | Stop competes with the selection writer | **Passed.** [Selection](../../tests/test_research_selection.py) paused after the scan on 15, 30 and 64 members. Stop succeeded, retained proposals and prevented decisions, missions and debits. Timeout recovery reused records. [64-member settlement](../../tests/test_research_paper_windows.py) closed one original week with one debit. |
| F02 | Disputed usage rolls back Stop | **Passed.** [Revocation](../../tests/test_research_remediation.py) committed before interrupted cleanup. After reopening, matching unsent reservations released. Disputed receipts remained intact and occupied capacity. |
| F03 | Obsolete runner can still admit work | **Passed.** [Runner ownership](../../forven/research_missions/research_runner.py) and [replacement tests](../../tests/test_research_selection.py) fenced the old runner before scheduling effects, scan commit and claim. |
| F04 | Unavailable week becomes permanently stuck | **Passed.** [Settlement](../../forven/research_missions/mandates.py) and [paper tests](../../tests/test_research_delegated_paper.py) preserved the cutoff and charge, bounded retries, allowed cancellation and withheld an exhausted result. |
| F05 | Corrections occupy slots or hide valid rows | **Passed.** [Selection](../../forven/research_missions/research_pilot.py) filtered by current observations before limiting. The valid fifth revision received one decision. A withdrawn active baseline released its assignment. |
| F06 | Offers exceed time, capacity or budget | **Passed.** [Offer tests](../../tests/test_research_remediation.py) held a 15-token grant and allowed a new 16-token decision. Short paper grants, prior effects, declines and [simultaneous accepts](../../tests/test_research_delegation.py) remained bounded. |
| F07 | A long queue wait loses fresh confirmation | **Passed.** [Freshness](../../tests/test_research_queue_freshness.py) preserved the original pair across a clean drain. Independent edge checks accepted at 719 seconds after the last confirmation and denied at 720 with no debit. |
| F08 | Settings applicability survives a changed baseline | **Passed.** [Reports](../../forven/research_missions/research_reports.py) distinguished the saved outcome from a changed or missing configuration. [UI tests](../../frontend/src/tests/researchPolicy.test.ts) refreshed expanded details and ignored superseded responses. |
| F09 | Brain, tasks and mission state disagree | **Passed.** [Brain projection](../../forven/api_domains/brain_console.py) followed the latest linked event. [Cancellation](../../tests/test_research_delegated_cancellation.py) released queued capacity immediately and held running capacity through acknowledgement. |
| F10 | Missing decline, spending and failure information | **Passed.** [Controls](../../frontend/src/tests/researchPolicy.test.ts) retained a valid decline with a disabled worker. [Reporting](../../tests/test_research_cohort_report.py) and [failure checks](../../tests/test_research_remediation.py) separated committed ceilings from spend and interruptions from negatives. |
| F11 | Contradictory receipts allow more spending | **Passed on recording adapters.** [Reconciliation](../../forven/research_missions/planning_ledger.py) and [tests](../../tests/test_research_routes.py) held both journals. A separate replay moved one token between input and output, then two. The first dispute survived both corrections, restart, UTC week rollover and grant replacement. Profile and planning admission stayed blocked. |
| F12 | Saved Brain selection bypassed | **Passed on recording adapters.** [Shared selection](../../forven/model_routing.py) and [routing tests](../../tests/test_research_routes.py) honored the saved primary, rejected missing and changed pins and bounded remote fallback. |
| F13 | An earlier plan survives handback | **Passed for internal transfer.** [Creation admission](../../forven/strategy_creation.py) checked the original owner revision at insertion. [Round-trip tests](../../tests/test_research_creation_owner.py) dropped the earlier plan and retained a single scheduled owner. |

## Extra checks on corrected evidence

A separate paper replay interrupted a due week, reopened the database and then corrected the earlier baseline. It released the one assignment without publishing a forward outcome. I also extended the [local overlap exercise](../../tests/test_research_overlap_study.py) beyond the original F05 scope using a separate grant that explicitly permits a local comparison.

The disposable fixture started on day 0 and confirmed the overlap on day 8. After the child decision appeared, a second connection cleared the net return of the first member's pre-day-0 trades. I repeated this before approval or claim, just after the worker read the three windows and just after the final evidence read. The last two injections ran immediately after the real `verify_worker_input` returned, before the next writer. No operator data was used.

| Correction point | Original observation during this pass | After [guarded writers](../../forven/research_missions/overlap_study.py) |
| --- | --- | --- |
| Before Assisted approval | Rejected | Rejected |
| Before Autonomous claim | Completed with unverified parent and 16 simulated tokens | Held with zero calls |
| After verification, before dispatch | 16 simulated tokens before hold | Held with zero calls and no report |
| After verification, before publication | Stored a report despite the correction | Held with no report. Retained the one existing 16-token receipt |

The final two tests retained both grant admissions and ended with zero active assignments, unresolved reservations or validation workflows. The [permanent race cases](../../tests/test_research_overlap_study.py) reproduce the two read-to-write interleavings. The writer now checks the same connection's data version after acquiring the write lock. Unrelated writes can still cause a conservative hold.

## Measured scope

Fresh disposable source exports were taken during active development from the working tree based on `36fdd09d56553c7ec1b1ce146f2b28e1b47c7ae7`. Linux, Python 3.12.3, pytest 9.2.0, Node 24.24.0. I used separate homes, market data, results and temporary directories with disarmed paper mode and control-plane-only operation following the [isolation setup](local-handoff.md#reproduction). All totals below overlap across runs.

- The original regression selection passed **211 backend tests**. The policy component passed **22 tests**. The backend selection included the full 15-, 30- and 64-member races.
- After billing, runner and UI edits, **99 backend tests** passed on a new export of routes, delegation, remediation and selection, excluding the three large Stop cases. The revised policy component passed **24 tests**. SvelteKit sync preceded the second component run.
- On the guarded-writer export, **18 tests** passed together, including 10 overlap cases and eight additional checks for correction timing, prior outage, exact queue expiry and accounting disputes. Both permanent read-to-write cases also passed after they were added. The observations above record earlier failures separately.

```bash
python -m pytest -q --tb=short \
  tests/test_research_selection.py tests/test_research_paper_windows.py \
  tests/test_research_remediation.py tests/test_research_delegated_paper.py \
  tests/test_research_creation_owner.py tests/test_research_delegation.py \
  tests/test_research_queue_freshness.py tests/test_research_shadow_backlog.py \
  tests/test_research_delegated_cancellation.py tests/test_research_cohort_report.py \
  tests/test_research_routes.py
(cd frontend && npm test -- --maxWorkers=2 src/tests/researchPolicy.test.ts)
python -m pytest -q tests/test_research_overlap_study.py
```

This recheck covers the original pilot and selected overlap boundaries. Repeat on the locked candidate. The ordinary runtime, other-profile upgrades, human and packaged walkthroughs, provider qualification and [sustained release checks](release-readiness.md) need separate evidence. No actual provider, operational profile, protected evaluation or venue was used.
