# Supplement · Live engine review

[Decision](README.md) · [Core findings](findings.md) · [Engine cases](engine-cases.csv) · [Reproduction](verification.md)

The live-engine review was added while the audit was running. These findings apply to `3d588cbb` and `fc5a0bed`. The feature was absent from `748264ef`. The two engine samples differ only in the two replay modules and their Python test file. All Python results also repeated on `db524f5d`. Operator confirmation remained necessary. All approval writes below concern synthetic grants in throwaway databases. No venue received a request, no protected test ran and no real execution rights changed.

**Hold group renewal pending repair.** The [operator manual](../../../ALPHA_PIPELINE.md#review-a-shared-pool-engine-upgrade) describes replaying the same report and renewing the matched group after review. The decision needs to remain valid from the original evidence through the final grant write.

## E01 Original versus replayed evidence

**High · P0-03 and P0-05.** A previously accepted report was given a conflicting data fingerprint, incompatible leverage or a different market identity. Each version still matched a fresh report and renewed both members of the synthetic group. Introducing the same conflicts into the fresh report correctly held the affected member and renewed only the other. An inconsistent nested knowledge date predating the scoring window was accepted on either side.

A separate probe used the actual replay writer and RSI kernel on generated candles with deterministic funding and no external enrichment. Changing only the original fingerprint again matched and renewed both. The initial conflicts were deliberately injected. The tests establish how the reader treats conflicting persisted evidence. Their production frequency is unknown.

The cutoff is also time-sensitive. With a manual cutoff on 2 January 2025, matching completed. Moving the cutoff to the reports’ end on 1 January made a new replay request refuse the window. The prior review identifier stayed unchanged and its confirmation renewed both grants. The same outcome occurred with a stored disposable setting. This test made no protected read. It is separate from [invalid dates](findings.md#d02-invalid-protected-cutoff).

**Acceptance.** Validate the identity of both saved reports against the same complete contract. Recheck the current cutoff inside the approval transaction and bind it to the reviewed group. Keep a specific hold for the conflicting member. Refuse stale consent if eligibility or membership changes. Preserve valid matches, explicit review and group rollback.

[Original](../../../../forven/portfolio/engine_review.py#L75) · [Cutoff](../../../../forven/portfolio/engine_review.py#L108) · [Comparison](../../../../forven/portfolio/engine_review.py#L123) · [Commit](../../../../forven/portfolio/engine_review.py#L221) · [Cases](engine/enginedelta_regression.py) · [Real writer](engine/enginewriter_regression.py)

## E02 Hold state and changed terms

**High for operator Stop, conditional for changed terms · P0-04 and P0-10.** The in-process API accepted a group renewal after `/api/system/stop`. The real trading eligibility helper returned false, yet the approval returned HTTP 200 and updated both grants. Explicitly enabling automatic kill-switch protection while trading remained allowed instead removed the review identifier and produced HTTP 409. An actually tripped kill switch correctly blocked renewal. The current account check confuses the stored preference for automatic protection with an active halt.

In separate synthetic cases, a change to the live order ceiling from 100% to 10%, disabling netting, or an unreconciled position against an empty local book left the reviewed identifier valid. Both grants renewed in each case. The inventory case correctly failed a separate sizing check. Order-time controls may still prevent a send. Requiring new consent on all three changes is a review recommendation. The tests do not show an order exceeding a limit.

**Acceptance.** Honor the current operator stop and actual halt state at confirmation. Never require disabling protection to approve a review. Bind material routing, position and sizing state or show an explicit continued hold when the account no longer qualifies. Confirm that settings changes cannot silently expand a grant.

[Account gate](../../../../forven/portfolio/engine_review.py#L160) · [Review identifier](../../../../forven/portfolio/engine_review.py#L200) · [Trading eligibility](../../../../forven/exchange/risk.py#L6886) · [API cases](engine/writerroute_regression.py#L17) · [Book cases](engine/writerdelta_regression.py)

## E03 Recovery and individual approvals

**Medium · P0-05 and P0-10.**

- The individual execution-check route offered the new replay and returned `executable=true` after accepting it. The strategy left the group while the retained pool grant still blocked entry at zero size with `approved_contract_changed`. This is a safe block with conflicting guidance and no remaining path through that group.
- Replacing a matched baseline's metrics object with a JSON array produced HTTP 500 for the whole overview. The fixture represents a malformed saved record.
- A simulated storage interruption after both replay results committed left the review ready without its notice. A further scheduler pass found nothing pending and did not reissue the notice. The group remained discoverable manually.

**Acceptance.** Direct retained strategies through a supported approval path, or explicitly keep the pool hold and a recovery action after individual acceptance. Report malformed members without making the rest unreadable. Recover pending notifications independently of completed computation, once per review.

[Individual decision](../../../../forven/strategies/execution_check.py#L301) · [Retained permission](../../../../forven/portfolio/pool_access.py#L98) · [Ready notice](../../../../forven/portfolio/engine_replay.py#L88) · [Cases](engine/writerroute_regression.py#L34)

## E04 Operator access and comparison

**Medium · P0-10.** Two isolated components rendered links to Operations. The four mounted route combinations for Live Trades and Risk, with signed and read-only pool fixtures, did not reach those links. The normal pool branches rendered a different panel or omitted the actionable desk section. Operations and Diagnostics remain alternate entry points.

A delayed response lacked an initial anchor or a component-level scroll recovery. A cleared group had no target or explanation. Keeping a running review open stopped its refreshes without indicating that updates had paused. A 401 during refresh cleared the stale action but presented a connectivity error. The review showed the new report without identifying or linking the previous report. These are mounted Svelte and stubbed HTTP observations. Native browser fragment behavior was not measured by these probes.

Controls showed single submission on double click, correct request binding, and renewed consent after conflict, lost reply or denied access. A held group withheld approval. No reuse of stale authorization was demonstrated in these UI tests.

**Acceptance.** Put a read-only route to the review on the actual pool panels, keep a stable target through loading and empty states, show both report IDs and dates, explain paused updates and distinguish access denial from connectivity. Preserve single submission and renewed consent.

[Live Trades](../../../../frontend/src/routes/live-trades/+page.svelte#L12) · [Risk](../../../../frontend/src/routes/risk/+page.svelte#L418) · [Review](../../../../frontend/src/lib/components/lifecycle/LiveEngineReview.svelte#L54) · [Views](engine/surfacedelta.test.ts) · [Page cases](engine/surfacedelta_routes.test.ts)

## E05 Import cycle

**Existing test failure · F17.** The project's own parser measured 179 modules in the largest strongly connected group in `748264ef`. Both engine snapshots measured 182 against the existing ceiling of 180. The three new members were `forven.portfolio.engine_replay`, `forven.portfolio.engine_review` and `forven.strategies.execution_check`. The scheduler imports the replay worker, which reaches the API core and returns to the scheduler.

Removing only the new edge from the scheduler in a copy of the parsed graph brought the count back to 179. Removing the router edges left 182. This was an in-memory diagnosis. The source and threshold were unchanged.

**Acceptance.** Move registration or dispatch through a dependency boundary that avoids the return path, retain the existing ceiling and rerun the architecture suite and the actual scheduled replay. Postponing the import inside another function alone does not remove it from this test.

[Scheduler](../../../../forven/scheduler.py#L1972) · [Replay](../../../../forven/portfolio/engine_replay.py#L40) · [Architecture test](../../../../tests/test_finish_db_layering.py#L256)
