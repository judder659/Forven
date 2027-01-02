# Phase 4 remediation

**30 December 2026 UTC · Forven 1.0.0 · Supervised paper rehearsal only**

[Independent audit](phase-4-audit.md) · [Pilot instructions](phase-4-pilot.md) · [Coordination plan](phase-4-coordination.md) · [Release gate R](release-readiness.md#release-gate-r)

This pass addresses F01–F13 on the isolated pilot. Keep the runner attended and the pilot off by default. An independent recheck and the release exercises are still pending. No new model, trading, strategy-creation or setting-change permission was added.

## Revocation and ownership

| Audit | Behavior after repair | Regression evidence |
| --- | --- | --- |
| F01 | Measure paper windows in a read snapshot. Adjacent windows reuse shared inputs. Check the same connection's data revision, evidence, grant and worker before admission. A saved scan survives a failed selection and retry reuses the records. Stop remains available while reports, decisions and manual checks are in progress. | [Selection races and retries](../../tests/test_research_selection.py), [window reuse](../../tests/test_research_paper_windows.py), [operator controls](../../frontend/src/tests/researchPolicy.test.ts) |
| F02 | Commit Stopped before cleanup. Reconcile each assignment separately. A disputed unsent receipt leaves both journals intact and the slot occupied. Matching records permit release. Reopening the profile cannot restore the revoked grant. | [Interrupted leases and restart](../../tests/test_research_remediation.py), [independent revocations](../../tests/test_research_delegated_paper.py) |
| F03 | A scheduled check rechecks its slot in the writers that can save observations, expire decisions, admit work or claim a task. The old runner cannot overwrite the successor's result. An already committed lease still has its own grant and receipt checks. | [Supersession during scheduling, scan and claim](../../tests/test_research_selection.py) |
| F13 | Brain, CLI and scheduler capture the creation owner before planning and compare the original revision in each task insertion transaction. A transfer followed by handback invalidates the earlier plan. Transfer remains internal. | [Round trip and concurrent producers](../../tests/test_research_creation_owner.py) |

The 15-, 30- and 64-member races pause **after the scan has committed**, before admission. The operator posts Stop through the API while selection is still paused. The test requires HTTP 200, Stopped on readback, retained proposals and zero decisions, missions or debits. Separate interleavings stop an approval and a due forward check during measurement. Revision mismatches fail closed even if the concurrent writer was unrelated.

The two-window scan has a 20-second cooperative budget. Coordinated settlement, approval and evidence reports allow 30 seconds. The linked proposal list allows 25 seconds. Selection has a separate eight-second budget. These limits include processing and verification. A one-second SQLite writer wait still applies to revocation. An unrelated writer can still make the profile busy. Check the saved mode after an interrupted response. The original operator-directed paper command path retains its own limits.

## Evidence and operator decisions

| Audit | Behavior after repair | Regression evidence |
| --- | --- | --- |
| F04 | An unavailable measurement can retry the original week up to three times after the first due failure. The cutoff, assignment and debit stay fixed. Cancellation remains available. Exhaustion records a hold without an invented outcome. | [Frozen-week recovery, exhaustion and cancellation](../../tests/test_research_delegated_paper.py) |
| F05 | Recheck active baselines before the deadline. Confirmed withdrawal releases that assignment. Select current observation IDs before limiting the candidate list. | [Withdrawal](../../tests/test_research_delegated_paper.py), [four stale rows preceding one valid revision](../../tests/test_research_selection.py) |
| F06 | Check known costs, slots and remaining time before offering work and again at admission. A synthetic fixture held under an older grant can receive a fresh decision only after checking that earlier holds created no effects. An identical approval replay returns its original receipt. Declines and consumed sources remain suppressed. | [Budget and reissue](../../tests/test_research_remediation.py), [short grant](../../tests/test_research_delegated_paper.py), [two tabs](../../tests/test_research_delegation.py) |
| F07 | Continuous confirmations extend the original queue signal for the same task pair, grant revision and configuration. A clean drain keeps that timestamp. Interruption, replacement, expiry or a new grant invalidates it. | [Long waits and expiry at approval](../../tests/test_research_queue_freshness.py), [queue controls](../../tests/test_research_shadow_backlog.py) |
| F08 | A result keeps its historical outcome. A separate applicability check compares the entire recorded queue configuration with today's baseline and flags missing context. Overview refresh invalidates old detail. | [Configuration drift](../../tests/test_research_queue_freshness.py), [card refresh](../../frontend/src/tests/researchPolicy.test.ts) |
| F09 | Brain detail, lists and filters read the latest linked research event. A terminal cancellation reconciles the assignment in the command transaction. A running worker must acknowledge its stop before capacity returns. | [Brain and report agreement](../../tests/test_research_remediation.py), [queued and running cancellation](../../tests/test_research_delegated_cancellation.py) |
| F10 | A disabled worker prevents acceptance while a valid decline remains available. Committed ceilings across grants, reset times and actual usage are distinct. Failed attempts include interrupted work and operational blocks such as timeouts. Scientific negatives are counted separately. | [Decisions, allowance and failure totals](../../tests/test_research_remediation.py), [weekly report](../../tests/test_research_cohort_report.py) |

## Recording adapters

- **F11** preserves contradictory receipts and the original charge, holds both research and profile spending, and checks the exact input and output split. A missing response still needs a matching receipt. A dispute needs separate reconciliation even after midnight, a new grant or a changed cap. The pilot supplies no automatic override. See [receipt and fallback tests](../../tests/test_research_routes.py).
- **F12** shares Brain's saved selection precedence with planner preview, reservation and dispatch. The recorder holds an incomplete explicit pin. Fallback still requires permission and a matching route. See [model selection and fallback tests](../../tests/test_research_routes.py).

## Verification and limits

Use the [isolated environment](phase-4-audit/README.md#environment) with a fresh source copy of the repaired tree. Run the regression tests linked above. The old audit probes deliberately assert the original symptoms and their manifest identifies the pre-repair snapshot.

### Results on 30 December 2026

The following runs overlap. The final focused backend copy and the final frontend test copy matched the working source files at verification.

| Check | Result |
| --- | --- |
| Focused backend, including coordination, paper recovery, grants, billing, Brain, creation ownership, queue behavior, commands and migrations | 592 passed. Three dependency warnings concerned Python's deprecated `audioop` module. |
| Broader backend regression run | 1,356 passed in the first run. Two new tests incorrectly expected zero evidence rows after Stop. The worker had already recorded four local declarations. Both corrected cases passed on a last-failed rerun and in the focused suite. They check preservation of the prior evidence and absence of a send, charge or published result. |
| Paper cohort at the 64-member limit | The Stop race passed. A separate day-eight exercise recorded one result for the original cutoff. One instrumented run spent 13.49 seconds preparing the three windows and 0.25 seconds in settlement under the writer. These timings depend on the host. |
| Frontend | 1,889 tests passed across 166 files. Svelte reported zero errors and zero warnings. The packaged frontend built successfully. |
| Chromium | All 21 selected packaged checks passed together. All 21 development checks passed across runs. Two development waits timed out and one scan returned a revision conflict during concurrent activity. The affected checks passed again with unchanged timeouts, including both paper journeys on the final development run. |
| Static checks | Ruff and `git diff --check` passed. The capability inventory matched 22 workflows. |

Changes to the scheduler and Brain are inputs to the settings study code digest. Treat an earlier study marked stale as historical evidence. This pass did not rewrite any saved study or requalify an earlier build.

No operational profile, paid request, exchange connection or protected evaluation was needed. These checks cannot qualify the independent reviewer, activate trusted guidance or establish safe unattended operation. Keep the [S6 decision](phase-2-experiment-review.md#s6-review-proof-and-rollback), human acceptance and the locked-build 24-hour and seven-day exercises separate.
