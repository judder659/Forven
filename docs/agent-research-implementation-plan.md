# Forven research missions and agent redesign

**Reviewer update · December 30.** [GPT-6.2 Sol](agent-research/phase-5-sol.md) passed all 24 labeled synthetic reviews, three supplemental design cases and the subscription recovery rehearsal. The measurements-only arm passed 22 of 24. Trusted publication and unattended commissioning remain on hold.

**Implementation plan · 30 December 2026 UTC · Phase 5 supervised paper rehearsal · Paper by default**

**Native mainnet follow-up.** The [native service](agent-research/mainnet-research.md) checks mainnet receipts and repeated paper issues. An investigation grant adds one fresh-week comparison and a summary for scheduled Brain cycles. It is off by default. Independent review, commissioning and trading authority remain unchanged.

**Phase 5 handoff remains on hold.** The [latest evidence and outstanding work](agent-research/phase-5-handoff.md) update the earlier snapshots below. An isolated paper installation can run the coordinator alongside its normal services. Separate permissions allow one fixed local study after either a confirmed BTC overlap or a persistent gap in range entries. The earlier [Luna evaluation](agent-research/phase-5-oauth.md) failed on two distinct panels. The proposed strategy stays on hold. The [six-queue study](agent-research/phase-5-settings.md) supports retaining the current setting. Sustained release checks remain open.

**Before Phase 5.** The [goal-by-goal verification and replay](agent-research/local-handoff.md) found that a paper observation could complete without a prompt. Independent review, commissioning a candidate from that observation and running the coordinator alongside normal local services were open.

**Goal for Full Auto.** Let the operator give Forven a question or delegate research within a budget and deadline. With a valid autonomous research grant, Brain should identify a problem, commission a test, request independent review and decide what deserves further work without a prompt for each investigation. A week later the operator should see what changed, what the evidence supports, what it cost and what still needs a decision. See the [walkthrough goals](agent-research/phase-1-pilot.md#try-the-comparison).

Any operator workflow can raise a research question. Start with a strategy comparison and a settings experiment in Phase 2. Add paper portfolio comparisons in Phase 3 and unattended coordination in Phase 4. Use the same evidence and spending rules throughout. Research permission alone grants no authority to change operational settings, retire strategies, allocate capital or trade.

**Current status.** The [Phase 2 pilot](agent-research/phase-2-pilot.md) supports two fixed studies and a scripted review. Both switches default to off. The [independent audit and Skeptic decision](agent-research/phase-2-audit.md) supersede the original queue and sample-size results. Keep the current admission limit on this evidence. A separate offline evaluation produced eight usable reviews out of 24 with check labels. That candidate failed qualification. No operator model is assumed. The [workflow map](agent-research/operator-capabilities.md) lists what each role can inspect, test, propose or change.

**Phase 3 operator workflows are implemented for isolated paper use.** [Discoveries](agent-research/phase-3-pilot.md) supports private study and reference imports, conflicts, prior evidence, corrections and version history across roster changes. The [paper portfolio exercise](agent-research/phase-3-verification.md) covers observation, a persistent gap, dismissal or a linked draft and a fresh forward check. The [Phase 3 remediation record](agent-research/phase-3-remediation.md) covers the revised paper evidence, recovery and withdrawal checks. These features default to off. Proposal commands require the separate control-plane rehearsal. [Agent guidance](agent-research/guidance.md) and trusted publication remain disabled pending S6. No unattended starts. The [Phase 0 development decision](phase-0-implementation-plan.md#development-gate-d) still needs maintainer sign-off and the [Phase 1 human exercise](agent-research/phase-1-pilot.md#try-the-comparison) remains open. Preserve those decisions separately from test results. The [December audit](audits/phase-0/README.md) remains a snapshot based on `4781bd38`. The release recommendation remains **hold**.

**Phase 4 has an [isolated paper pilot](agent-research/phase-4-pilot.md).** The [remediation record](agent-research/phase-4-remediation.md) covers all 13 [audit findings](agent-research/phase-4-audit.md). Keep unattended use on hold pending independent recheck and release qualification. [Shadow replay](agent-research/phase-4-shadow.md) only records observations. A separate opt-in adds expiring grants, Assisted decisions, offline Autonomous comparisons and a weekly report. The foreground runner can follow a repeated paper issue without a prompt. New strategies still require separately authorized work. Independent review, trusted retrieval, live model routing, broader creation ownership and the [release exercise](agent-research/release-readiness.md) remain open.

## The same research system for different rosters

A profile owns its research questions, attempts, measurements, review decisions and spending receipts. Replacing an agent, changing providers or disconnecting every model must leave that record usable. Keep reproducible calculations, permissions, limits and lifecycle decisions in Forven. Use a model where a task calls for judgment. An approved deterministic step can run without funding an extra model call. Existing worker and task permissions still apply.

1. **Describe the work first.** State the capability needed, allowed inputs, evidence to return, maximum spend, deadline and who may verify the result. The role names below describe today's implementation. One person can configure a single agent for several permitted roles, several agents for one skill, or custom agents. Keep proposing, measuring, challenging and authorizing distinct in the record.
2. **Use the available roster.** Check actual enablement, grants, task context, permitted tools, source policy and cost coverage. A saved provider connection or catalog entry cannot establish entitlement, budget or competence. A missing capability holds only the affected step. Record a clear reason and recheck condition. Never silently change provider, widen permissions or allow an author to approve their own evidence.
3. **Preserve knowledge across changes.** Anchor each version to its experiment and evidence. Record the responsible principal and effective configuration at the time. Changing an agent's name, model, role or availability cannot rewrite prior work or transfer a reviewer's qualification. A model swap leaves old results reviewable and requires new qualification where the decision depends on that model.
4. **Learn from comparable outcomes.** Track valid implementations, repeated ideas, verified objections, false alarms, decision changes, follow-up results and total cost per useful result. Include failed attempts and shared studies in the denominator with explicit deduplication. Separate missing data and provider failure from measured performance. Show sample size and uncertainty within each task class. Keep these measures observational until a comparison justifies changing assignments.

Phase 3 proves that retained evidence survives a roster change. Phase 4 implements capability-based assignment, bounded fallback and accountability. Adaptive model selection remains optional. No specific provider, paid plan, number of agents or fixed percentage of premium calls is a prerequisite for Phase 3.

## What should improve during a week away?

| What Brain observes | What it should investigate | What the returning operator should see |
| --- | --- | --- |
| A market condition has persistent weak coverage | Check data health, look for contrary evidence, design a candidate and compare it to the existing paper book | The gap, proposed mechanism, rejected ideas, remaining uncertainty and exact validation or paper status of any new candidate |
| Several strategies make the same bets | Compare keeping all, removing each one in turn and removing a group on the same dates, costs and exposure | Which strategy contributes distinct coverage, whether removing any helps and a reason to keep all when warranted |
| Research has a persistent backlog | Compare effective settings on matched workload recordings and measure useful output, cost, failures and delayed scans | The exact proposed change, evidence, side effects, reversal steps and whether it helped on later workloads |
| Another operator workflow shows a problem | Look up its service and permissions in the map. Reproduce it with permitted local data, recordings or simulation. Declare what could disprove a proposed improvement | A measured result or the specific missing capability, input or permission. A limitation can be a useful outcome |

Phase 2 supplies comparison and review. Phase 3 adds memory, evidence about portfolio gaps and proposals. Phase 4 adds unattended selection, deduplication and follow-through. Entry into paper or subsequent progression requires the ordinary lifecycle and its own authorizations. A week with credible rejections and no new deployment can be the right outcome. Claim an improvement only after comparing with the prior baseline on new evidence.

## Delivery order

This is the implementation sequence for the redesign. Each linked chapter contains the work queue, implementation points, fixtures, exit criteria and rollback. The earlier six-phase outline is folded into these five phases. Ship the operator controls alongside each capability.

| Phase and work queue | Operator demonstration | Entry | Engineering effort |
| --- | --- | --- | --- |
| [0 · Foundation and correctness](phase-0-implementation-plan.md) | Trace a paper result to the right run, reconcile costs and see a safe stop on unknown spend | Audit and isolated export | 3–5 weeks |
| [1 · Directed missions](agent-research/phase-1-directed-missions.md) | Run a predeclared comparison, interrupt it, restart and explain a negative result without opening a transcript | Development gate D | 3–5 weeks |
| [2 · Experiment design and independent review](agent-research/phase-2-experiment-review.md) | Review a strategy and a settings experiment. Show how an independent objection affected the conclusion | Directed mission proof | 3–4 weeks |
| [3 · Research memory and portfolio discovery](agent-research/phase-3-memory-and-discovery.md) | Inspect prior comparisons across roster changes, then use vetted evidence to investigate a paper gap or potential overlap | History and paper rehearsal only. S6 before trusted publication, then retrieval proof before general proposal activation | 3–5 weeks |
| [4 · Brain coordination and controlled autonomy](agent-research/phase-4-coordination.md) | Trace work from an observed problem to a verified decision without a typed question. Show Assisted approval and stop autonomous work | Reviewed findings and read-only proposal proof | 4–6 weeks |

**Planning assumption.** Allow 16–25 engineer-weeks for the five phases with one engineer familiar with Forven, including tests and the UI in each phase. Reserve a further 2–4 engineer-weeks for the first [release qualification](agent-research/release-readiness.md) and cross-platform remediation, depending on findings. These are provisional work estimates. Revisit the Phase 2 estimate after measuring the first settings replay, operator workflow inventory and independent model review. The current estimates predate that scope. They exclude waiting for policy decisions, hardware, fresh observations and sustained runs. Some qualification work can overlap development. The earlier 9–14 week target would require evidence of substantially less work.

Re-estimate at the first policy and failure review, after the first crash-safe comparison and before enabling background decisions. Count open failures by verified cause, supported provider paths by enforceable limits and unresolved data dependencies by owner. Record actual effort and remaining uncertainty. Do not turn the date into a reason to accept weaker evidence.

## Two separate readiness decisions

| Decision | When it applies | Required proof | Authority granted |
| --- | --- | --- | --- |
| [D · Development readiness](phase-0-implementation-plan.md#development-gate-d) | Before building and running the integrated mission pilot | Reproducible, passing scoped candidate, safe evidence and accounting, reviewed policy disposition, restart and isolation tests | Opt-in research in disposable paper profiles only |
| [R · Release readiness](agent-research/release-readiness.md#release-gate-r) | Whenever a candidate will ship, including an early Directed-only release, and before broad autonomous use | Exact revision, supported builds and routes, recovery, official 24-hour soak and proposed seven-day integrated paper exercise | A release recommendation for the tested scope, subject to release-owner approval |

Each phase has its own demonstration before proceeding. Passing D does not authorize distribution. Passing R never enables a mode. Each operator must choose the mode and limits for their profile. A candidate with new autonomy code needs its own qualification before broader activation. Live activation, exchange changes, risk widening and extra holdout use remain separate decisions outside this plan.

**First checkpoint.** In the first one to two weeks, aim to freeze the candidate inventory, establish a disposition for the four policy questions, reproduce failures by cause and demonstrate the first portfolio fixes with recording fakes. If a policy widening is undecided, exclude it from the proposed baseline and prove the retained behaviour. If isolation cannot be demonstrated, keep D on hold. Give the operator a revised estimate with the evidence.

## One question to carry through the five phases

Use the same isolated fixture in every chapter. All limits, observations and numbers in this example are synthetic. They are neither defaults nor production thresholds.

> Does adding a volume filter to the existing pullback rule improve its net result in sideways markets? Use the local 4h sample only. Stop at two experiments, 100,000 combined model tokens, $10 of model usage or 48 hours, whichever comes first.

Freeze the sideways definition using only information available at each decision bar. Use the same selection period, starting equity, direction, sizing, exits, costs and bars for both legs. Remove only the filter from the control. For this fixture, require at least 30 closed trades per leg and complete costs. The claim is strictly positive improvement in the later selection partition at normal costs, measured by the difference in net return in percentage points. Predeclare the earlier partition and doubled costs as diagnostics. This comparison makes no claim of statistical significance or forward performance.

| Phase | Expected demonstration on the shared fixture |
| --- | --- |
| 0 | The accepted result wins over an unrelated what-if with more trades. A $1 gross close with $2 in costs appears as −$1 net everywhere. A missing peer never increases the sizing basis. |
| 1 | For 42 filtered and 45 control closes in the primary comparison, +0.8% filtered versus +1.1% control means −0.3 percentage points. Close as `contradicted` in this sample with one experiment consumed. A missing input blocks the attempt. A completed comparison with only 12 trades is `inconclusive`. |
| 2 | A second fixture appears positive because of one episode. Show the deterministic warning and independent objection. A review cannot start another test. Review the original negative comparison independently for publication. Preserve the unreviewed version in history. |
| 3 | Retrieve the reviewed negative result and a conflicting study from another period. Distinguish differences in scope. Open one proposal for a persistent, adequately measured paper gap. A gap in the data produces a repair explanation. |
| 4 | Replay the same completion twice. Brain records one decision to stop unless a distinct permitted question remains. Show the evidence, spent and reserved budget, stop reason and any unresolved receipts. Idle orchestration makes zero model calls. |

## Division of responsibility

A **mission** owns the question and limits. A **hypothesis** states a falsifiable claim. An **experiment** freezes one comparison. An **attempt** records one execution or retry. A **review** challenges the evidence. A **finding** is a versioned, reviewed conclusion. A **strategy** remains a separately governed implementation. One experiment may produce no strategy.

| Role | Responsibility | Authority boundary |
| --- | --- | --- |
| Operator | Set scope, review evidence, authorize starts, amend limits and stop work | Only an explicit authorized action may widen limits or grant autonomy |
| Brain | Prioritize questions, explain alternatives and propose a decision | The application validates and commits each command |
| Market Researcher and Quant Scientist | Use separate task contexts for `quant-researcher` to verify sources and design comparisons | Preserve declared scope and distinguish design from authorship |
| Strategy Engineer | Use `strategy-developer` or an enabled custom developer to implement the frozen rule and control | Keep normal sandbox, candidate, parity and registration checks |
| Simulation | Use `simulation-agent` and existing deterministic engines | Keep current stage locks, workflows and approvals |
| Skeptic | Challenge permitted measurements. Observation only until a route passes qualification | No ownership, delegation, registration, approval or trading tools |
| Portfolio research | Interpret read-only paper observations from Phase 3 | No allocation actions. Keep `portfolio-optimizer` retired |
| Risk Manager and Full-Stack Engineer | Preserve oversight and operator-requested read-only diagnosis | No new powers. `request_fix` remains triage |

Intersect role, task context, operator grants, source restrictions, mission limits and [system mode](../forven/system_mode_policy.py) at invocation. A prompt, model choice, custom role, MCP grant or toolset override cannot expand them. Recheck after pauses, expiry and configuration changes.

## Working agreements across all phases

1. **One execution path.** Extend [creation](../forven/strategy_creation.py), the [queue](../forven/db.py), [worker](../forven/agents/runner.py), [usage receipts](../forven/agents/execution_state.py) and [candidate handoff](../forven/agent_queue.py). Each task, call and effect has one accountable owner. Keep deterministic work in Python. Keep providers and long computations outside database transactions and HTTP handlers.
2. **One source for lifecycle decisions.** Preserve [the pipeline](ALPHA_PIPELINE.md) from Quick Screen through Gauntlet, paper, operator-started probation and live graduation. Preserve rejection, `untestable:<code>` archives, aliases, approvals, order confirmation, account checks, reconciliation and kill switches. No research role places orders, allocates capital, forces progress, clears holds or spends a protected test to settle a review.
3. **Evidence first.** Keep failed, cancelled, blocked, negative and inconclusive attempts from Phase 1. Freeze the plan before any preview. Publish only reviewed, traceable findings. Keep [holdout](../forven/research_holdout.py) details out of downstream context. Keep research findings, Brain notes, effective workspace roles and `bot-memory.sqlite3` separate.
4. **Additive storage.** Use named [migrations](../forven/migrations.py), typed models, UTC timestamps, stable IDs and immutable versioned receipts. Test fresh installation, upgrade, repeated migration and restart. Keep old records readable and prohibit old workers from claiming unfamiliar work. Rehearse a consistent [restore](UPGRADE.md) before any downgrade.
5. **One operator experience.** Keep thin, operator-protected FastAPI routes, typed clients under `frontend/src/lib/api/`, shared stores and accessible Svelte components. Each chapter includes a working interface, empty and degraded states, keyboard use, links, navigation and development plus packaged checks. Preserve [Agents](../frontend/src/routes/agents/+page.svelte), [Brain](../frontend/src/routes/brain/+page.svelte), tasks and historical URLs.
6. **Safe rollout.** Default new capabilities off on existing profiles. Preserve independent schedules and settings until intentionally transferred. Expose disabled, blocked and outstanding states. A switch may stop new work immediately while receipt collection, visibility, reconciliation and protective services continue. Never automatically replay missed work.

## Where the changes belong

Use the existing profile database and task queue. The following file names are proposed inside `forven/research_missions/`. Add a module only when its phase needs it. Pass shared database connections into writes so a command, its claim and its event commit together. Keep the domain modules independent of routers and UI, and run the import-layer check as each integration lands.

| Phase | Proposed modules | Existing boundary to reuse |
| --- | --- | --- |
| 1 | `repository.py`, `commands.py`, `dispatch.py`, `budgets.py` and `reports.py` | Versioned records and operator commands use [task assignment](../forven/brain.py) and the Phase 0 profile ledger. Reports read persisted evidence independently of providers |
| 1–2 | `experiments.py`, then `diagnostics.py` and `reviews.py` | Extend [paired comparisons](../forven/creation_experiment.py) and [trial accounting](../forven/creation_trials.py). The review service accepts only the permitted evidence projection |
| 3 | `findings.py`, `retrieval.py`, `historical.py`, `guidance_service.py`, `paper_observation.py` and `portfolio.py` | Verify private history first. Only after the separate trusted retrieval decision may [research context](../forven/research_context.py) receive permitted citations. Keep observations and proposals in the research repository |
| 4 | `events.py`, `coordination.py` and `authority.py` | Connect [scheduler](../forven/scheduler.py), [Brain decisions](../forven/brain_decisions.py) and [model routing](../forven/model_routing.py) to the original command service. Keep one spending and dispatch path |

Deliver a phase in small increments. Add its migration and disabled-path tests first, then the service and fault tests, then the operator API and UI. Enable only the capability that passed its demonstration. A profile can stop at Directed missions, reviewed research or searchable findings without enabling later background features.

## How to run the plan

- Start with the [Phase 0 repair queue](phase-0-implementation-plan.md#repair-queue). A ticket is a reviewable unit of work. Larger tickets can land in smaller increments with their own regression tests. Owners are engineering responsibilities, independent of the in-app roster.
- Use [isolated test profiles](../AGENTS.md) with separate home, databases and sidecars, keys, custom strategies, market data, results, bot memory and workspace. Use frozen clocks, fake providers, recorded venue responses and local test transports. No production profiles, credentials, deliveries, exchange calls, paid calls or real holdout draws.
- For each ticket record the revision, dependency versions, fixture, expected and observed result, commands, owner, reviewer, unresolved risks and rollback evidence. Exercise the enabled and disabled path, fresh and upgraded profiles, retries, denial and stale data. Keep secrets, prompts and restricted data out of the record.
- At each phase exit, perform the demonstration and reconcile task IDs, effects, model usage, accounting and protected counters. Record pass, hold or reduced scope with reasons and a named owner. Re-run the affected cases on every change. A postponed requirement must be tied to a blocked capability and remain visible in the next decision.
- If a defect can corrupt evidence, permissions, budgets or recovery, stop the affected dispatch path. Preserve receipts and diagnose before retrying. Follow the [rollback sequence](agent-research/release-readiness.md#containment-and-rollback) if the scope is uncertain.
