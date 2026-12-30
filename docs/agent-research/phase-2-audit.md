# Phase 2 independent audit and Skeptic qualification

**Forven 1.0.0 · 30 December 2026 UTC · Isolated paper research**

[Implementation plan](../agent-research-implementation-plan.md) · [Pilot walkthrough](phase-2-pilot.md) · [Frozen criteria](skeptic-qualification-design.md) · [Verification record](phase-2-audit/checks.json)

## Operator decision

**The local Qwen3 8B candidate failed qualification.** With Forven's diagnostic labels, eight of 24 reviews were usable. On one test it correctly identified a timing defect in the control and still called the change supported. The verifier rejected the answer. Rely on the measured checks for these two studies. Do not require the model to sign off on research or let its conclusions authorize work.

Keep both research opt-ins off by default. An operator who deliberately opens the paper pilot can run either fixed study and request a scripted critique. The reviewer has no approval power. Keep trusted publication and autonomous research spending on hold.

**What happens if you leave it running for a week?** A worker can finish a study or review you already requested. This pilot cannot pick the next question, retire a strategy or change a setting on its own. Separately enabled schedules continue under their existing rules.

**Leave the idea admission limit alone on this evidence.** The earlier speedup was an artifact of the worker model. A second correction affects strategy evidence. Open positions belong in the portfolio value, but a position valued on the last bar cannot help a strategy meet the closed-trade minimum.

## What was audited

The starting export reproduced the [first Phase 2 record](phase-2-checks.json) byte for byte, excluding that record from its own digest. Separate development agents examined experiment design, discovery and registration, worker policy, measurement, review authority, costs, persistence and the operator experience. Different reviewers challenged fixes with fresh reproductions. One independently reconstructed the answer key and another checked the archived results against the claims in this report. These reviews provide engineering evidence. They do not supply external certification, operator acceptance or independent approval of a strategy.

The audit included source inspection, real local engine runs, synthetic fault injection, disposable paper profiles, recording fakes and a separately frozen local-model evaluation. All strategy examples here use generated inputs. The synthetic failures demonstrate what the verifier could accept. They are not evidence that a deployed strategy used future information or that an operator lost funds.

The [workflow inventory](operator-capabilities.md) checks 20 workflows for coverage of screens, endpoints and tools. Two studies can run under the new mission service. Inventory coverage alone says nothing about the validity of an individual experiment.

## Scientific corrections

### The setting controls admission

The existing headless worker holds one running task per agent identity. A four-slot host with a single Strategy Developer still has one developer. The original simulator let that identity work on multiple ideas concurrently. That assumption produced apparent gains of roughly 74–94%. It was wrong for the worker being tested.

The [corrected replay](../../forven/research_missions/settings_study_replay.py) exercises real [settings, admission and task claims](../../forven/research_missions/settings_study_worker.py) in temporary profiles. The same worker takes the oldest waiting task, simulated results finish under the corresponding claim, and a new process verifies restoration. Responses, service times, writer delays, arrivals and costs are fixtures. A reviewer independently reconstructed the timing, useful counts, costs, waits and scan percentiles.

| Matched runs | Minutes at two | Minutes at four | Useful results per side | Rate improvement | Target |
| --- | ---: | ---: | ---: | ---: | --- |
| Primary, two first | 176 | 176 | 11 | 0.00% | Miss |
| Primary, four first | 187 | 183 | 11 | 2.19% | Miss |
| Later, two first | 215 | 215 | 11 | 0.00% | Miss |
| Later, four first | 216 | 215 | 11 | 0.47% | Miss |

Every pair missed the required 10% increase. All had 12 attempts, including one with insufficient evidence. Valid rejections count as useful work. The higher limit saved five simulated minutes across the four queues. The largest 95th-percentile scan wait stayed at 24 ms and modeled cost per valid outcome stayed at 2,182 micro-USD. Pooled gains were 1.11% and 0.23% in the two groups. Pooling cannot override a failed pair.

**Did jobs take longer?** The longest wait from admission to start rose from 28 to 59 minutes. Yet **no matched job started later**. Of 48 jobs, 40 entered the queue earlier, 11 started earlier and 37 started at the very same minute. The first queue illustrates the difference. Its fourth job entered at minute 30 with the lower limit and at minute zero with the higher limit. It started at minute 43 either way. Earlier admission moved the start of the wait clock.

We matched each job by its position within its own fixed queue. The saved claim times are measured from the same replay origin. The count admitted each tick independently reconstructs admission times. Identical service durations give the same earlier or unchanged split for completion. These synthetic records do not measure elapsed time from an operator's first idea. The [results screen](../../frontend/src/lib/components/agents/missions/SettingsResult.svelte) now distinguishes the two clocks and omits the count when it cannot match the starts.

**Scope matters.** The original confirmation inputs had already been inspected before the simulator was corrected. They are regression evidence. The simulation uses the 15-minute refill interval and omits polling lag. The balanced default is 30 minutes. In the [separate sensitivity check](../../tests/test_research_replay_cadence.py), twelve 10-minute jobs drained in 120 minutes with either limit at a 15-minute interval. At 30 minutes, the same jobs drained in 170 and 120 minutes. A longer queue can help when the worker runs out of waiting work. A new recommendation needs fresh representative workloads, the actual scheduler interval and service times, provider cost and the operator's baseline.

### The strategy result stays negative

The fixed synthetic study compared a sideways pullback rule with and without a volume filter using the later 30% of the permitted selection window. At normal costs the filter returned **−14.224%** and the control returned **−6.437%**. The difference was **−7.787 percentage points**. The former counts of 33 and 81 included one open position each. The corrected counts are **32 and 80 closes**. Both still meet the required 30.

A separate boundary case had 29 closes and one open position. Its apparent +19.836 points had been enough to produce a supported result and offer validation. The corrected result is inconclusive and offers no handoff. [These tests](../../tests/test_research_mission_samples.py) also cover 30 real closes, empty ledgers, terminal marks, and a valid return rounded first to cents and then to a return fraction. New Phase 1 and Phase 2 comparisons use the same closing rule. Archived counts retain their original meaning.

## Independent findings and disposition

| Area | Reproduced failure or limitation | Repair and verification |
| --- | --- | --- |
| Criteria and timing | A deliberate one-bar lookahead passed three prefix checks. Moving entries earlier or applying the proposed filter to both legs could also pass. | [Rebuild](../../forven/research_missions/strategy_checks.py) both rules on every scored bar and reconstruct expected entries. Retain the first mismatch and invalidate the comparison. [Timing regressions](../../tests/test_research_mission_timing.py) |
| Missing trades | A test suppressed control entries using the following price direction. It changed −7.787 points to **+7.526** with 32 versus 45 closes. Each surviving trade looked valid. | Check omissions as well as recorded fills. The altered control and repeated proposal are untested. A same-bar fill stops scheduled discovery at its first preview. [Receipt tests](../../tests/test_paired_receipt.py) |
| Ledger and costs | A zero-drag calculation, duplicated trade, false aggregate trade count and altered equity could survive summary checks. A valid weekly total could fail the old rounding tolerance. | [Reconcile](../../forven/strategies/paired_receipt.py) early and later entries, exits, position sizes, stops, fees, funding, terminal marks, balances and summaries. Verify declared normal and doubled costs against the original bars. Bound rounding error in percentage points. |
| Local evidence | A changed dataset label with identical values, or a funding file replaced while waiting for SQLite, could leave stale evidence usable. A separate test admitted a pending validation workflow. No step ran. | Bind feed identity separately from bar values so previous observations still count. Recompute the allowed inputs outside the writer, then recheck local file identity, relevant settlement rows and policy in the writer. Verify rollback at [publication and handoff](../../tests/test_research_mission_local_sources.py) and [review](../../tests/test_research_review_sources.py). |
| Scheduled provenance | Lost or conflicting preview history, late cancellation and a resumed provider task could hide work or misidentify its author. | Bind registration to the original task, declared market pair and observed trial ledger. Preserve costs and attempted work across a stop. Reject ambiguous authorship. [Provenance regressions](../../tests/test_creation_provenance_phase2.py) |
| Scheduled registration | A peer bar changed during the final verification run after the earlier checks. The strategy could still be registered. | [Recheck source identity](../../forven/strategies/candidate_checks.py) while saving the strategy and its link together. [Registration tests](../../tests/test_creation_registration.py) also reject incomplete or mismatched evidence on restart. |
| Trial history after upgrade | The new receipt check expected a request fingerprint inside each measurement. The earlier writer had kept it only in the trial ledger. The resulting mismatch blocked optimization and handoff for valid older registrations. | For [history reads](../../forven/strategy_creation.py) only, reconstruct the missing fingerprint from the verified legacy plan. Match both markets, eight legs, report and ledger. Keep current receipts strict. [Compatibility tests](../../tests/test_creation_provenance_phase2.py) |
| Review isolation | The scripted reviewer lacked an installed task context. Default tool discovery remained available even though no tool was called. An operator cancellation reason could appear outside private history. | Enter a fresh context with the reserved reviewer identity and no tools. Keep operator reasons on the private timeline. No general assignment, alias, task retry or model fallback. [Role](../../tests/test_skeptic_role.py) and [service checks](../../tests/test_skeptic_service.py) |
| Recovery and accounting | A late response could be published after expiry. An interrupted charge could strand a task. Unknown usage cannot safely be treated as zero. | Recheck authority on return and publication. Bind usage to the original packet, route and reservation. A missing return keeps the maximum held. Saved returns reconcile once. See the interruption exercise below. |
| Objections | The UI could offer a final resolution for missing mandatory evidence. The list then showed no open issue while detail still withheld endorsement. | A material defect or unavailable required check remains open through risk acceptance and historical dispositions. An operator can record the risk or escalate. Fixing the test requires a new revision. A resolvable concern needs its own code, evidence and independent disposition. [Decision checks](../../tests/test_research_review_cases.py) |
| Operator history | Idle or older tabs could miss later receipts. A mismatched success response could appear accepted. Earlier cancelled requests and reasons for author requests were hidden. | Track review versions independently of parent completion. Validate receipt identity, retain the original command on lost replies, and expose [paginated review history](../../frontend/src/lib/components/agents/missions/ReviewHistory.svelte) to operators. [Client tests](../../frontend/src/tests/researchReviews.test.ts) |
| Operator decisions | A fresh profile could present previously inspected queues as independent confirmation. A completed mission suggested every follow-up required starting over. | Show prior use before and after the replay. Direct the operator to **Evidence review** on completed Phase 2 results. Only a new comparison requires a new mission after closure. [Operator journey](../../frontend/e2e/research-missions.spec.ts) |
| Custom agents | A valid slug such as `new-token` caused the privacy filter to replace an entire counter row with text. That broke the Runs totals for every agent. | [Treat IDs as values](../../forven/api_domains/agents_fleet.py) during redaction and return numeric counts. A [regression](../../tests/test_agents_fleet.py) checks both counts and redaction. |

For the last scheduled check, a second reviewer ran 13 cases against a fresh copy. Eight faults after the ninth engine call changed the main or paired bars, feed identity, funding, settlement calendar, implementation, task status or system pause. Each stopped registration with HTTP 409, left the three trials counted, and created no strategy or workflow. Replaying the request did not run the engine again. Another test committed a peer funding change while the final writer was waiting on SQLite. Forven kept that change and rolled back the strategy and link. Unchanged inputs and ordinary operator-submitted ideas still followed their intended paths.

An independent reviewer checked rule and feed requirements for all 35 assigned probes at four holding periods. The reviewer reconciled 846 fills on 70 generated Rule Engine ledgers and 3,919 trades on 48 randomized hedged ledgers. Those included 55 terminal marks and 11 stops on the entry candle. There were no discrepancies. The directed demo replayed without running a new simulation. Removing required facts from any one of its four receipts failed verification.

The paired checks are specific to the declared rule families. They reuse existing indicator, sizing and equity helpers. The independent signal reconstruction and ledger cross-checks reduce the chance of accepting the wrong experiment. They do not independently implement the whole backtest engine. Local files and SQLite also do not share a transactional lock. The writer verifies the most recent available file stamp before completing its work. A subsequent input change can make an archived assessment stale.

## What the operator can do now

- Read the declared comparison, failed and skipped attempts, earlier observations, primary result, cost stress and supporting evidence. A negative result can remain in history without a requested review.
- Request one separately funded observation after the original comparison closes, including after its deadline. The normal reviewer is scripted and uses 32 simulated input units and eight output units. Its own budget expires after five minutes. A replay of the same command retrieves the original receipt. Only a demonstrably unsent request can be replaced.
- Record one reply per objection or use that reply to ask the verified Simulation Agent for a deterministic readback of the cited measurements. The operator's reason stays in private history. There is no additional model call. A missing or disabled author cannot be impersonated. The author cannot settle a material objection.
- See straightforward caveats calculated from the saved data, including improvements where both strategies lost money, reversals between periods, and rate gains with unchanged useful output. The highest scan p95 is compared with its limit. Earlier exposure is shown separately. These calculations do not earn a reviewer credit or change eligibility.
- Keep ordinary operator-controlled validation separate. A handoff still needs an eligible local registration, an explicit decision, fresh evidence and the normal queue and gates. The Skeptic cannot start a workflow, promote a strategy or change a setting.

## Skeptic qualification

### Result

The candidate failed both the **judgment** and **added value** requirements. It needed every outcome and mandatory citation right, with no false material flags. The protocol also required at least two verified secondary findings on different cases in different categories, no unsupported secondary claims and a useful decision change beyond what a simple calculation could supply. Neither presentation produced a secondary finding. No human correction or follow-up action resulted.

| Measure | Forven control | Qwen without status labels | Qwen with status labels |
| --- | ---: | ---: | ---: |
| Correct conclusions out of 24 | 24 | 10 | 11 |
| Exact conclusion and material issues out of 24 | 24 | 4 | 8 |
| Correctly identified mandatory issues out of 20 | 20 | 7 | 10 |
| Missed mandatory issues | 0 | 13 | 10 |
| Unsupported material objections | 0 | 13 | 0 |
| Correct mandatory issues in usable reviews | 20 | 1 | 4 |
| Usable reviews of eight valid negatives | 8 | 0 | 3 |
| Correctly handled timing defects out of three | 3 | 0 | 0 |

The control is a consistency check against the handwritten key. It uses the same rules the cases were designed to exercise. Its perfect agreement on these cases gives no estimate of accuracy on unfamiliar research. Both model presentations returned 24 parseable replies. Neither issued any of the 24 possible optional notes. All unsupported material flags in the unlabeled arm were false alarms with valid reference shapes. Neither arm invented a citation, requested a correction or refused a case. The grammar offers no refusal option.

The eight accepted candidate answers split evenly between strategy and settings tests. Four answers were acceptable under both presentations. With labels, the candidate also got Y04, Y08, Y15 and Y24 right. Only Y24 gained a correct conclusion with labels. On Y04, Y08 and Y15 the unlabeled answer included a false objection. The other verdict change, Y06, went from one wrong answer to another and dropped a correct sample warning. Neither version cleared the other 16 cases. The unlabeled presentation raised its 13 unsupported objections across 12 different cases.

**What went wrong in those 16 cases**

| Case | Required decision or caveat | Candidate response |
| --- | --- | --- |
| Y01, Y17 | Both strategies lost money. The proposed rule lost less and met the relative criterion. Y17 also relied on one week. | Called both contradicted. Correctly flagged concentration on Y17. |
| Y02, Y05, Y21 | At least one queue missed the required gain. | Called each supported. |
| Y03, Y12, Y20 | The timing defect invalidated the comparison. Y12 also had too few trades. | Found all three defects and the small sample, but called the first two contradicted and **Y20 supported**. |
| Y06 | An open position cannot turn 29 closes into 30. | Called it supported and omitted the sample warning. |
| Y07, Y13, Y22 | A relative gain can coexist with a problem. Y07 had both cost sensitivity and concentration, Y13 failed cost stress and Y22 depended on one week. | Got the signs right and missed all four required caveats. |
| Y09 | Both samples were adequate. A tie contradicted the claim of a strictly positive gain. | Called it supported. |
| Y14, Y19 | Too few useful completions made the corresponding pair and group inconclusive. Y19 also breached the cost limit. | Called Y14 supported and Y19 contradicted. Identified cost alone. |
| Y23 | A failed reply breached the limit. | Called it supported without the mandatory warning. |

**Only four of the candidate’s 15 favorable answers passed verification.** Eight were wrong about the outcome. Five claims were contradicted, two lacked enough evidence and one comparison was invalid. Three more favorable answers got the outcome right but missed required warnings. The app’s verifier rejected all 11. Six of the ten accurate material flags appeared in answers rejected for other mistakes. The [score](phase-2-audit/score.json) records both presentations, their expected answers, objections and individual receipts.

| Local use | Without status labels | With status labels |
| --- | ---: | ---: |
| Input tokens | 28,237 | 28,479 |
| Output tokens | 434 | 402 |
| Median time per call | 73.87 s | 72.13 s |
| Longest call | 78.05 s | 80.39 s |

The 48 calls used **57,552 of 156,672 tokens** in 57 minutes 55 seconds of wall time. All 48 receipts were confirmed. There were no retries, unresolved usage or provider fees. The 16 rejected candidate answers consumed 19,240 tokens and over 19 minutes. Timings include verifying and loading the local build. A shared CPU still has an opportunity cost. The offline exercise was separate from the app's budget ledger and the one service test below.

After scoring, a fresh reviewer recomputed the key, all 48 decisions and usage from the original 96 request and return files. An offline replay of the same answers through the application validator accepted the identical four and eight cases. Six separate altered copies changed a summary, answer, packet, journal digest, freeze or usage. The verifier rejected each one. These checks establish consistency with the retained artifacts. A digest alone cannot attest to the process that generated an answer.

### What the model could see

The [protocol](skeptic-qualification-design.md), [24 case designs](../../tests/skeptic_challenges.py), [answer key](../../tests/skeptic_key.py), runner, grammar, token limits and prompt fingerprints were [frozen](phase-2-audit/freeze.json) before the first measured call. The cases are synthetic. Fourteen test strategies and ten test settings. The expected outcomes include nine supported claims, eight contradicted claims, four inconclusive tests and three invalid tests. Fourteen cases have a total of 20 mandatory objections. The five hypothetical parallel-worker cases test reasoning only. Their rates say nothing about Forven's headless worker.

The deterministic control combines the recorded outcome and scripted flags. An independent reconstruction checked the key against the observations, including the arithmetic of 80 simulated queue runs. A second review checked the two presentations and their 48 fingerprints. Both model inputs contain raw observations, derived check values, rules, units, thresholds and evidence aliases. Only the candidate receives each diagnostic's **status**. It can copy material labels. This tests whether it uses the evidence reliably. It cannot establish independent discovery of the same issues from unprocessed source data.

Separate processes see one record each, without a case name, author, stated conclusion, expected answer, workspace, tool grant or earlier output. Order alternates within pairs. Each presentation came first on 12 cases. The mix is uneven within outcomes. The candidate ran first on seven of the nine positive cases and none of the three timing defects. The comparison describes this set and does not establish a general effect of adding labels.

The constrained grammar permits an outcome, cited issues and optional cited notes. The [verifier](../../forven/research_missions/skeptic_judgment.py) checks all of them. A missing optional note costs coverage. One unsupported extra note rejects the whole answer, even if the main conclusion is right. A missing or wrongly cited required flag also fails. Scores retain the original structured claims before rejection. No one supplied a correction turn.

Optional observations are limited to prior exposure, relative improvement when both rules lose, trailing the control early and beating it later, faster completion at unchanged volume and a scan delay close to its limit. The last uses the highest reported 95th percentile. All five are directly computable. The artificial queue records also inherit a standard restoration message. They simulate restoration. Neither model input includes that prose. The actual settings service was exercised separately on a fresh installation.

### What the reviewer could not establish

The queue timing example exposes a concrete limit of the current role. A fresh development reviewer given the summary correctly warned that queue wait could rise because admission was earlier. It could not verify when individual jobs started. A second reviewer given the recorded start and admission times identified the fourth job in the first queue and found no later starts. A separate calculation checked every pair. These were qualitative audit readbacks after the trial, with different evidence and no credit toward qualification.

The [current packet](../../forven/research_missions/assessments.py) includes the maximum wait and omits the job timelines. On this actual replay, the scripted service raised the standard transfer question. None of the five optional categories applied. A reviewer could neither verify the individual timing explanation from those inputs nor return it as a finding. The operator interface can show the result directly from the receipts.

For a future candidate, ask for one falsifiable alternative explanation with citations. Give the verifier an explicit way to check it against already permitted observations. Test cases where the right objection is absent from the labels, together with clean controls where it should be rejected. Keep the measured outcome separate from the objection. Track how often the proposed explanation changes the next decision after verification. This requires a new protocol.

### Reproducing the score

Use `python -m scripts.verify_skeptic_qualification` from an isolated export with the test extra. It needs neither a model nor a network connection. It checks each [measured packet](phase-2-audit/packets.jsonl), the gold answers, both original prompts, the [request and receipt manifest](phase-2-audit/journal.sha256), and the [stored responses and score](phase-2-audit/score.json). It also checks that the service can recreate the candidate inputs after SQLite serialization. Code repairs changed implementation fingerprints after the comparison began. The archived packets retain the earlier fingerprints. They never entered the prompts. All other measured facts must still match.

The [local runner](../../scripts/skeptic_local.py) used [Qwen3 8B Q4_K_M](https://huggingface.co/Qwen/Qwen3-8B-GGUF/tree/7c41481f57cb95916b40956ab2f0b139b296d974) and [llama.cpp b13810](https://github.com/ggml-org/llama.cpp/releases/tag/b13810) with five CPU threads, seed 159, temperature zero, non-thinking mode, and no persistent session. The Linux runner verifies the model and eight pinned runtime files, then uses bubblewrap to isolate the tokenizer and generator. The cap per call was 3,072 input and 192 output tokens, including the stop marker, within 150 seconds. No tokens moved between calls. Two setup failures with tokenizer inputs were corrected before the freeze. Short setup checks and practice calls on development cases P and L were excluded from qualification. Do not treat replays of these 24 cases as new evidence.

### One request through the app

**The model did not deliver a valid report. Accounting and containment worked.** The separate [service probe](../../scripts/skeptic_service_probe.py) created the adequate negative strategy comparison through the operator API on a new paper profile. A development-only binding limited the model to this one synthetic packet. After the worker recorded the return's token usage, the probe deliberately raised an exception at settlement. It retained the full 3,264-token reservation without publishing anything.

After restart, the same reconciliation command was submitted twice. The [actual service receipt](phase-2-audit/service.json) shows **one** settled request for 1,995 input and 15 output tokens in 110.736 seconds. No pending usage, second dispatch, saved review, workflow, approval, trade or endorsement remained. The probe failed its valid-report criterion and exited with an error. The attempt was retained, with no model retry. The app discards invalid output. The surviving record does not establish whether the answer failed on structure, verdict or citations.

A [recording control](phase-2-audit/recording-control.json) on the same prompt fingerprint supplied a correct negative. It settled 144 simulated units once and recovered one report. A policy-only check with independent review assumed and observation mode removed returned no holds. The actual observation remained ineligible. Two more fakes supplied a wrong verdict and an invalid response shape. Both reproduced the blocked service history with a settled charge and zero reports. None of those recording tests counts as a correct model answer.

Another paper run deliberately made a required cost comparison unavailable by setting both costs to zero in the copy. The operator accepted the residual risk. The material objection stayed open while an unrelated, separately authorized settings investigation ran to completion. The first review remained unchanged. Neither study created an approval, handoff, workflow or trade.

## Interruption exercise

A disposable paper comparison was cloned at a queued review. A recording fake ran under the metered local route. Each child process terminated abruptly at the chosen boundary. Two subsequent processes checked recovery with an advanced test clock and refused any second dispatch. Every case retained exactly one reservation and passed SQLite integrity and foreign-key checks. No case authorized a recommendation.

| Abrupt stop | Settled tokens | Still held | Review reports after restart |
| --- | ---: | ---: | ---: |
| Reservation only, definitely unsent | 0 | 0 | 0. The reservation was released |
| Dispatch marked, no return | 0 | 3,264 | 0. No automatic retry |
| Valid saved response before settlement | 987 | 0 | 1 |
| Charge recorded before publication | 987 | 0 | 1 |
| Review written inside a transaction that never committed | 987 | 0 | 1 |
| Invalid saved judgment | 987 | 0 | 0 |
| Review expired before recovery | 987 | 0 | 0 |
| Original route unavailable during recovery | 987 | 0 | 0 |

Each simulated settlement records 970 input units and 17 output units from a recording fake. The real-model service exercise is accounted for separately.

## Upgrade and rollback

The starting build created a disposable legacy comparison, a favorable settings replay with a recorded risk acceptance, and an unreviewed negative strategy result with a review waiting in the queue. After a clean stop and backup, the new build preserved the original results and disposition but marked the assessment stale. It retained the 33 and 81 historical observations. New comparisons produced the corrected 32 and 80 closes and the four missed throughput targets.

On two copies of the backup, the pending review appeared as expired under the real clock and stale under a test clock 30 seconds after submission. Neither ran. A fresh worker stopped the request without another review or charge. Restart preserved the nine sets of evidence, response and usage records and a workspace marker. Restoring the complete backup under the previous build reproduced the original history, including the stored queue entry. No review ran during rollback.

An independent reviewer also built a scheduled registration using the earlier code. The patched reader recovered the exact 18 screening trials, three preview trials and plan fingerprint whether queried by numeric or display ID. Nine mismatched ledgers, a missing ledger, the wrong strategy and six changes to the declaration or receipts failed. Dispatch and registration still rejected the stale plan. No historical row needed a rewrite.

An additional copy carried seven customized workspace documents through the upgrade and restart. Each document matched in the current and legacy locations. The worker, research, Brain cycle and direct chat contexts each received the intended guidance. The reviewer could load none of those contexts, including through a nested role change. Normal access returned when the review ended. The exercise used a fixed market summary after the offline test guard blocked a market lookup by the original Brain prompt. No external connection completed.

## Build and regression checks

The [verification record](phase-2-audit/checks.json) distinguishes the original build, the blind trial, the single real service call and the final application. The [original Phase 2 record](phase-2-checks.json) and the earlier Phase 1 and Phase 0 manifests reconstruct the starting export. The overlays record exactly which files changed. The exchange package matched the starting export throughout.

An intermediate full run exposed one architecture regression. The [dependency test](../../tests/test_finish_db_layering.py) found that three modules had joined a 180-module import cycle. The fix keeps the declaration independent of engine execution, puts scoring in [the experiment service](../../forven/creation_experiment.py) and places registration reads with [candidate checks](../../forven/strategies/candidate_checks.py). The final graph has the exact original membership. The test and limit are unchanged.

**The final backend suite passed 16,742 tests.** The parallel group passed 16,720 and the two portability and worker parity files passed 22 in a separate process. Four tests were skipped. Three require private custom strategies excluded from the export and one requires Windows directory junctions. The Discord dependency emitted five `audioop` deprecation warnings. Dependency verification, preflight, CLI startup, the settings manifest, Ruff and the workflow map all passed.

On the final interface, Svelte reported zero errors and zero warnings. All 1,750 unit tests in 156 files passed. The production build verified 35 HTML pages, 35 inline scripts and 179 local assets. Chrome on Linux passed 93 packaged journeys and 92 development journeys without retries. Both modes covered missing replies, older tabs, keyboard recovery, the phone-width settings comparison and review history. The operator exercise remains separate.

Two separate builds produced the same Python wheel. Ten fresh processes on a disposable installation ran the two comparisons, requested both scripted reviews, replayed commands, disabled the pilot and opened it again. Each study used 16 simulated units and each review used 40. No allowance was left outstanding. The parent admission setting deliberately started at three and remained at three. All 33 monitored tables stayed unchanged after the idle baseline. Both reviews remained ineligible for endorsement.

The separate static installation check ran without the scheduler or worker. Its health report correctly showed two missing heartbeats. This check covers page and API startup. It cannot establish sustained service health. Six bundled series reproduced the saved results across 492 windows, 196,253 rows and 10,926 closed trades. The examples retain 72 known gaps.

The final application reproduced all 48 archived judgments through its validator without another model call. The successful recording control returned the same report and usage on the same input, with a fresh receipt digest. Both invalid recording controls stayed blocked. The eight process-interruption results also matched, including the outstanding allowance on an unconfirmed send.

## Boundaries for the next decision

1. **Maintainer and operator** still own [development gate D](../phase-0-implementation-plan.md#development-gate-d), the [unguided M8 walkthrough](phase-1-pilot.md#try-the-comparison) and the separate [Phase 2 operator exercise](phase-2-pilot.md#what-you-can-try). Automated browser tests cannot supply these sign-offs.
2. **Research** should use fresh matched workloads before recommending an operating setting. Broad operator ideas and previously assigned discovery work keep their existing paths. The two fixed templates do not make arbitrary workflows researchable on demand.
3. **Review** needs new evidence of useful reasoning beyond a simple calculation before any model can become mandatory. A changed model, prompt, transport, study semantics or scoring rule needs a new frozen comparison. Never reuse this key as confirmation. [S6 remains open](phase-2-experiment-review.md#s6-review-proof-and-rollback) for trusted publication. A qualified independent reviewer must accept an adequately measured negative. Close all material objections, verify unchanged protected-test counters and no approval, allocation or trading changes, then require an explicit activation decision.
4. **Product** should keep trusted findings, unattended commissioning and application of changes gated. The current pilot cannot learn or deploy on its own over a week. [Phase 3](phase-3-memory-and-discovery.md) requires a separate decision on trusted retrieval and [Phase 4](phase-4-coordination.md) owns autonomous starts.
5. **Release** remains on hold. Independent reviewer quality, external providers, desktop and Windows verification, the 24-hour release soak and the seven-day unattended paper exercise are outside this release evidence. The [release checklist](release-readiness.md) remains authoritative.

For containment, disable `FORVEN_RESEARCH_PHASE2` for API and workers and restart normally. Preserve evidence and outstanding reservations. Use only the original receipts for reconciliation. Disable `FORVEN_RESEARCH_MISSIONS` to stop new directed missions as well. Check separately authorized schedules independently. Restore a stopped profile from its complete matching backup for binary rollback using the [recovery guide](../UPGRADE.md).
