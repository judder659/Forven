# Phase 4 · Brain coordination and controlled autonomy

[Five-phase plan](../agent-research-implementation-plan.md) · [Paper discovery](phase-3-memory-and-discovery.md) · [Release gate R](release-readiness.md#release-gate-r)

**Audit hold · 30 December 2026.** The [remediation pass](phase-4-remediation.md) addresses both Stop failures and the remaining [audit findings](phase-4-audit.md). Keep the pilot supervised pending independent recheck and release qualification. The checkmarks below record implementation progress.

**Operator outcome.** Delegate a bounded research decision, see exactly why it happened and stop further work without losing evidence. Directed remains the default for opted-in profiles. Autonomous applies to authorized research only. Nothing in this phase grants trading authority.

**Roster independence.** A research question belongs to the profile. Changing agents or models should preserve its controls, observations, costs and decisions. One agent may cover several steps. Several agents may qualify for the same step. When nobody qualifies, explain the gap and continue unrelated authorized work. Operators should be able to inspect Phase 3 history with every model disconnected.

**Isolated implementation · 30 December 2026.** The [shadow walkthrough](phase-4-shadow.md) remains observation only. The [delegated pilot](phase-4-pilot.md) adds local decisions, versioned authority, a separate runner and operator reporting. See the [verification record](phase-4-pilot.md#verification-boundary). Checkmarks apply to these rehearsal paths. Unchecked items still require broader implementation or acceptance evidence.

| Area | Implemented and exercised in isolation | Remaining before broader use |
| --- | --- | --- |
| B1 | Shadow receipts and a queue-only sample under the current grant. A changed schedule, route or limit stops the queued comparison. | Additional producers, sustained workload and resource baseline |
| B2 | [Eligibility and assignments](../../forven/research_missions/assignments.py), ordered alternatives, immutable initiating mode, commands and [ownership rehearsal](../../forven/research_missions/creation_owner.py). A [separate operator idea](../../tests/test_research_delegated_candidate.py) can reach a pending validation workflow once. | Custom strategy authors, competing designs, cross-process handback and an authorized end-to-end strategy commission from a gap |
| B3 | Explicit opt-in, default Directed, Assisted or Autonomous grant, exact acceptance or decline, revocation, expiry and budget checks. [Two-tab and restart tests](../../tests/test_research_delegation.py). | Wider source permissions and real paid planning qualification |
| B4 | [Recording routes](../../tests/test_research_routes.py) exercise destination, model, reservation, fallback and receipt controls. The runner uses deterministic selection with zero paid calls. | Qualified provider and reviewer access, real usage reconciliation and task-specific routing beyond this scope |
| B5 | Agents policy, worker eligibility, decisions, history, settings diff, weekly evidence and Brain questions about a linked decision. | Date-range questions, full role metrics and observed follow-up after separately authorized settings edits |
| B6 | [Paper follow-up](../../tests/test_research_delegated_paper.py), [operator controls](../../frontend/paper-research/portfolio.spec.ts), cancellation, recovery and recording fakes. | Human acceptance, independent review, locked build, 24-hour and seven-day evidence under R |

Phase 3 can preserve and inspect operator history while [S6](phase-2-experiment-review.md#s6-review-proof-and-rollback) remains open. Keep trusted publication on hold until S6 passes and the operator authorizes it. Require [K3 retrieval proof](phase-3-memory-and-discovery.md#k3-discoveries-and-retrieval-proof) before using findings for guidance or portfolio proposals. The [K6 operator exercise](phase-3-memory-and-discovery.md#k6-portfolio-demonstration-and-rollback) covers the paper observations used by the pilot. A successful assignment test changes none of those decisions.

## Work queue

| Ticket | Responsible team | Depends on | Deliverable and merge proof |
| --- | --- | --- | --- |
| B1 · Durable events | Runtime and platform | K6, M4 | Outbox and replay receipts. Crash before and after delivery, then reconcile one logical effect |
| B2 · Decisions and dispatch ownership | Brain and runtime | B1 | Match required capabilities to eligible workers, validate Brain choices and give each creation slot one owner |
| B3 · Modes and approval | Control plane | B2 | Per-profile research policy, manual review for Assisted, expiring grants, immediate stop and version checks |
| B4 · Model selection and budgets | Agent runtime | M5, B3 | Resolve a route only for steps that need a model. Prove the destination, spending bound and owner for each attempt |
| B5 · Agents and Brain integration | API and frontend | B2–B4 | One operator view across missions, evidence, costs, decisions, roles and existing tools |
| B6 · Staged rollout | QA and operator | B5 | Shadow, Assisted and isolated Autonomous proofs, handback and restart. Require R for broader use |

## B1. Deliver events and deduplicate actions

- [x] Capture mission, review, usage and paper records in the producer transaction on an opted-in rehearsal profile. Use bounded manual recovery for earlier history. Retain one immutable decision per delivered event and display failed deliveries. See [delivery tests](../../tests/test_research_outbox.py), [decision tests](../../tests/test_research_shadow_decisions.py) and [integration tests](../../tests/test_research_coordination.py).
- [x] Recheck the [supported local blocker](../../forven/research_missions/shadow_readiness.py), record [repeated creation delays](../../forven/research_missions/shadow_backlog.py) and compare admission counts on a [sanitized workload](../../tests/test_research_shadow_backlog.py). Run [scheduled reconciliation](../../forven/research_missions/shadow_clock.py) separately on an explicitly opted-in disposable profile.
- [ ] Verify additional task sources, actual worker ownership and representative sustained workloads before generalizing. Retain K6 and the release requirements before activating unattended research.

Use the [workflow inventory](operator-capabilities.md) to identify the existing owner, allowed evidence and smallest controlled comparison for each observation. Track missing capabilities as explicit gaps. An available button, service, CLI or MCP tool alone grants no permission. Promote a new subject into unattended use only after parity with the operator workflow, denial outside scope, recovery, total cost and independent review have been demonstrated.

- [x] Include persistent delays in the supported creation queue despite apparent available capacity. Check workload freshness, the effective settings revision, outages and prior experiments before proposing a change. Route a verified issue to the matching experiment type. Coalesce repeated alerts and refrain from spending when no useful test is available.

Use the Phase 1 audit log for immutable history. Store delivery attempts and leases separately so a replay never edits history. Add migrations for `research_outbox`, consumer receipts and versioned research policy. Index due deliveries, expired leases, source ID and version. Use a unique consumer and source event key. Track causation, mission, depth and a bounded retry count.

| Trigger | Deterministic response | When a Brain decision is useful |
| --- | --- | --- |
| Experiment completes | Validate evidence, classify outcome, update remaining budget | Two permitted follow-ups compete for the last slot |
| Review arrives | Apply dispositions and suppress unresolved recommendations | Credible interpretations conflict after the first response |
| Data readiness changes | Re-evaluate a specific blocker, coalesce equivalent notices | Several feasible questions compete for capacity |
| Paper gap persists | Deduplicate the proposal and check source freshness | Prioritization needs judgment and background research is allowed |
| Backlog or degradation persists | Verify effective configuration, data health and grant. Link to comparable studies or a missing replay capability | Decide whether changing a setting, changing the workload or leaving the system alone is worth testing |
| Budget hold, expiry, pause or provider loss | Stop affected work, show holds and reconcile receipts | None required for enforcement |
| Operator decision | Verify the exact version and hand the command to admission | No model may reinterpret or expand approval |

- [x] Extend the Phase 1 event history with an outbox and delivery receipts for the supported rehearsal sources. Write events alongside mission changes. For existing producers that cannot share a transaction, reconcile from persisted source IDs and versions. Begin with task completion, data readiness changes, review submission, portfolio observations, budget holds and operator decisions. Keep scanner and risk paths independent of LLM availability.
- [x] Consume shadow events with short leases, idempotency keys, bounded retries, backoff and a visible failed-delivery queue. Coalesce unchanged observations, ignore obsolete versions and cap cascades per mission. A low-frequency scheduler reconciliation repairs missed events. Replaying an event never repeats an accepted side effect.

## B2. Own the decision and the resulting work

### Assign work by capability

Start with the [operator workflow map](operator-capabilities.md). For every step, define a versioned requirement in the owning service. Record the operation, task type, allowed context, required tools and evidence, allowed effects, author or reviewer exclusions, completion check and budget. A capability describes work the agent can undertake. The service still authorizes each action.

| Operation | Current implementation | Phase 4 work |
| --- | --- | --- |
| Verify a measurement or look up permitted history | The [assessment service](../../forven/research_missions/assessments.py) reconstructs measurements from recorded sources. | Run deterministic checks directly. Resolve the caller's evidence scope before returning any citation. Do not assign a model merely to relay a result. |
| Research a question or implement a declared candidate | [Brain delegation](../../forven/agents/tools_brain.py) advertises built-in IDs. [Scheduled creation](../../forven/strategy_creation.py) binds its assigned comparison to the built-in developer and the `develop` context. | Let Brain request a capability such as research or implementation. Add a server-validated assignment for supported custom workers before offering them on that path. Preserve legacy declarations and existing coding and registration checks. |
| Execute a directed comparison | [Mission dispatch](../../forven/research_missions/dispatch.py) requires an enabled Simulation Agent and owns a dedicated task. | Keep that restriction until dispatch, author verification, leases, receipts and recovery support a different executor together. A missing executor holds only the comparison. |
| Challenge a result | The [review service](../../forven/research_missions/review_tasks.py) creates a separately funded task for the [scoped reviewer](../../forven/agents/experiment_review.py). The scripted review is observation only. | Require a qualified route, isolated evidence and authenticated separation from the author. A second name, prompt or provider alone cannot establish independence. |

- [x] Build a read-only eligibility check alongside the [roster](../../forven/roster.py) and [agent manager](../../forven/agents/manager.py). Read actual enabled identities, including custom ones. Bind supported capabilities to explicit, versioned operator choices. Reuse existing authorized bindings for the built-ins. Never infer new grants from a display name, a role description, a workspace directory or a model's assertion. Show why a step is available or held without initiating work.
- [ ] Version the [experiment declaration](../../forven/research_missions/models.py) before allowing custom authors. The current schema couples two author IDs to different authorization paths and trial limits. Separate the authenticated author from the type of work, retaining those limits. Update [author replies](../../forven/research_missions/review_author.py) and [review eligibility](../../forven/research_missions/review_protocol.py) together. Keep older declarations readable under their original rules without rewriting their digests.
- [ ] Evaluate each candidate against the exact task context, [tool and MCP grants](../../forven/agents/tool_registry.py), [ownership rules](../../forven/agents/ownership.py), mission scope, current policy, capacity and, where needed, B4 route eligibility. The registry recognizes legacy role text. Require both a supported assignment and the live tool permission. Preserve existing exclusions for retired workers, diagnosis-only tasks, stage owners, trading and approvals.
- [ ] Honor an explicit assignment first. If the pinned worker is unavailable, hold the step. Otherwise choose among authorized candidates by operator preference, available capacity and stable ID for ties. Record the alternatives and exclusion reasons. For separately authorized competing designs, freeze each branch, allocate its own trial and spending allowance against the same remaining parent limits and retain all outcomes. Repetition on the same data never produces independent confirmation.
- [ ] Give each new agent record an immutable identity distinct from its reusable name. Persist that identity, capability version, task and attempt, allowed evidence versions, authorization and spending owner in the same transaction as the assignment. Recheck the assignment on claim, resume, provider send, tool invocation and commit. Reuse [ordinary task claims](../../forven/agent_claims.py) and [mission leases](../../forven/research_missions/authority.py) in their respective paths. A changed assignment stops new effects. Reconcile any in-flight result before explicitly assigning a successor. Reusing an old ID cannot resume a deleted agent's work.
- [ ] Preserve the original attribution, review and receipts across agent or model changes. A successor receives the current authorized evidence for the new assignment in a fresh context. Keep private notes, prior sessions and cached permissions separate. If a source disappears or becomes restricted, withdraw the affected guidance even when the worker remains eligible.

### Admit the decision

- [x] For the two offline exercises and paper observation, extend the [operator-only origin](../../forven/research_missions/schema.py) and [command receipts](../../forven/research_missions/receipts.py) without changing prior intent. Preserve operator ownership and distinguish the initiating principal, evidence, policy version and grant. Derive authority on the server. Check the actual source at assignment, claim, resume and each effect. An automated worker cannot inherit a user exemption. Allow only locally authorized, zero-spend rehearsal work. Keep external dispatch disabled.
- [ ] Connect a verified paper gap to one mission, developer task, registration and [independent validation workflow](../../forven/agent_queue.py) when authorized and warranted. Keep the existing operator handoff intact. Separate permission to start research from permission to submit an eligible candidate. Test both allowed and held paths. One accepted task or workflow is still pending until its result arrives. Existing gates and promotion settings decide paper admission. No research command can grant probation or live authority.

- [ ] Resolve routine transitions deterministically. If the next step is known, run its admission checks. Ask Brain only when alternatives require judgment and an explicit spending allowance exists. Prefer clearing blockers, finishing funded work and addressing documented gaps. Rank eligible proposals using evidence quality, novelty, portfolio relevance, time sensitivity and estimated cost. Explain tradeoffs and keep an explicit allowance for exploration.
- [ ] Have Brain return a validated decision containing scope, cited evidence, alternatives, chosen action, expected information, maximum spend, stop condition and reason for declining other options. Reject invented IDs and stale inputs. Store the decision and link the resulting command, task and eventual outcome using [Brain decisions](../../forven/brain_decisions.py). Allow “do nothing” with a reason and a recheck condition.
- [ ] Audit the [scheduler](../../forven/scheduler.py), [Brain](../../forven/brain.py), worker completion callbacks and startup recovery for duplicate triggers. Assign exactly one dispatch owner per source. Keep one creation capacity calculation across mission and legacy work. When a profile transfers scheduled creation to missions, switch ownership atomically, preserve existing jobs and drain in-flight work. Never run two producers against the same slot.

Implement at-least-once delivery with idempotent effects. The pilot passes its active writer to `record_decision` so the Brain record and local research decision commit together. A crash between decision and command must resolve the committed decision before sending or billing again. Store choice, permitted action, target revision, input evidence versions, policy digest, deadline, ceiling and stop rule. Validate against the current state at delivery time. Stale or unsupported commands enter a visible hold.

The [scheduler](../../forven/scheduler.py), [Brain compatibility wrapper](../../forven/brain.py) and [CLI](../../forven/cli.py) can all reach `run_creation_cycle`. Reuse M4 ownership checks. Save the previous schedule, stop new claims for the transferred source, drain or reconcile prior work, then change the owner in one versioned transaction. A worker holding an old ownership version cannot start anything. Verify the reverse transfer. Show independent schedules in every mode.

## B3. Modes, grants and operator decisions

These are research preferences within the current system mode. Existing installations retain their current behaviour until the operator opts into mission scheduling. Show any independent legacy schedules still running and their effective permissions.

| Research preference | Can propose | Can start | When the system is more restrictive |
| ---|---|---|---|
| Directed | Operator requests only | Explicitly authorized scope | Respect all existing manual task and pause rules. Never label an autonomous follow-up as user-originated. |
| Assisted | Allowed background analysis can create proposals | Operator accepts a specific version, cost ceiling and deadline | Hold proposals or work disallowed by the current system mode. |
| Autonomous | Allowed events and scheduled reconciliation | Only within an operator-defined scope, daily and weekly caps, concurrency, permitted markets and sources, and expiry | Manual and semi-auto restrictions on autonomous hypothesis generation still apply. |

- [x] Default newly opted-in profiles to Directed. Show effective permissions and blocking reasons before activation. Apply mode changes at dispatch and call boundaries. Never equate a research decision with a trading approval.
- [x] Add an explicit research proposal type to the existing decision workflow. Bind approvals to a proposal digest, revision, budget and validity period. Reject stale decisions and any new attempt to accept an already consumed proposal. Replay the original receipt for an identical retry. A decline records scope and suppression conditions. Keep existing promotion approvals and their handlers untouched.
- [ ] Put pre-mission planning under a separate operator-set daily allowance and a parent profile spending cap. Represent paid planning with a bounded planning task and a profile reservation in the P0-07 ledger. Link subsequent missions to its decision without transferring the original charge. If absent, use deterministic proposals only. Every paid call must have one spending owner. Show planning costs alongside mission costs without summing the same receipt twice.

Persist an explicit grant with scope, allowed models and destinations, daily and weekly micro-USD and token budgets, experiment and concurrency limits, start, expiry, version and revocation time. Define UTC days and Monday 00:00 UTC weeks. Check every active limit in the M5 reservation transaction. For Autonomous work, a missing grant, missing price bound, unreadable ledger, expired validity or stricter system mode denies new automated work. Existing manual and semi-auto rules for autonomous generation remain authoritative.

Use the existing [Decisions interface](../../frontend/src/lib/components/approvals/DecisionsPanel.svelte) with a distinct research type and [control-plane handler](../../forven/control_plane/approvals.py). Assisted starts require the operator’s acceptance of one exact revision, including budget, source and expiry. Ensure generic smart approval, bulk actions, deadlines and escalation cannot start research. Reject acceptance after an amendment or invalidated citation. Repeating the same command returns its receipt. An accepted request can still be blocked by admission. Show both facts.

A stop or downgrade immediately revokes any affected pending permission. Pause queued work no longer allowed and record the reason. Do not cancel unrelated strategy workflows, reconciliation or risk protection. Re-enabling a mode grants no retroactive approval for missed events.

## B4. Route only eligible work

Route selection follows the task's requirements. A profile can use one provider throughout. Start with deterministic rules and operator preferences. Adaptive model ranking can wait for comparable evidence. No automatic escalation is required to run the earlier phases.

| Work | First choice | When further judgment may help |
| ---|---|---|
| Queue checks, arithmetic, validation and matching | Local application code | Ask a separate question about ambiguous evidence. A model answer cannot override the check |
| Classification, extraction and summaries | Structured lookup or a permitted model that fits the task | Return smaller, verifiable steps when context is limited. Hold if required or contrary evidence would be lost |
| Strategy implementation | Permitted model with the required tool support | Reproducible implementation issue within the remaining retry allowance |
| Experiment design and prioritization | Authorized model for a bounded decision | Competing hypotheses or alternative uses of the remaining allowance |
| Independent review | Separately qualified and approved review route | A missing or changed route holds endorsement. Preserve the experiment and the reason |

- [ ] Intersect the approved task routes with [connected and selected models](../../forven/model_selection.py), explicit pins, allowed data destinations and required response and tool support. Distinguish a catalog entry from confirmed access, remaining quota and a verifiable [spending bound](../../forven/agent_billing.py). A subscription label alone proves none of these. Treat missing usage as unresolved and prevent a second send until reconciled.
- [ ] Extend [model routing](../../forven/model_routing.py) with capability, data destination, context length, price ceiling and fallback constraints. Preserve explicit operator pins and disabled providers. Never send local-only data to a remote fallback. Require a fresh reservation before every alternative call. If none qualifies, block and explain.
- [ ] Log selected route, model, price version, estimated versus settled usage, failure reason and fallback count. Redact credentials and avoid copying private prompts into diagnostics. Expose a dry-run explanation for setup.

## B5. Integrate Agents and Brain

**Weekly report.** With Full Auto and an active research grant, demonstrate a week with no typed question or individual research prompts. Explain what Brain found, why it acted or waited, what changed after independent review, what it spent and what awaits action. Distinguish a proposal from an applied change and simulated benefit from observed results. For settings, show effective values, proposed edits, evidence, risks and rollback. For a portfolio change, show the original gap and subsequent paper results versus the baseline when enough evidence exists. Permit a reasoned decision to leave everything unchanged.

| Surface | Primary content and actions |
| ---|---|
| Agents overview | Current research mode, effective restrictions, remaining budget, active work, decisions and recent findings. Separate settled, reserved and unknown spend. Highlight stale data and partial outages. |
| Missions | Create from a question, existing hypothesis or portfolio proposal. Preview scope, comparable findings, allowed sources and maximum spend. Filter by status, owner, market and deadline. |
| Mission detail | Objective and current answer first. Show the next action, plan revisions, hypothesis tree, comparisons, objections, evidence timeline, costs and controls. Link tasks, saved results and Forge strategy details. |
| Discoveries | Search positive, negative, conflicting and inconclusive findings. Compare versions, flag errors and propose follow-ups with explicit changes. |
| Decisions | Reuse existing approvals. Separate research requests from trading actions. Show evidence, alternatives, budget impact, freshness and consequences. Provide a reason when a decision is no longer actionable. |
| Team and operations | Keep roster, direct chat, Runs, Schedules, Setup, toolsets and diagnostics accessible. Show which tasks each agent can cover, unfilled requirements and why candidates were excluded. Show contribution with denominators and cost coverage. Retain the existing creation funnel as a secondary view. |
| Brain | Ask questions scoped to a mission or date range. Cite permitted records and indicate unknowns. A request to act opens the same versioned command flow. Preserve working notes and decision history. |

### Integration work

- [ ] Show a settings recommendation as an exact diff with context, uncertainty, expected benefit and reversal steps. Reject stale advice if the effective baseline changed. Applying advice requires separate authorization through the existing settings service. If an operator changes it, use later permitted observations to check the prediction and flag regressions. Do not infer causality from an uncontrolled before-and-after comparison.

- [ ] Agree on paginated server projections for overview, mission detail, findings and decisions. Add typed client methods and shared Svelte stores where multiple views need the same state. Reuse the current realtime refresh and polling utilities. Use event sequence cursors to recover a disconnected view. Keep list views independent of transcript size.
- [ ] Build reusable components under `frontend/src/lib/components/agents/`. Support loading, empty, stale, missing evidence, restricted, paused, partial-cost, failed-provider and read-only states. Prevent double submits and show the authoritative result after conflicts. Keep keyboard navigation, focus restoration, accessible status labels and narrow-screen layouts.
- [x] For the isolated panel, prefer existing `/agents` query tabs with `?tab=missions&missionId=…` for detail. Preserve `/agents#decisions`, Runs, setup aliases, `/tasks/[id]`, Brain, settings and Forge deep links. Update sidebar, assistant navigation and [packaged links](../../forven/frontend_static.py) when needed. Test direct loads, browser history, in-app transitions and packaged builds.
- [x] Keep Assisted approvals scoped to the selected evidence version. Show pending, accepted, dispatched and completed separately. Confirmation dialogs must identify costs and which existing tasks may finish. Ensure that viewing a report, loading a link or refreshing a tab cannot trigger work.
- [x] Update the [user manual](../USER_MANUAL.md), [architecture](../ARCHITECTURE.md), [upgrade guide](../UPGRADE.md) and agent-facing help. Include a first mission walkthrough, spending semantics, pause behaviour, provider privacy and recovery examples.

### Measure contribution without rewarding volume

Use a fixed cohort and observation window. Display counts with denominators, unresolved outcomes, coverage and costs. Compare like assignments. Do not convert these measures into automated promotion rules or a single agent leaderboard.

- [ ] Attribute results by capability, immutable worker identity, actual model and route, effective instruction and tool versions, study type and observation window. Store version references with the run, leaving prompt content private. Split changed configurations into new cohorts. Allow an operator to trace a result to its source decisions and to see where a fallback ran.
- [ ] Count unique assignments alongside attempts, failures, repeats, valid negatives, inconclusive results and outcomes still awaiting verification. Derive cost per verified outcome from all attributable calls, including unsuccessful attempts. Show missing receipts or zero verified outcomes as unavailable. Show small or selected samples explicitly. Review these measures with the operator before considering changes to selection. A strong record never expands authority, waives qualification or certifies a strategy.

| Role | Measure to show | Guard against |
| ---|---|---|
| Brain | Questions resolved within scope and budget, unresolved blockers and time to decision | Counting cancelled or unsupported conclusions as success |
| Researcher | Cited findings reused by later independent work, duplicate questions avoided | Treating repeated summaries as independent confirmation |
| Scientist | Declared comparisons completed, controls missing, revisions after first preview | Hiding inconclusive or failed attempts |
| Engineer | Faithful implementations, parity checks passed and defects per reviewed implementation | Rewarding registrations alone |
| Skeptic | Verified material defects per reviewed experiment, dismissed objections and unresolved concerns | Rewarding objection volume |
| Portfolio research | Predictions evaluated against mature forward cohorts and unresolved follow-up | Crediting a simulated gain as observed |
| Risk Manager | Confirmed incidents, time to detection, false alarms and unassessed periods | Counting missing monitoring as an incident-free interval |

Use `GET /api/research/policy` for the saved and effective mode, blocking reasons, legacy ownership and current limits. Use a version-checked operator mutation for grant, revoke and mode changes. A read-only decision detail links event → evidence → authorized command → task → model call → outcome. Keep the source policy and route explanation alongside costs. Use a dry-run policy view to explain the effective mode without advancing any queue. Restrict chat to authorized mission IDs or date ranges and return citations. A request to do work opens the same confirmation flow.

## B6. Rollout and exit tests

### Roster and model acceptance tests

Use the same fixed problem, fake providers and immutable receipts across the following isolated profiles. Compare the surviving citations, dispositions, reservations, effects and reasons for holds. Extend the existing [toolset](../../tests/test_agent_toolsets.py), [retirement](../../tests/test_retired_agent_history.py), [dispatch](../../tests/test_research_mission_dispatch_runtime.py), [review isolation](../../tests/test_research_review_boundaries.py) and [accounting](../../tests/test_agent_billing.py) fixtures.

| Fixture | Required result |
| --- | --- |
| No enabled model, missing Simulation Agent and an existing comparison | Authorized history remains readable. The next comparison shows the missing executor. No model request, task, charge or publication occurs on read. |
| One provider and one worker allowed to research and implement | Two scoped assignments share only permitted evidence. The author cannot act as independent reviewer, resolve a material objection on its own work or approve its own proposal. Without an independent route the review stays pending. |
| Custom worker, renamed built-in and a worker named `skeptic` | Only enabled, explicitly eligible assignments proceed. Neither renaming the worker nor editing its role description grants a new research assignment. Only the authenticated author can answer in that capacity. The ordinary worker never receives the privileges of the scoped reviewer. |
| Multiple eligible implementers with one slot, then separately funded parallel designs | The first run has one owner after concurrent claims. The second records each declared branch and all costs and losses. No branch exceeds shared limits. |
| Agent disabled, replaced under the same ID or stripped of a grant mid-task | Block the old claim before the next effect, settle late usage once and retain the original attribution. Authorized unrelated work continues. No replacement inherits a checkpoint or citation permission. |
| Changed model, inaccessible subscription or unpriced fallback | Recheck data destination and authorization. No silent substitution or duplicate spend. Replacing the reviewer requires new qualification. Historical evidence retains its original attribution. |

### Operating modes and recovery

- [ ] Exercise the [unattended scenarios](release-readiness.md#proposed-pilot-schedule) on isolated replays first. Include a real gap, an apparent gap caused by missing data, redundant strategies and a slow queue. Test version changes, expired authority, uncertain charges, an operator stop and an unresolved objection. Hold the affected work and explain why. An approval for one action cannot authorize another. Compare decisions and interventions with the existing scheduler under the same limits.

| Stage | Preconditions and experiment | Go or hold |
| --- | --- | --- |
| Shadow | Replay sanitized events and fixed model outputs alongside the legacy scheduler. Do not contact providers, create work or move ownership | Compare decisions, suppressed duplicates, cost projections and unexplained differences. Investigate every permission or evidence mismatch |
| Assisted | Explicit opt-in on an isolated profile. Accept, reject, expire, edit and replay proposals across two tabs | Zero starts without a valid decision. One current acceptance yields at most one admitted mission |
| Isolated Autonomous | Use recording fakes and a deliberately small, expiring grant. Simulate event bursts, clock rollover, lost callbacks, provider failure and mid-decision mode changes | No duplicate spend, unapproved source, self-triggered loop or work past expiry. Idle periods generate zero orchestration model calls |
| Broader use | Submit the tested scope to [R](release-readiness.md#release-gate-r) and obtain explicit profile opt-in afterwards | Reconcile the actual candidate’s evidence and limits. Leave the mode off on all other profiles |

- [ ] Crash before event commit, after lease, between decision and action and after action before acknowledgment. Replay missing, duplicate, stale, out-of-order and burst events. Two consumers, a legacy scheduler, a simultaneous CLI request for the last creation slot and a restarted worker must respect the same capacity and produce one authorized effect per logical command. An exhausted retry enters a visible failed-delivery queue. Redelivery requires current authority.
- [ ] Cross midnight and week boundaries with an unknown call. Disable a provider, withhold usage, switch into manual mode during planning and revoke authority at claim. Test local-only configuration with every remote fallback disabled. Reconcile all receipts to the correct spend owner. Verify queue draining and bounded recovery traffic.
- [ ] Extend [decision wiring](../../tests/test_brain_decision_wiring.py), [retry recovery](../../tests/test_brain_retry_recovery.py), [scheduler contention](../../tests/test_scheduler_writer_contention.py), [smart approval](../../tests/test_smart_approval.py), [mode restrictions](../../tests/test_system_mode_semi.py), [routing updates](../../tests/test_model_routing_updates.py) and [provider health](../../tests/test_agent_provider_health.py).
- [ ] From a new profile complete the [shared mission](../agent-research-implementation-plan.md#one-question-to-carry-through-the-five-phases) with keyboard-only navigation. From an upgraded one follow an objection to source, inspect a legacy task, reject a stale approval and disable missions. Test [linked navigation](../../frontend/e2e/recallLinks.spec.ts) and [operator safety](../../frontend/e2e/operatorSafety.spec.ts) in both builds.
- [ ] Record decisions, jobs, outstanding holds, queue age, missed events, delivery failures, late usage, provider fallbacks and ownership changes. Compare resource use to the Phase 1 baseline. Include the rescue rehearsal and the [integrated paper exercise](release-readiness.md#proposed-pilot-schedule) in the release record.

**Rollback.** Revoke autonomous starts, disable the consumer and new paid planning, reconcile leases and side effects and restore the prior schedule only after the ownership transfer is safe. Keep decisions, evidence and read-only status accessible. Fall back to Directed under explicit consent. Verify no missed event starts work on recovery. Follow [the full containment sequence](release-readiness.md#containment-and-rollback) for wider issues.
