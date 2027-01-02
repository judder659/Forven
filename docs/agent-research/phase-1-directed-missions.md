# Phase 1 · Directed missions

[Five-phase plan](../agent-research-implementation-plan.md) · [Entry gate D](../phase-0-implementation-plan.md#development-gate-d) · [Next phase](phase-2-experiment-review.md)

**Operator outcome.** Start a bounded question from Agents, walk away, restart midway and get a reliable answer even when no candidate merits registration. Begin with one local paper comparison and a fake provider. Every subsequent capability uses the same admission and accounting path.

**Pilot status · 30 December 2026 UTC.** The offline paper comparison is implemented and defaults to off. See [pilot evidence and the operator exercise](phase-1-pilot.md) and the [runtime trace and supported providers](phase-1-runtime.md). A checked item below covers the implemented Directed scope. Maintainer sign-off, the human exercise and release qualification remain separate decisions.

## Work queue

| Ticket | Responsible team | Depends on | Deliverable and merge proof |
| --- | --- | --- | --- |
| M1 · Characterize current behaviour | Runtime and QA | D | Trace one unlinked idea through submission, claim, first call, effect and recovery. Record which routes can enforce limits |
| M2 · Durable mission records | Platform | M1 | Additive migration, transitions and replay-safe command receipts. Fresh, upgraded and re-opened databases agree |
| M3 · Freeze a comparison | Research | M2 | One matched comparison with a fixed disproof rule. An undeclared preview fails before any engine work |
| M4 · Own each dispatch | Runtime | M2, M3 | One transaction links the authorized step to one task. Duplicate starts and legacy scheduler contention produce one owner |
| M5 · Reserve and reconcile usage | Runtime and accounting | M2, P0-07 | Profile and mission caps hold on the last concurrent slot, fallback, timeout and restart |
| M6 · Execute and recover | Research and runtime | M3–M5 | A negative result closes without registration. A separate authorized handoff reuses the canonical workflow after a crash |
| M7 · Operator controls | API and frontend | M2 for contract, M6 for end-to-end | A keyboard user can start, inspect, pause, resume, stop and reconcile a mission on both builds |
| M8 · Pilot decision | QA and operator | M7 | Fault matrix, disabled-path comparison, recovery rehearsal and revised remaining estimate |

M3 and M5 share the migration. Only the offline test provider is admitted for a directed comparison. Operator authorization protects both the records and the commands. The table below describes the planned data model. See the [installed schema](../../forven/research_missions/schema.py) for actual names and constraints.

## M1. Trace the seams first

Capture operator ideas, outside sources, autonomous discovery, paused queues and existing developer tasks as compatibility fixtures. Trace [idea submission](../../forven/routers/ideas.py) → [strategy creation](../../forven/strategy_creation.py) → [task assignment](../../forven/brain.py) → [task storage](../../forven/db.py) → [worker](../../forven/agents/runner.py) → [execution state](../../forven/agents/execution_state.py). Include [manual resume](../../forven/task_progress.py), late Brain callbacks and [candidate handoff](../../forven/agent_queue.py).

Document the maximum billable input, output, retries, extras, timeout control, receipt IDs, tool behaviour and reconciliation support for each configured provider family, including streaming and CLI subprocesses. Seed a fake for each capability class. Start with a bounded path. Show an explicit unavailable reason for any other path.

## M2. Storage and commands

- [x] Create a focused `forven/research_missions/` package. Put schema installation in a new named migration in [migrations.py](../../forven/migrations.py). Use typed models, absolute imports, UTC timestamps and server-generated stable IDs. Keep new relationships additive so historical rows remain valid.
- [x] Add the Phase 1 records below. Leave later migrations to the owning phase. Reuse canonical keys internally and resolve display IDs at API boundaries. Use typed link tables where several targets are possible.

| Phase | Record | Minimum persisted information and constraints |
| ---|---|---|
| 1 | `research_missions` | ID, objective, origin, scope, source permissions, owner, state, reason, version, deadline, budget, timestamps, summary and stop reason. Retain prior versions in the audit history. |
| 1 | `research_experiments` | Mission and hypothesis IDs, revision, parent experiment, planned comparison, frozen plan digest, cutoff, state and conclusion. Unique revision per experiment lineage. |
| 1 | `research_attempts` and task links | Experiment, step, attempt number, dispatch key, task ID, role, start/end, status and failure class. Allow mission-level planning without a hypothesis. One spending owner per task. |
| 1 | `research_evidence` | Typed references to source records, data manifests, code and parameter versions, run IDs, strategy and workflow IDs, scope, as-of time and visibility. Preserve a missing-reference reason if a source becomes unavailable. |
| 1 | `research_reservations` | Unique call or experiment key, mission, task, route, price basis, maximum reserved, settled usage, provenance and reconciliation state. Store money in integer micro-USD. |
| 1 | `research_events` | Immutable sequence, mission, actor, command ID, prior/new state, reason and bounded payload. One command can emit several ordered events. Index mission/sequence and task lookups. |
| 1 | `research_commands` | Request digest, actor, operation, target, expected version and response. Unique key per actor, operation and target, including a stable ID for create. Index active missions by state/deadline. |
| 2–4 | Reviews, findings, portfolio observations and event deliveries | Separate records keyed to the same IDs. Add each migration with its owning phase. Avoid copying transcripts, raw tool inputs, credentials or market series into the event history. |

### State model

| State | Permitted behaviour |
| ---|---|
| `draft`, `proposed` | Edit scope and estimates. A proposal needs a valid start decision before work begins. |
| `active` | Dispatch only eligible steps. An accepted task is pending until its output and evidence are verified. |
| `paused`, `blocked`, `awaiting_decision` | Stop new work. Record actor, reason, outstanding calls and exact resume condition. Revalidate permissions, scope, expiry and remaining budget on resume. |
| `completed`, `cancelled`, `expired`, `failed` | No further dispatch. Keep receipts and allow late settlement. A follow-up gets a linked new mission. Reserve failure for unrecoverable operational errors. |

- [x] Implement version-checked commands in a single service. Phase 1 allows operator decisions through the API. Future Brain and scheduler decisions must use that same service. Repeating a command with the same key and payload returns the original receipt. Reject altered reuse and stale versions with a conflict and current state.
- [x] Track experiment progress separately through planned, declared, running, review and closed, with blocked and cancelled branches. Record the scientific conclusion separately as supported within scope, contradicted, inconclusive or untested. Retain specific causes such as data gap, implementation defect, timeout, insufficient observations or measured failure. A gate failure alone cannot disprove a mechanism.
- [x] On pause, block new claims and effects immediately and suspend running work at the next safe boundary. On cancellation, cancel unclaimed mission work through supported queue controls, request cooperative stop for owned running work and show pending stops. Keep the absolute deadline running while paused. Budget exhaustion blocks new paid work and allows a deterministic partial report. Extending limits requires an explicit versioned operator action before expiry.

### Command behaviour

| Command | From | Result and safeguards |
| --- | --- | --- |
| Create, edit | New or draft | Store the authorized request. Reuse the same receipt after a lost response. A draft has no dispatch rights |
| Start | Draft or accepted proposal | Validate current version, scope, enabled capability and budget. Enter active once. A missing prerequisite blocks before paid work |
| Pause, resume | Active, then paused or cleared block | Pause stops new effects immediately. Let in-flight work settle. Resume rechecks policy and the absolute deadline. A resolved blocker alone cannot revive cancelled work |
| Amend | Nonterminal, unexpired | Require a versioned operator decision. Preserve history. Changing the scientific question creates a linked experiment revision. A lower cap freezes new work if already committed usage exceeds it |
| Cancel, expire | Nonterminal | Revoke new claims, retries and effects. Show outstanding calls and accepted validation work. Settle late receipts without reopening |
| Close, fail | Active or blocked under a recorded stop rule | Produce a deterministic final or partial report. Operational failure and scientific conclusion are separate fields |

Persist command digest, authenticated actor, expected revision, event and response together. Scope the idempotency key to profile, actor, operation and target. Bind the create payload to its submission ID before a target exists. Authenticate and check visibility before returning an old receipt. Check key reuse before rejecting a stale version on an identical successful replay. A changed payload with a reused key or a conflicting new command returns a conflict with the current permitted state. Revisions never overwrite prior evidence.

## M3. Freeze the comparison before a preview

1. Accept the plain-language objective, source policy, active markets and intervals, deadline and four explicit limits. Resolve a local strategy or rule definition and its data manifest. Confirm scope with the operator at start. Only a permitted planning step may run before declaration. It has the same metering rules as execution.
2. Persist the hypothesis ID, precise claim, matched control, eligible dates and cutoff, causal input times, code or rule digest, parameters, data digest, costs, primary metric and units, minimum sample, disproof and stop criteria. Record authored and frozen timestamps, allowed variants and visible prior evidence IDs. Canonicalize once and make the frozen version immutable.
3. In [strategy creation](../../forven/strategy_creation.py), the existing `require_declared_idea` checks discovery assignments when they have a plan. Require a mission declaration independently for mission-linked work. Enforce it on [tool calls](../../forven/agents/tools_backtesting.py), preview, optimizer, registration and the actual write boundary. Validate the bound scope again at use. Deny unsupported routes and ad hoc variants.
4. Start with the [existing paired comparison](../../forven/creation_experiment.py) and `without_entry_filter` for a valid AND rule with the declared filter last. Verify the generated difference. When that control cannot represent the claim, block with a reason. Match all other inputs. Reuse [preview digests and trial counting](../../forven/creation_trials.py). A declared revision consumes one experiment at first execution. Infrastructure retries retain their attempt history and all real call and trial costs.
5. Record every attempt, including failed builds, cancellations, data gaps and negative results. A material scientific change requires a linked revision with new authorization where necessary. Never rewrite the original test after seeing the result.

| Observation | Scientific conclusion | Mission behaviour |
| --- | --- | --- |
| Valid comparison meets its predeclared criterion | `supported_in_scope` | Report exact scope and uncertainty. No automatic promotion |
| Adequate comparison meets the disproof condition | `contradicted` | Close successfully when the stopping rule is met |
| Valid run with too few observations or no decisive outcome | `inconclusive` | Explain the limitation and stop or request a permitted follow-up |
| Missing data, invalid implementation or no valid comparison | `untested` | Record the cause. Block recoverable work or close with an explicit partial report |

## M4. One owner from the first mission

Extract a connection-aware admission helper from `assign_task_direct`. Keep its approval, terminal strategy, protected-task and ownership checks. The new service must not bypass them by calling `create_task_container` in isolation. Use an explicit comparison task type for research previews. Keep `generate_strategies` and `develop_candidate` for actual registration work. The [runner](../../forven/agents/runner.py) nudges those task types to register and treats missing registrations as incomplete. The comparison type instead requires a valid two-leg receipt or a classified block.

1. In one short `get_db_immediate` transaction, recheck mission version, source, lease, system mode, deadline, remaining capacity and immutable plan. Claim a unique logical step keyed by mission, experiment revision, step and variant. Persist the task link, attempt, reservation where applicable and event in the same transaction. Return the previous receipt for an identical retry. Roll back on an unrelated deduplication match.
2. Preserve [existing creation semantics](../../forven/strategy_creation.py). Operator ideas currently bypass the automatic daily creation count. Keep unlinked operator behaviour intact. Mission limits always apply. Autonomous creation still consumes its daily allowance. Share capacity with existing work and enforce every applicable registration, provider and global limit. Apply the same capacity check inside `run_creation_cycle` for the scheduler, Brain compatibility wrapper and [CLI](../../forven/cli.py) `evolution ideate` path. Do not relabel automated tasks as user submissions or add another periodic creation loop.
3. Check the durable mission link when claiming work, resuming a checkpoint, retrying, using a tool or handing off a candidate. A stale lease cannot commit a result. A valid late usage receipt can still settle. Prevent direct task resume and callbacks from bypassing a stopped mission. Unrelated tasks must remain unaffected.

## M5. Reservation and settlement

Measure legacy, direct, CLI and streaming routes against the same enabled profile caps. Use the profile call identity from P0-07 and a mission allocation against that same receipt. Store money in integer micro-USD and count both input and output tokens. Keep one spend owner per call. The original profile daily guard treats zero as disabled. An explicitly zero mission dollar allowance permits only verifiably free tasks. Missing required mission limits fail validation.

1. **Reserve before contact.** Check `settled + outstanding + requested maximum ≤ limit` for each enabled monetary and token window in one immediate transaction. Include billable extras, planner, retries, fallbacks, summaries and future review. Compute timeouts from [work budgets](../../forven/work_budget.py) and the remaining deadline. Recheck permission before sending. If pricing or an enforceable bound is unavailable, decline the route.
2. **Record dispatch.** Persist the attempt key and state before contacting the provider. Never hold a database write lock across a network call. Use a provider idempotency key where supported. A second attempt gets its own reservation after the previous attempt is safely resolved. If a provider response is ambiguous, block automatic retry and fallback. Disable invisible retries or include their worst case. Reliable proof of no dispatch can release a reservation.
3. **Settle once.** Extend `record_response` to use the preassigned request identity. Write [priced usage](../../forven/cost_pricing.py), the `agent_model_calls` receipt, reservation update and daily projection exactly once in a single transaction, before further tools. An identical duplicate returns the receipt. Conflicting usage goes to reconciliation. Keep reported, calculated, estimated, unknown and verified-free amounts distinct.
4. **Handle ambiguity.** If a response is lost or usage cannot be confirmed, keep the maximum outstanding. Require a provider receipt or reviewed resolution. Preserve the original UTC budget window and show late reconciliation separately. Do not release funds at midnight or because a lease expired. Record an actual overrun and suspend further requests. A missing charge is never a recorded zero.
5. **Test the arithmetic.** With a $10 mission cap, $7 settled and $2 outstanding, two simultaneous requests for $1 can win only one reservation. Settle the winner at $0.60 twice. The result must be $7.60 settled, $2 outstanding and $0.40 available. Repeat independently for tokens, experiment count, a tighter profile limit and a day boundary.

## M6. Run and recover

Use Python for readiness checks, paired evaluation, outcome classification and partial reports. Save both leg IDs, execution inputs, selection end and trial counts. The existing `market_test` requires a complete 210-bar warmup and funding coverage. Supply both in the fixture. Predeclare both normal and doubled-cost scenarios and the early and later partitions. Use the later normal-cost difference as primary and retain the other measurements as diagnostics. Save the permitted preview receipts explicitly because this helper runs without persisting a legacy result. A preview is research evidence only. If a candidate is explicitly in scope, the existing developer, registration checks and [canonical queue](../../forven/agent_queue.py) own the handoff. Retain strategy, workflow and gate-report IDs. An accepted queue request is pending. Never start a second workflow to resolve an unknown response.

| Interruption | Required restart behaviour |
| --- | --- |
| Before task transaction commits | No visible partial task or consumed capacity. Retry the same logical command |
| After task commit, before claim | Recover the existing link and lease. One worker proceeds |
| After possible provider send, before receipt | Retain the reservation, block blind replay and show reconciliation required |
| After model usage or tool effect, before checkpoint | Reuse the receipt and reconcile the exact effect. With no proof, block the step |
| After handoff, before mission summary | Resolve existing workflow and strategy IDs. Rebuild the summary without a paid call |
| After stop, expiry or feature disable | Deny new mission work even via manual resume. Settle late receipts. Leave previously accepted independent workflows and protection intact |

## M7. Operator controls

Add a thin operator-protected router in `forven/routers/research_missions.py`, register it in [api.py](../../forven/api.py) and expose typed calls in `frontend/src/lib/api/researchMissions.ts`. Use `require_operator_access`, the same dependency as [Agents](../../forven/routers/agents.py). Add a small opt-in Missions section to Agents with a create form, status, timeline, remaining limits, pause, resume, cancel and linked run details.

| Proposed API under `/api/research` | Contract |
| ---|---|
| `POST /missions`, `GET /missions`, `GET /missions/{id}` | Validate scope and budgets, return IDs and versions, filter by state, paginate by stable cursor. Reads never dispatch. |
| `POST /missions/{id}/commands` | Accept start, pause, resume, cancel and explicit budget amendments. Require expected version, idempotency key and reason for material changes. |
| `GET /missions/{id}/events`, `GET /experiments/{id}` | Return ordered receipts, permitted evidence, attempts, usage and unresolved work. Provide a cursor for reconnects. |
| Later extensions | Add findings search, review detail, observation detail, proposal decisions and routing explanations as those services ship. Keep mutations audited and operator-protected. |

Bind `/agents?tab=missions&missionId=…` to the selected record. Update `normalizeTab`, cleanup in `go` and setup dirty-state protection. Keep `/agents#decisions`, Runs, agent setup, tasks and Forge links intact. Show current answer, sample, control, all attempts, plan version, budget available versus pending, unresolved effects and next action. On a stale edit reload state and require fresh intent. Reconnect by event cursor. Never repeat a mutation on refresh.

## M8. Directed pilot decision

- [x] Add [mission command](../../tests/test_research_mission_commands.py), [provider](../../tests/test_research_mission_budgets.py), [restart](../../tests/test_research_mission_recovery.py) and [API tests](../../tests/test_research_mission_api.py). Exercise the same boundaries as the existing [migration](../../tests/test_migrations.py), [creation](../../tests/test_strategy_creation.py), [recovery](../../tests/test_agent_recovery.py), [token budget](../../tests/test_agent_token_budget.py), [tool ledger](../../tests/test_agent_task_tool_ledger.py) and [handoff](../../tests/test_agent_registration_handoff.py) suites. Include unauthorized routes and a cross-profile ID collision.
- [x] Run the [shared fixture](../agent-research-implementation-plan.md#one-question-to-carry-through-the-five-phases) and all M6 interruptions. Repeat start, pause during a tool call, expire while paused, inject missing prices and race the last slot. Require zero duplicate effects, unrecorded attempts, unaccounted calls or protected counter changes. Demonstrate the difference between completed, pending and blocked.
- [x] Add typed-client, component and [Playwright](../../frontend/e2e/research-missions.spec.ts) tests for lost responses, two tabs, keyboard use, narrow layouts, direct links and unlinked tasks in development and packaged builds. Confirm a report remains readable after provider loss.
- [ ] Have the operator identify the claim, comparison, outcome, spend, pending work, stop reason and next decision without reading a transcript. Record supported provider paths, elapsed repair effort and remaining uncertainty before Phase 2.

**Rollback.** Shut off mission starts and claim eligibility, then hold paid requests and new tool effects. Drain or reconcile the active receipts. Keep mission history readable and existing schedules untouched. Show that a regular idea can still run under its original policy. Re-enable in Directed mode deliberately. Follow the [recovery procedure](release-readiness.md#containment-and-rollback) for binary or database rollback.
