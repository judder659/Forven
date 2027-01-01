# Phase 3 · Research memory and portfolio discovery

[Five-phase plan](../agent-research-implementation-plan.md) · [Independent review](phase-2-experiment-review.md) · [Pilot walkthrough](phase-3-pilot.md) · [Next phase](phase-4-coordination.md)

**30 December 2026 · Isolated paper only.** The [audit](phase-3-audit.md) led to a [remediation pass](phase-3-remediation.md) and a new measurement version. The original record below predates those repairs. Trusted publication and unattended proposals remain off.

**Operator outcome.** Ask what Forven already knows, compare conflicting findings and open one well-supported proposal from a measured paper portfolio gap. Complete the retrieval demonstration before switching on portfolio proposals for normal operation. In this pilot, turning off proposals leaves observation available and turning off observation leaves history available. Disabling history also disables both portfolio features.

**First delivery · private comparison history.** The [Phase 2 audit](phase-2-audit.md#boundaries-for-the-next-decision) leaves S6 open. The operator authorized development of the history portion of K1–K3. Only the two existing, verifiable Phase 2 templates are in scope for this first importer. New records are operator history even after a scripted review. The original importer did not authorize publication or access by agents. No model, model subscription, roster change or new review is required to inspect prior measurements.

- [x] K1 pilot. Reconstruct the comparison and its limitations from permitted measurements. Save immutable version links with an explicit observation-only restriction. See the [evidence checks](../../tests/test_research_finding_evidence.py).
- [x] K2 pilot. Preview and explicitly save a page, support an interrupted response and two simultaneous saves, and check the current sources again on every lookup. See the [import and lookup tests](../../tests/test_research_findings.py).
- [x] K3 pilot. Open **Agents → Discoveries** or use the link from a completed mission. Filter saved comparisons, inspect a result and return to the source. See the [operator journeys](../../frontend/e2e/research-missions.spec.ts).

**Second delivery · compare saved studies.** The [walkthrough](phase-3-pilot.md#compare-saved-studies) covers both supported templates. This checkpoint concerns operator history only.

- [x] K1 pilot. Derive relationships between currently visible versions, keep opposing evidence side by side and report review coverage by outcome for each comparable set. A [correction flag](../../forven/research_missions/finding_schema.py) appends one concern to a specific version. A later verified revision supersedes the old version without rewriting it.
- [x] K2 pilot. Rebuild the optional [FTS5 index](../../forven/research_missions/finding_index.py) from permitted summaries and verify the same literal results with stale, absent or disabled postings. [Comparison rules](../../forven/research_missions/finding_comparison.py) count distinct experiments and input sets separately. Neither count establishes independence.
- [x] K3 pilot. [Exercise opposite outcomes](../../tests/test_discovery_comparisons.py), repeated workloads, cutoff changes, withdrawal, restore, flags, fresh profiles and repeated rebuilds. Keep the original mission, measurement links and eligibility limits visible.

**Third delivery · isolated operator workflow.** The [verification record](phase-3-verification.md) covers the [historical importer](historical-import.md), [version history and prior evidence](prior-evidence.md), [conditional reference reader](guidance.md), [paper measurements](paper-observations.md) and a separately started forward check. The only new prediction uses a predeclared, nonoverlapping future week. Replaying a fixed Phase 2 study remains an observation of the same inputs.

**How to read the checklist.** Checked items below describe local implementation and disposable exercises. They grant no release authority. The two supported templates determine the available mechanisms, markets and settings. Study comparisons derive current typed relationships from immutable evidence. The operator history keeps no unverified model interpretation. Review coverage counts saved, verifiable studies, while unsuccessful attempts remain in mission history. No earlier result confers authority to act.

- [ ] Qualify a genuinely independent route and satisfy [S6](phase-2-experiment-review.md#s6-review-proof-and-rollback) on a measured negative. The scripted critique cannot satisfy this.
- [ ] Exercise trusted publication and withdrawal with the qualified route and obtain the explicit activation decision. Production guidance is unbound. The [conditional tests](../../tests/test_research_guidance.py) use a simulated decision only.
- [ ] Enable general proposals only after the trusted retrieval demonstration. The development demonstration requires a disarmed control-plane-only API, two separate paper switches and no trusted citations. No worker or background commissioning is enabled.

### Roster independence

Use the [shared design](../agent-research-implementation-plan.md#the-same-research-system-for-different-rosters). Preserve the original experiment, declaration, actual author, effective settings, receipt and review identity. Retrieve from the profile's research records without loading a current agent's prompt, memory, model or provider. Only an explicitly approved projection can later inform a new task. A new model or author cannot inherit an independent review or a specialist's permissions.

| Test the same completed comparison with | Expected observation |
| --- | --- |
| Original roster, then all agents disabled and no connected providers | The operator can preview, save and retrieve the same authorized account of the study. No model request, holdout, worker claim or fallback |
| A single enabled agent doing several permitted jobs, then a replacement and a custom specialist | The version, measured facts, citations and holds stay fixed. Changing a display name or model never produces a second experiment |
| An absent reviewer, a role named Skeptic, or a reviewer who authored the work | Unverified history remains available. Neither the role name nor a simulated response makes it independent |
| A withdrawn source, invalid receipt, changed policy or restricted profile | Withhold the affected evidence on every read, including direct links, search and cached pages. Other permitted studies remain inspectable |

Later, record what capability was requested, what the worker was authorized to do and which agent actually did it. Preserve the evaluation cohort and any follow-up results separately from the measurements. Never rank an agent by raw wins or attribute the same investigation to multiple independent samples. See [Phase 4 assignment](phase-4-coordination.md#assign-work-by-capability) and [acceptance cases](phase-4-coordination.md#roster-and-model-acceptance-tests) for delegation, qualification and replacement. This phase does not change task ownership.

## Work queue

| Ticket | Responsible team | Depends on | Deliverable and merge proof |
| --- | --- | --- | --- |
| K1–K3 history pilot | Research, platform and frontend | Phase 2 comparison receipts, isolated opt-in | Preview verifiable comparisons, explicitly save one page, recheck access on search and show the source mission. No trusted results |
| K1 · Publication rules | Research and platform | S6 for trusted results | Idempotent, evidence-backed publication. Unreviewed, revoked and stale records are excluded from trusted results |
| K2 · Retrieval and historical import | Data and runtime | K1 | Rebuildable profile index, repeatable import, scoped search and contrary evidence |
| K3 · Discoveries and context | API, frontend and QA | K2 | Same permitted citations in search, mission detail and prompts. Revocation and cutoff tests pass |
| K4 · Paper observations | Portfolio and data | P0-02, P0-03, P0-06 and K3 proof | Reproducible metrics for a frozen cohort. Inadequate samples yield a reason |
| K5 · Deduplicated proposals | Research | K4 | One reviewable proposal per persistent gap. No paid analysis, schedule change or automatic start |
| K6 · Portfolio demonstration | Frontend and QA | K5 | Operator can inspect, dismiss or create a draft. No allocations, stage changes or orders |

## K1. Separate history from trusted findings

- [x] Index a settings result by the affected workflow, effective version, tested values, workload, hardware and evidence window. Record adverse outcomes and rejected trials. When the baseline or environment changes, show why the finding may no longer transfer. Never turn a retrieved finding into permission to change a setting.

| Record | Where it appears | Eligibility |
| --- | --- | --- |
| Attempt, failed build, missing data, unreviewed negative or cancelled experiment | Mission history and operator audit with an explicit status | Preserve all outcomes from Phase 1. Use only permitted identifiers for duplicate checks. Do not present unreviewed evidence as settled knowledge |
| Reviewed positive or negative comparison | Discoveries and eligible prior evidence | Verified sources, complete applicable checks, independent review, no unresolved material defect and visibility at read time |
| Inconclusive result, partial observation or scripted Phase 2 critique | Searchable history with the reason and evidence limits | May prevent duplicate work. Cannot establish a reliable improvement, disproof or independent confirmation |
| Superseded, withdrawn or newly restricted finding | Authorized version history, with redaction as required | Exclude from automatic guidance. Re-evaluate downstream citations and proposals |
| Unverified historical import | Import review and permitted history | Require verified identity, evidence and explicit review. Never manufacture a retrospective prediction |

Create one finding version per experiment revision, review version and permitted evidence digest. Enforce the [S4 decision](phase-2-experiment-review.md#s4-review-history-and-decisions) in the write service. Use the [current evidence and eligibility checks](../../forven/research_missions/review_state.py) and verify the sources again at use. A saved history marker, a technical success or a resolved objection alone never confers eligibility. Store inclusion and exclusion reasons so the UI can show reviewed versus total attempts. Report review coverage separately for positive, negative and inconclusive results. A high proportion of favorable findings can reflect which experiments were selected for review.

- [x] Add `research_findings`, evidence links and explicit relationships for supports, contradicts, refines and supersedes. Store the claim, mechanism, markets, timeframe, period, sample, baseline, cost assumptions, result, limitations, open question, writer, review state and version. Distinguish measured facts from interpretation and proposed next steps.
- [x] Generate a deterministic summary from a closed experiment. A model may propose an interpretation. Validate references, units, dates, sample counts and numerical claims against source records before publication. Exclude model interpretation from this implementation. Require a durable evidence reference for every published claim and a typed link back to the independent review.
- [x] Preserve contradictory evidence side by side. A correction appends a linked version. A dataset correction, changed implementation, withdrawn source or newly restricted artifact triggers a freshness and visibility check. Suppress invalid findings from automatic guidance while preserving an authorized audit trail.

## K2. Retrieval and import

- [x] Provide a restartable, preview-first importer for reliably linked historical hypotheses, artifacts, verdict memos and results. Import uncertain associations as unresolved references. Never infer a predeclared plan from a historical winner. Leave legacy rows and private working notes untouched.
- [x] Start with local SQLite filters and a rebuildable FTS5 index in the profile database. Index permitted summaries only. Keep `bot-memory.sqlite3`, Brain working notes and agent workspace files separate. Test insert, version changes, deletion, reset, restore and rebuild. Provide a bounded structured lookup if the index is unavailable.
- [x] Filter by authorization, contract, as-of time and usable data scope before ranking. Rank comparable mechanisms, matching markets and intervals, quality of evidence and recency. Deduplicate repeated results from the same underlying study. Reserve space for contrary findings and record why each item was selected.
- [x] Enforce [discovery feedback boundaries](../../forven/creation_research.py) through an allowlisted projection shared by search, prompts, exports and summaries. Keep sealed dates, scores, returns, verdicts and derived clues out of research context. Preserve only explicitly permitted aggregate feedback. No similarity query, count, snippet or citation should reveal excluded information.
- [x] Add a read-only `search_research_findings` tool and `GET /api/research/findings`. Use bounded results and token limits in [research context](../../forven/research_context.py). Preserve the stable [Brain memory prefix](../../forven/brain_inject.py). Treat retrieved prose and external claims as untrusted data. Record exactly which finding versions informed a guided hypothesis in the conditional exercise.

Use the profile database as the source of truth. Treat the FTS index as disposable. Apply permission, cutoff, scope, data revision and source visibility to the authorized candidate set before producing scores, snippets, totals or citations. Include these inputs in any cache key. On withdrawal, invalidate derived guidance and pending proposals immediately, then rebuild affected searchable rows. A rebuild delay cannot grant access.

Use [the research contract](../../forven/research_contract.py) for source permissions, inspiration and novelty constraints. Inject a separate bounded evidence section. Record matched and contrary finding versions on the declared plan. If no comparable study qualifies, show that outcome without inventing a consensus. A duplicate detector can flag an existing experiment without disclosing restricted evidence.

## K3. Discoveries and retrieval proof

Add `/agents?tab=discoveries`, a prior-evidence section on mission detail and a read-only finding detail view. Support filtered cursor pagination, comparisons, version links, scope differences, source availability and a correction request. Flagging a finding creates a review record. It cannot overwrite history. Require explicit changed conditions for a follow-up that repeats prior work. Keep research and Brain reads free of side effects.

- [x] Seed two comparable studies with opposite outcomes, duplicate artifacts from one study, one revoked source, a future period, a sealed record, a historical unreviewed winner and one genuine data gap. Verify exact expected citations, distinct-study count, scope explanation and exclusion reasons on authorized views.
- [x] Repeat under two profiles, denied inspiration, revoked source access, stale index, disabled FTS, restore and two successive rebuilds. Compare results with a structured reference query. Pause and resume the importer twice with no duplicate studies or promotion of legacy evidence.
- [x] Check [research context](../../tests/test_research_context.py), [Brain injection](../../tests/test_brain_inject.py), [feedback boundaries](../../tests/test_creation_feedback_boundaries.py) and [holdout integrity](../../tests/test_holdout_integrity.py). Inspect worker, research, Brain-cycle and direct chat, exports, search highlights, counts, diagnostics and caches. Use unique fixture markers to prove no sealed or revoked data escapes. Verify unchanged protected counters.

**Retrieval decision.** The private history tests and simulated boundary checks permit a local rehearsal with measured paper receipts only. Trusted retrieval remains unproven. Keep agent guidance, trusted publication and scheduled-installation proposals off.

## K4. Measure the paper book without mutating it

- [x] Inventory the [local coverage brief](../../forven/gauntlet/portfolio_fit.py), [paper pool](../../forven/paper_pool.py), existing discovery feedback, [correlation helpers](../../forven/portfolio_correlation.py), paper rechecks and available portfolio read models. Reuse their canonical calculations where scopes match. The creation cycle already receives coverage information. Document the incremental value of every new measure and avoid duplicating existing research steering.
- [x] Implement a read-only adapter returning environment, as-of time, cohort membership, strategy revisions, market weights at the time, comparison window, source freshness, sample counts, coverage and missing reasons. Use paper records only for the observed book. Keep historical simulation separate and exclude live sources from this feature. Never substitute one for another or fetch exchange credentials.
- [x] Store versioned `research_portfolio_observations` keyed by cohort, time window, evidence revision and metric version. Begin with directional and market concentration, overlapping trades, common drawdown days, correlation on aligned net returns and regime coverage. Show sample sizes and matched periods. Missing bars, unresolved costs and stale marks cannot silently become zero returns.
- [x] Compare candidates to a frozen baseline on the same dates and cost assumptions using an isolated simulation. Report marginal contribution, downside overlap and uncertainty alongside standalone results. Separate simulation from forward paper evidence. Define and test minimum sample and freshness rules per metric before emitting proposals. A missing implementation or inadequate sample returns unavailable with a reason.

The existing `live_portfolio_coverage_brief` selects graduated and probation strategies. The default `active_portfolio_coin_counts` also includes paper. Neither returns the required paper-only cohort. Filter by the recorded paper environment and as-of membership before aggregation. Read only the permitted fields into the adapter. Keep source tables read-only. Store derived observations in separate research tables. Define sample requirements, persistence, expected update interval and freshness per metric in a versioned policy before enabling proposals. With an undefined threshold, allow an explanation but suppress automated proposals.

| Measure | Calculation and test | Suppress a conclusion when |
| --- | --- | --- |
| Market and side concentration | Divide observed gross exposure by the matching total at each timestamp. A 75 / 25 split on 100 gross units yields 75% and 25% | Total is zero, membership or side is unknown, or marks are stale |
| Correlation and drawdown overlap | Join valid net-return intervals on the same UTC calendar. Check identical and opposite signed series against an independent reference | Variance is zero, common history is too short or a gap lacks verified flat evidence |
| Regime coverage | Count observed opportunities and exposures by a classification available as of each bar | Classifier uses future values or lacks the required input stream |
| Expected versus observed behaviour | Match revision, population, window, cost assumptions, trade frequency and comparable market conditions | Missing fees, small forward sample, a changed strategy or a broken feed explains the difference |

## K5. Turn a persistent gap into one proposal

- [x] Include excess overlap as a reason to investigate. Use the [existing portfolio fit calculations](../../forven/gauntlet/portfolio_fit.py) to identify candidates. Compare the current paper portfolio against adding, replacing or excluding specific strategies, including no change. Test exclusions individually and together over matched dates and costs using equal capital slots and matching leverage assumptions. Residual risk can differ. Report net contribution, shared losses, lost coverage and uncertainty. Require independent review before recommending removal. Preserve the existing lifecycle and risk controls.

- [x] Add monitoring for material differences between expected and observed paper behaviour. Check data health, matching revisions, costs, trade frequency, regime mix and sample maturity before attributing deterioration to the rule. Risk incidents continue through existing risk controls immediately.
- [x] Generate a structured proposal with the affected cohort, evidence, suspected weakness, alternative explanation, falsifier, available data, cost estimate and stopping condition. Distinguish “repair data quality” from “investigate a market effect”. Route incidents to Risk Manager, research questions to Brain and infrastructure diagnosis to the operator.
- [x] Group repeat observations by cohort and issue. Require persistence or materially changed evidence before reopening a dismissed proposal. Show the prior decision and expiry. Begin with proposals only. In Directed mode compute these proposals only on an explicit request. Use deterministic generation. Reserve any background analysis for an authorized Phase 4 mode. Optional interpretation requires an explicit, funded read-only task.
- [x] Link a proposal to the resulting mission and later evaluate the original prediction against fresh paper evidence. Record unresolved follow-up when there is too little history. Never credit a strategy for an unobserved improvement.

Store `research_proposals` with a stable issue key, cohort and evidence versions, finding links, scope, expiry, cost ceiling, state, dismissal reason and any resulting mission ID. A new observation updates the existing issue. Append a proposal revision only for material evidence or scope changes. A dismissal suppresses repeat notices until the recorded recheck condition. Revalidate evidence, expiry and digest before conversion. A stale or withdrawn citation invalidates the proposal.

## K6. Portfolio demonstration and rollback

Expose operator-protected reads for `/api/research/observations/{id}` and `/api/research/proposals`. Use a versioned proposal command for dismissal or creating a **draft**. On the portfolio gap card show date, coverage, reliability, affected cohort, alternative explanation, contrary prior work, proposed test, cost and stop rule. Creating a draft cannot dispatch. An operator separately starts the mission under M2–M5. Preserve direct URLs, stale-state messaging and existing dashboards.

- [x] Construct independent, nearly identical and opposite paper books, changing membership, stale marks, missing fees and insufficient overlap. Add live, probation and simulated records to a fixture with identical paper inputs. The paper observations and proposal digest must remain unchanged. Use a fixture requiring two distinct eligible windows. Replay one observation twice and expect zero proposals. Advance to a second eligible window and expect one. Repeat or dismiss it and confirm no duplicate.
- [x] Add a corrected dataset or withdrawn citation and verify the old proposal can no longer be converted. With the optional portfolio integration absent, show a specific unavailable state. Keep directed missions and permitted retrieval usable.
- [x] Extend [portfolio fit](../../tests/test_portfolio_fit.py), [correlation](../../tests/test_portfolio_correlation.py) and [discovery feedback](../../tests/test_discovery_feedback.py) tests. Use [scanner observation tests](../../tests/test_portfolio_observation.py) as a separate regression check. Verify allocations, pool membership, risk settings, execution receipts, orders, strategy stages and protected usage are unchanged by observation, search and proposal creation.
- [x] Test development and packaged navigation, citation removal, keyboard dismissal and duplicate draft conversion from two tabs. Return to the original proposal after a mission. If comparable forward observations are immature, explicitly leave the prediction unresolved.

- [x] Give two profitable strategies nearly identical entries and a third distinctive coverage during difficult periods. Catch the case where either duplicate can be removed alone but removing both loses coverage. Include an insufficient-history case and a case where retaining all three is best. Verify the advice itself changes no assignments, stages, allocations or orders.

**Rollback.** Stop observations and proposal conversion first. Retain dismissals, history and decision links. Disable automatic context injection, then search if needed. Rebuild indexes from authorized records only. Preserve Brain notes and bot memory. Revalidate outstanding proposals before restoring visibility.
