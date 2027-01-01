# Can Forven run research for a week on its own?

**30 December 2026 UTC · Hold the local handoff.** Keep the existing installation and schedules unchanged. The most capable demonstrated mode is a supervised, isolated paper rehearsal. Full Auto in the normal app does not start the new coordinator. The rehearsal can find an issue and check it again. It cannot yet turn that evidence into an independently reviewed strategy experiment on its own.

[Original five-phase plan](../agent-research-implementation-plan.md) · [Recorded checks and results](local-handoff/evidence.json) · [Reproducible probes](local-handoff/replay.py)

## What happened when nobody typed a question?

I used a disposable paper database, three synthetic strategies with six weeks of dated records, enabled research, simulation and developer identities, Full Auto and one expiring grant. The grant allowed paper investigation, queue replay and research, up to eight experiments and two at once. No demonstration scope, funded routes or provider access. I advanced the research clock from day 0 through day 9, calling the actual [runner](../../forven/research_missions/research_runner.py) twice per date. This exercises decisions at ten instants. It cannot measure uptime, continuous load or real-world performance.

| Step | Observed result | Interpretation |
| --- | --- | --- |
| 1. Check ordinary startup conditions | With all pilot switches requested on a disposable paper profile, missions and portfolio reads were enabled. Proposals, shadow and coordination were disabled. They became available in control-plane-only mode. | The probe read effective gates. [API startup](../../forven/api.py#L498) separately shows that this mode skips in-process scheduler, agent, Brain and daemon workers. |
| 2. Grant only `research` on the same seeded scenario | Autonomous mode was accepted. One cycle returned “No new evidence warrants another comparison.” No decision or planning call appeared. | [Selection](../../forven/research_missions/research_pilot.py#L186) enumerates paper gaps, queue replay and a synthetic example. General permission supplies no additional source. Silence here does not establish that the portfolio is healthy. |
| 3. Grant the specific scopes above | Forven chose “Investigate shared exposure in S81001 and S81002” without operator input. One decision, one experiment used. The immediate duplicate tick waited. | This is real deterministic selection from local evidence. An entry in Brain's decision history does not establish that a model reasoned about alternative interventions. |
| 4. Reinitialize the database on day 4 | The same investigation remained active, with one experiment used. Still active on day 7. | Database reinitialization exercised persistence. This was not an OS restart. The [forward window](phase-3-verification.md) uses seven complete UTC days after the decision. |
| 5. Check days 8 and 9 | One completed outcome, `persisted`. No active slot. The weekly view showed zero new decisions and one matured persistent issue. | The original decision aged out of the admissions window. Its follow-up counts separately. The measurement confirms overlap, without proving removal would improve results. |
| 6. Follow the decision downstream | Three strategies remained. Zero reviews, planning calls, model calls, developer tasks, idea submissions, handoffs or validation workflows. The mission offered no next action. Stop made the next tick inactive. | The [candidate test](../../tests/test_research_delegated_candidate.py#L46) explicitly enforces this boundary. Its later registration example adds a separate operator request, scripted developer and directed handoff to a pending workflow. |

No step in this exercise required a live profile, order, protected evaluation or paid call. The zero model budget bounds what the experiment can show. The missing commissioning path is also confirmed by the code and explicit rejection test. Paying for a model alone would leave that boundary in place.

## The original promises

| Returning operator's question | What works now | What is missing |
| --- | --- | --- |
| Did it fill a coverage gap? | Paper observations distinguish some data problems from measurable issues. A repeated issue can get a frozen follow-up. | Design and commission a new control and candidate from the issue, compare with the book, challenge the evidence and route eligible work through ordinary validation. The replay measured overlap, not a successful coverage repair. |
| Should we keep fewer strategies? | [Portfolio scenarios](paper-observations.md) compare the unchanged book, individual removals, qualifying pairs and available challengers on matched inputs. | An independently checked keep, remove or gather-more-data recommendation that explains distinct contribution, uncertainty and later evidence. Retirement remains a separate operator decision. |
| Did it find a better setting? | The fixed two-versus-four admission study replayed four recorded queues. [Every pair missed the declared improvement](phase-2-audit.md). | Fresh confirmation on unseen workload, a current settings diff, side effects, reversal and post-change evaluation if separately authorized. Keep the existing limit on this evidence. |
| Can it investigate the rest of the app? | The [capability map](operator-capabilities.md) covers 22 workflows and specifies permissions. | A general route from an observation to an executable study or an explicit missing capability. The inventory does not provide 22 experiment implementations. |
| Will it improve across different agent rosters? | Profile history survives worker changes. Eligibility, selected identity, holds, costs and some outcomes can be inspected. | Demonstrate independent roles and actual routing on supported configurations, requalification after changes and better decisions per unit of cost against the existing agents on matched work. No particular provider is required. |

## Ticket-by-ticket verification

**Demonstrated** means a narrow behavior has executable or recorded evidence. **Partial** identifies a smaller scope or a missing acceptance condition. **Open** requires more evidence or implementation. **Failed** refers to the specific measured candidate. Earlier audits are identified separately from [this run](local-handoff/evidence.json). A pass on a test that correctly refuses an action proves the refusal.

### 0 · [Foundation](../phase-0-implementation-plan.md)

The [prior remediation record](../audits/phase-0/remediation/README.md) reports 16,278 backend passes, four skips, 1,658 frontend passes and 177 browser passes on an earlier snapshot. It documents four superseded historical assertions. These totals cannot qualify today's working copy.

| Goal | Status | Evidence and remaining boundary |
| --- | --- | --- |
| P0-01 Inventory and policy | Partial | [Original failures and dispositions](../audits/phase-0/remediation/verification.md) cover 64 cases. Freeze today's combined scope, resolve the current exceptions below and record maintainer acceptance of the replacements. |
| P0-02 Sizing | Partial | [Scanner sizing](../../tests/test_scanner_pool_sizing.py) and [dispatch recheck](../../tests/test_pool_dispatch_recheck.py) exercise missing peer coverage and revalidation with fakes. |
| P0-03 Provenance | Demonstrated | [Pinned inputs](../../tests/test_pinned_research_inputs.py), [scored artifacts](../../tests/test_scored_artifacts.py) and peer coverage checks reject mismatched evidence. |
| P0-04 Ownership and stops | Partial | [Order reconciliation](../../tests/test_order_reconciliation_guards.py), crossing and dispatch tests plus prior halt repairs. Full incident recovery on a locked build remains open. |
| P0-05 Policy | Demonstrated | [Network limits](../../tests/test_risk_network_profiles.py), [paper admission](../../tests/test_paper_admission_requirements.py) and [saved settings](../../tests/test_policy_settings_preservation.py) cover the decisions below. |
| P0-06 Net accounting | Partial | [Shared position reporting](../../tests/test_shared_position_reporting.py) and prior matched-cost exercises cover the selected paths. Reconcile reports again after concurrent receipt and desk edits settle. |
| P0-07 Submission, spending and recovery | Demonstrated | [Submission identity](../../tests/test_idea_submissions.py), [billing](../../tests/test_agent_billing.py) and [dispatch recovery](../../tests/test_agent_dispatch_recovery.py) cover local receipts. Provider-backed autonomous routing is a separate Phase 4 question. |
| P0-08 Causality and restore | Partial | Prior correction and retention tests plus [local restore](../../tests/test_local_restore_rehearsal.py) and migration exercises. Historical release upgrade and rollback matrix still open. |
| P0-09 Settings and structure | Failed | Bounds and migration tests ran. The [dependency limit](../../tests/test_finish_db_layering.py#L254) failed twice. Restore the structure and recheck generated contracts. |
| P0-10 Operator journeys | Partial | Selected Agents, Brain, settings and import components plus prior browser exercises. Remaining operator and packaged paths require a locked build. |
| P0-11 Release | Open | [R](release-readiness.md) lacks a frozen build, current recovery matrix, sustained runs and signed disposition. |

The recorded drawdown and daily loss maxima remain 20% and 6% on mainnet and 25% and 8% on testnet. Tighter valid limits survive. Walk-forward, jitter, Monte Carlo, cost stress, edge, peer correlation and losing-side enforcement remain on by default. Confidence, automatic demotion and protected allowances retain the earlier deferred policy. This audit made no change to those controls.

### 1 · [Directed missions](phase-1-directed-missions.md)

| Goal | Status | Evidence and remaining boundary |
| --- | --- | --- |
| M1 Trace existing work | Demonstrated | [Runtime record](phase-1-runtime.md) and [worker tests](../../tests/test_research_mission_dispatch_runtime.py) trace submission, claim, first effect and interrupted work. |
| M2 Durable mission | Demonstrated | [Commands](../../tests/test_research_mission_commands.py), migrations and restart coverage preserve state and reject stale commands. |
| M3 Frozen comparison | Demonstrated | The [classifier example](../../tests/test_research_mission_experiments.py#L39) gives −0.3 percentage points on 42 versus 45 closes. The fresh engine run below uses different data. The supported comparison has a fixed design. |
| M4 One dispatch owner | Demonstrated | [Dispatch tests](../../tests/test_research_mission_dispatch.py) and runtime contention exercise replay and a single claim. |
| M5 Reserve and reconcile | Demonstrated | [Budget tests](../../tests/test_research_mission_budgets.py) cover the last slot, disputes, late receipts and rollback with controlled inputs. |
| M6 Execute and recover | Demonstrated | A negative result closed without registration. [Recovery](../../tests/test_research_mission_recovery.py) and [handoff](../../tests/test_research_mission_handoff.py) exercise interruption and separately authorized submission. |
| M7 Controls | Partial | Mission detail, task links and controls have component and previous browser evidence. Reconfirm keyboard operation on both final builds. |
| M8 Human acceptance | Open | The [walkthrough](phase-1-pilot.md#try-the-comparison) remains unassessed. Independently explain a completed and a held result, sample, spend, pending work, Stop and next action from the UI alone. |

**Fresh comparison.** Would a volume filter improve the same BTC/USDT four-hour pullback rule in sideways conditions? Filtered returned −14.224% on 32 closed trades against −6.437% on 80 control closes. Each side had one open position excluded from the closed count. Difference **−7.787 percentage points**, contradicting the claim on this synthetic sample. One experiment, 16 simulated tokens, no pending amount. It was initially unreviewed. After an explicit request, the scripted reviewer used 40 simulated tokens and the result remained ineligible. Saving private history succeeded.

### 2 · [Experiment design and independent review](phase-2-experiment-review.md)

| Goal | Status | Evidence and remaining boundary |
| --- | --- | --- |
| S1 Declare studies | Partial | [Versioned declarations](../../forven/research_missions/declarations.py) and source references exist for fixed designs. Arbitrary operator ideas and custom strategies still use separate paths. |
| S2 Diagnose measurements | Partial | [Strategy checks](../../forven/research_missions/diagnostics.py) and [scheduler replay](../../tests/test_research_settings_study.py) exercise missing evidence, wasted work, costs and reversal. Need unseen workload confirmation. |
| S3 Restrict reviewer | Partial | [Route](../../forven/research_missions/review_route.py) and [boundary tests](../../tests/test_research_review_boundaries.py) cover limited evidence and metering. No qualified independent operator route. |
| S4 Persist objections and eligibility | Partial | [Review state](../../forven/research_missions/review_state.py#L223) preserves objections and denies endorsement in observation mode. Show a qualified independent objection changing or confirming a decision. |
| S5 Explain the review | Partial | [Review interface](../../frontend/src/lib/components/agents/missions/ExperimentReview.svelte) and component checks cover history and actions. Unguided interpretation remains open. |
| S6 Qualify the reviewer | Failed | Re-scored the [archived evaluation](phase-2-audit.md#skeptic-qualification) offline. Accepted 8/24 with diagnostic labels, 4/24 without. With labels it missed 10 of 20 required flags. No new model was tested. |

This result applies only to the tested candidate. Qualify the effective reviewer, prompt, evidence contract and model together on fresh blinded cases, including correct nulls and missing data. Meet the [predeclared standards](skeptic-qualification-design.md) for correct judgments and value beyond deterministic checks. Record cost, reviewer independence and the rollout decision. A provider name or saved connection cannot establish those properties.

### 3 · [Memory and discovery](phase-3-memory-and-discovery.md)

| Goal | Status | Evidence and remaining boundary |
| --- | --- | --- |
| K1 Trusted publication | Partial | [Private findings](../../tests/test_research_findings.py) support evidence-linked versions and corrections. No trusted publisher is active. S6 must pass first. |
| K2 Retrieval and imports | Demonstrated | [Import](../../tests/test_historical_research.py), [prior evidence](../../tests/test_research_prior_evidence.py) and [source verification](../../tests/test_research_finding_evidence.py) cover profile history, scope and contrary results. Historical references remain distinct from reviewed findings. |
| K3 Discoveries and agent context | Partial | The operator can browse history. [Guidance](../../forven/research_missions/guidance.py#L29) has no active publisher. [Tests](../../tests/test_research_guidance.py) simulate withdrawal and verify access stays off. Prove real prompt, search and mission citation parity after S6. |
| K4 Measure the paper book | Demonstrated | [Window checks](../../tests/test_research_paper_windows.py) and [scenario calculations](../../forven/research_missions/paper_scenarios.py) cover bounded paper histories and exclusions. Equal-budget simulations have limited applicability to an actual allocation. |
| K5 Deduplicate proposals | Demonstrated | [Proposal tests](../../tests/test_research_portfolio_proposals.py) plus the replay show one repeated issue and one frozen follow-up. Vetted prior guidance remains unavailable. |
| K6 Operator demonstration | Partial | [Earlier rehearsal](phase-3-remediation.md) covers dismissal, draft conversion and withdrawal. New replay verified safe completion. Repeat the human exercise with trusted citations and the supported runtime. |

### 4 · [Coordination and controlled autonomy](phase-4-coordination.md)

| Goal | Status | Evidence and remaining boundary |
| --- | --- | --- |
| B1 Durable events | Partial | [Outbox](../../tests/test_research_outbox.py), shadow and queue freshness checks support replay and deduplication. Extend event sources and measure resource use under sustained ordinary load. |
| B2 Decide, assign and own work | Partial | [Eligibility](../../tests/test_research_assignments.py) and [creation ownership](../../tests/test_research_creation_owner.py) have targeted coverage. The pilot orders fixed options. Demonstrate competing designs, custom authors, one cross-process owner and the missing issue-to-candidate chain. |
| B3 Modes and limits | Demonstrated | [Grant decisions](../../tests/test_research_delegation.py), [Stop and recovery](../../tests/test_research_remediation.py) plus the fresh replay cover isolated Directed, Assisted, Autonomous and Stopped behavior. Ordinary deployment remains gated. |
| B4 Model choice and spend | Partial | [Recording routes](../../tests/test_research_routes.py) verify pins, destination, reservations, fallback and disputed charges. Actual planner and reviewer calls under an operator roster are unqualified. |
| B5 Operator reporting | Partial | [Cohort reporting](../../tests/test_research_cohort_report.py) and Brain, Agents and settings components cover decisions, costs and delayed outcomes. Need arbitrary periods, complete role comparisons, failed attempts, deduplicated useful outcomes and verified benefit after interventions. |
| B6 Rollout and handback | Open | [F01–F13 repairs](phase-4-remediation.md) have regression evidence. A full independent post-repair recheck, ordinary service coexistence, owner handback, human acceptance and sustained qualification remain outstanding. |

### Why enabling every switch would fail

The [proposal gate](../../forven/research_missions/portfolio.py#L52) requires control-plane-only operation. [Shadow](../../forven/research_missions/policy.py#L35) depends on it. [Coordination](../../forven/research_missions/research_policy.py#L134) additionally checks the initialized database identity and excludes the default and legacy home directories. The [foreground coordinator](../../forven/research_missions/research_runner.py#L16) is separate from the ordinary comparison worker. The [API startup branch](../../forven/api.py#L604) deliberately skips normal in-process workers in the rehearsal configuration. These checks establish the supported path in source. The user's running process and its configuration were not inspected or changed.

Do not point the rehearsal at the operator profile, remove the profile checks or set the normal app to control-plane-only. The deployment task is to support explicit paper opt-in alongside the ordinary services, with a single accountable worker and safe handback.

## Fresh verification and exceptions

These are **targeted** results on the working snapshot based on `36fdd09d56553c7ec1b1ce146f2b28e1b47c7ae7`. The [machine-readable record](local-handoff/evidence.json) includes the selection commands, file counts, duplicate-free first runs, separate reruns, trace and source digest. The Python copies agreed on 2,853 selected files. The frontend subset also matched the UI copy. Trading desk and receipt work changed concurrently after copying. This is a reproducible identification of the tested inputs, not a clean release revision or certification of later changes.

| Check | Result |
| --- | --- |
| Backend, two disjoint selections | **1,596 passed, 2 failed, 0 skipped** across 1,598 cases. The first group had 1,081 passes and both failures. The second had 515 passes. Dependency warnings concerned deprecated Python audio support. |
| Serial repeats | The two failures were rerun separately from the original suites. The import failure reproduced. The dispatch case passed, then all 49 cases in its file passed together. Repeats excluded from primary totals. |
| Handoff characterization | 4 passed. These assert safe boundaries and record missing behaviors. They cannot certify autonomous success. |
| UI | 217 selected tests passed across 15 files. Svelte reported zero errors and zero warnings. No fresh browser or packaged-build run in this review. |
| Other checks | 22 workflows matched the capability inventory. The archived reviewer scores reproduced. Ruff and Git whitespace checks passed. |

**Reproducible structural failure.** Using the same [first-party graph parser](../../tests/test_finish_db_layering.py) on the base commit's Python package and on the copied package gave **180 → 222** mutually importing modules, against a maximum of 180. Of 42 additions, 33 are under `forven.research_missions`. The [record](local-handoff/evidence.json) lists them. Membership alone does not assign responsibility to a particular edit. Trace dependencies from billing into the ledger and routing, creation into ownership, and candidate submission back into the queue. Separate shared contracts from runtime orchestration and remeasure without raising the threshold.

**Intermittent dispatch failure.** The [recording SDK case](../../tests/test_pool_dispatch_recheck.py#L568) expected three one-unit submissions after explicit rate-limit refusals. It observed two and then `arrival_quote_unavailable`, with status failed and no pending order. This run refused the next attempt. The [freshness guard](../../forven/portfolio/execution.py#L116) checks both event and monotonic time. Timing is a hypothesis. Record quote age at each check under parallel load, control both clocks in the fake and test fresh and expired quotes independently. Preserve the refusal when evidence is unavailable.

## Handoff sequence and success criteria

The following is a recommended order for closing the original acceptance gaps. It adds no new operational permissions.

1. **Platform and QA — restore the development baseline.** Resolve the two exceptions, freeze the actual inventory including concurrent changes, rerun affected suites together and independently recheck the [13 Phase 4 repairs](phase-4-remediation.md). Document the four superseded Phase 0 expectations and obtain the [D decision](../phase-0-implementation-plan.md#development-gate-d). D covers isolated development. Complete the Phase 1 and 2 human readbacks before relying on the controls.
2. **Runtime — prove coexistence on a disposable ordinary paper install.** Provide a supported, default-off coordinator with one owner, explicit research scope and a visible reason for unsupported sources. Run scheduler, existing agents, Brain, research and protection together. Start, crash, restart, pause, revoke and return control while calls are outstanding. Require one effect per action, preserved receipts and continued unrelated work. Keep existing schedules in place until ownership explicitly transfers.
3. **Review and knowledge — earn trust.** Qualify an independent route for the configured roster under S6. Verify reservations, fallback permissions, timeouts, changed identities and cost holds. Show a real objection affecting a disposition. Only then exercise trusted publication and matching search, mission and prompt citations. Withdraw a source and verify stale guidance is unusable. If no route qualifies, explain the hold and continue only permitted work.
4. **Research — connect one complete no-prompt investigation.** Seed a genuine weak-coverage case, a redundant pair and a data outage. Give one narrow research grant with explicit commissioning authority for the case under test. Require a recorded alternative, frozen disproof rule, one eligible author, matched control, sandbox and parity checks, independent challenge and a reasoned next step. Reuse ordinary submission and lifecycle services. Trace one eligible fixture all the way to a real paper decision and a separate negative or held fixture to its reason. A queued workflow is pending. Never force a promotion, consume an extra protected trial to clear a review or interpret a grant as trading authority.
5. **Product and QA — prove the week was useful.** Add the removal, settings and other-workflow cases above. Compare existing and new agents on the same histories, budgets and task classes. Show decisions changed, valid rejections, false alarms, duplicates, missing evidence, cost including failures, sample sizes and uncertainty. Test one, several, changed and unavailable workers. A returning user should see what changed, why, what it cost and what still needs action without opening a transcript.
6. **Release and operator — qualify, then stage access.** On the same locked candidate complete [R](release-readiness.md) for distribution or broad use, including fresh and upgraded profiles, both UI builds, rollback and independent recovery. Run the official uninterrupted 24-hour soak and the plan's separate seven-day integrated paper exercise on independent profiles. Continue observing through settlement of any later forward windows. Before local unattended use, demonstrate a stopped, reconciled handback and restore on the intended runtime. Start locally with observation, then Assisted, then an explicitly chosen expiring paper grant only after the relevant checks pass. Trading, capital allocation, strategy retirement and settings writes require their own controls.

**Stop condition.** If ownership, costs, evidence freshness or independent review cannot be established, stop affected starts, preserve history and protective services, reconcile outstanding effects and return to Directed only after verification. A successful investigation can conclude that nothing deserves changing.

## Reproduction

Use a fresh disposable source copy of the measured working tree for each group, including uncommitted modules. Omit local secrets, databases, custom strategies, generated imports, workspaces and user data. Use a prepared Python test environment and the frontend lockfile. Use a clean environment with no inherited credentials. The shell below assumes the disposable copy is already the working directory and the selected Python interpreter is on PATH. These commands are for fixtures only.

```bash
set -eu
sandbox=$(mktemp -d)
mkdir -p "$sandbox"/{home,profile,market,results,tmp}
export HOME="$sandbox/home" USERPROFILE="$sandbox/home" XDG_CONFIG_HOME="$sandbox/home/.config"
export FORVEN_HOME="$sandbox/profile" FORVEN_DATA_DIR="$sandbox/market"
export FORVEN_REPO_RESULTS_DIR="$sandbox/results" TMPDIR="$sandbox/tmp"
export FORVEN_EXECUTION_MODE=paper FORVEN_API_CONTROL_PLANE_ONLY=1
export FORVEN_ALLOW_MAINNET=0 FORVEN_ALLOW_PROPR_LIVE=0 FORVEN_DEFAULT_SEED_DATA=''
export TZ=UTC OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 POLARS_MAX_THREADS=2 NUMEXPR_NUM_THREADS=1
python scripts/research_capabilities.py
python -m scripts.verify_skeptic_qualification
cp docs/agent-research/local-handoff/replay.py tests/local_handoff.py
python -m pytest -qs --tb=short tests/local_handoff.py
```

For the broader selections, use the commands under `first_runs` and `frontend` in [evidence.json](local-handoff/evidence.json) before adding the probe. The offline npm step needs a populated package cache. The recorded source digest covers the specified files before injection. The probe has a separate checksum. No release soak, production migration, model qualification or live operation is implied by these commands.
