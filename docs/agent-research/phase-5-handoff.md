# Phase 5 · What can run without a prompt?

**Reviewer update · December 30.** [GPT-6.2 Sol](phase-5-sol.md) passed all 24 labeled synthetic reviews, three supplemental design cases and the subscription recovery rehearsal. The measurements-only arm passed 22 of 24. Trusted publication and unattended commissioning remain on hold.

**30 December 2026 UTC · Hold unattended use.** A disposable, supervised paper installation can detect persistent overlap or missing BTC range entries, test a specific rule and explain where the investigation stopped. It cannot yet create, challenge and graduate strategies autonomously from that result. This paper rehearsal predates the local mainnet rollout.

**Native mainnet follow-up.** The [native service](mainnet-research.md) checks mainnet receipts and repeated paper issues. An investigation grant adds one fresh-week comparison and a summary for scheduled Brain cycles. It is off by default. On December 30 the local mainnet runtime completed a daily report and opened a seven-day receipt coverage study after a rolling update. Independent review, commissioning and trading authority remain unchanged.

[Implementation plan](../agent-research-implementation-plan.md) · [Original goal-by-goal review](local-handoff.md) · [Release criteria](release-readiness.md)

## One investigation from start to stop

The [integration fixture](../../tests/test_research_overlap_study.py) supplies a paper book with three strategies and generated local candles. The dates advance under test control. This is a functional exercise with a favorable example, with no evidence of profitability on an unseen market.

1. A grant covers paper follow-up and a local BTC study. The coordinator selects a pair whose overlap appeared in two complete weeks. A duplicate tick produces no second decision.
2. Forven waits for seven more full UTC days. In the fixture the overlap persists on day eight. A shorter visit can legitimately show a pending follow-up.
3. Forven compares keeping the book, omitting either member and omitting both. It also starts one [BTC/USDT 4h comparison](../../forven/research_missions/experiments.py) using the same pullback rule with and without a volume filter. Both legs run under ordinary and doubled costs. The question is whether the filter improves the tested rule. This experiment cannot establish that a replacement would diversify the portfolio.
4. The favorable fixture returns `supported_in_scope`. Two experiments used, one assigned comparison task, one 16-token simulated receipt and zero provider cost. The child links back to the parent. The system holds for independent review. Three strategies remain, with no submission, handoff or validation workflow.
5. An observation-only grant produces the portfolio comparison without commissioning the additional study. Assisted mode requires a second acceptance. Missing local data cannot select a synthetic fallback. A correction before dispatch prevents a call. A correction before publication withholds the report and preserves the incurred usage.

The [permission](../../forven/research_missions/research_policy.py) is explicit. For the overlap study, both `paper_gap` and `btc_overlap` must be present on the same grant with room for two experiments and at least 16 daily and weekly simulated tokens. The local comparison requires a credential-free profile and a recent, verified BTC pair. It is offered at most once per grant. Existing observation grants gain no new rights. A general `research` grant alone explains that no study is runnable.

The [range-entry investigation](phase-5-range-gap.md) uses a separate `btc_range_gap` permission alongside `paper_gap`. Both local permissions share one comparison per grant. A matching paper issue takes precedence over unrelated issues. Its possible child keeps an experiment available while the investigation is pending, underway or eligible for confirmation. Rejection, expiry or a failed prediction releases the unused capacity. The study still requires fresh checks at dispatch.

## Progress against the six recommendations

| Work | Evidence in the working tree | Remaining before handoff |
| --- | --- | --- |
| 5A · Baseline | Largest mutual import group returned from 222 modules to the existing limit of 180. The [recording venue test](../../tests/test_pool_dispatch_recheck.py) checks rate-limit retries with both clocks controlled at 2,000 and 2,001 ms. The [independent recheck](phase-5-recheck.md) covered F01–F13 and two new correction races. | Freeze the combined source, repeat the complete matrix and record the [development decision](../phase-0-implementation-plan.md#development-gate-d). |
| 5B · Runtime | [Ordinary runtime exercise](phase-5-runtime.md) under an explicit opt-in, separate profile and disarmed paper mode. Recovery, ownership, crash and shutdown tests use real scheduling and a stand-in market daemon. | Demonstrate sustained coexistence under load, protection, reconciliation and return of control on the intended build. |
| 5C · Independent review | [New blinded panel and grader](phase-5-reviewer-qualification.md) with 24 cases and two arms. After authorization, [two panels through the existing OpenAI OAuth login](phase-5-oauth.md) yielded 23 and 12 acceptable reviews out of 24 with checks. | Sol passed the synthetic judgment and recovery exercises. Verify deployment provenance, cost terms and independently adjudicated value under S6. Keep trusted publication and prompt retrieval disabled until qualified. |
| 5D · Commissioning | [Paper investigation and comparison](../../forven/research_missions/overlap_study.py) with a fixed disproof rule and a reserved budget. The scope upgrade retains prior rows and links. Unexpected columns or additional attached indexes cause rollback. | The [proposal and registration path](phase-5-commission.md) remains held pending independent challenge, confirmation, ordinary submission and a real paper disposition. Keep protected trials and existing lifecycle rules intact. |
| 5E · Usefulness | [Portfolio comparisons](../../tests/test_research_exclusions.py) distinguish robust gains from one-day effects, worse drawdown, lost coverage, reversal and missing evidence. The weekly report links work and costs to worker identities. | [Six new workloads and matched histories](phase-5-settings.md) support retaining two slots. Broader roster comparisons and operator workflows remain open. Complete the operator readbacks. |
| 5F · Release | [Read-only preflight](../../scripts/paper_runtime_preflight.py) verified the packaged assets and identified an unfrozen source and missing sustained evidence. | Complete the [release matrix](release-readiness.md) on a locked candidate, including the independent 24-hour soak, seven-day paper pilot, Windows, restore, both browser projects and an explicit release decision. |

The four [historical Phase 0 expectations](../audits/phase-0/remediation/verification.md) concern the 50% and 75% tier checks, the 25% trial offer and archive replacement. Reviewed terms and the evidence version are now required for the probation cases. The archive reader can succeed on its fourth verified open. The historical evidence and the maintainer decision remain separate.

### Reading the recommendations

The unchanged book is the control. Removed capital stays in cash with the same denominator. Each exclusion uses the same recorded net closes. The chosen rule flags an option for review only if all three weekly deltas and every leave-one-day-out delta are positive, no week has higher drawdown and no observed market/regime coverage disappears. Incomplete inputs withhold the comparison. No option can retire a strategy, change a setting or adjust capital. A favorable result still needs an independent challenge and fresh evidence.

For example, removing A in the [synthetic sensitivity checks](../../tests/test_research_exclusions.py) improved the first two weeks by 2.38 percentage points each. Only the last week changes below. The examples use the actual scenario calculator. They illustrate the decision rule and supply no market forecast.

| Last week | Change without A | What Forven should do |
| --- | --- | --- |
| Consistent | +2.38 pp | Flag for review. The smallest improvement with one day omitted was +2.03 pp. |
| One exceptional day | +1.37 pp | Keep. Omitting that day leaves no improvement. |
| Worse drawdown | +1.69 pp | Keep. Drawdown increases by 0.33 pp. |
| Lost coverage | +2.38 pp | Keep. No remaining strategy covers volatile BTC observations. |
| Reversal | −2.43 pp | Keep. The fresh week contradicts the first two. |
| Missing half-day | Unavailable | Withhold the comparison until the evidence can be verified. |

On the trading desk, the live Strategies table keeps short states and an approximation mark for estimates. Partial counts show contributing closes over total closes. Status and result details are available on demand. The stop estimate explanation is inside the price ladder. Unconfirmed entries, exits, missing marks and refused exits retain visible states. These are presentation changes only.

## Follow-up verification on 30 December

**Hold unattended use.** The [OpenAI subscription evaluation](phase-5-oauth.md) measured real responses on synthetic records. Both private journals reproduced the original scores offline. Neither route configuration earned authority. The [six-queue comparison](phase-5-settings.md) also missed its threshold in two workloads. Keep two creation slots.

The Linux development checks used separate source, home, SQLite, market and result directories. The results below come from multiple copies while changes were in progress. They are not a single green release run.

- The parallel backend run reported 17,465 passes, eight failures and ten skips. The disposable interpreter lacked the editable installation needed by strategy subprocesses. A paper environment override also conflicted with two tests of saved mode selection. The inventory omitted the new operator-only candidate route. With the editable install, the mode override removed in the isolated tests and the route reviewed, all 64 tests across those seven files passed. Six skips needed PowerShell, one needed a Windows directory junction and three depended on private custom strategies. The separate serial lane passed all 22 strategy isolation and portability cases.
- The additional scanner and proposal checks passed 214 cases. A separate selection passed 141 checks covering the release verifier, pilot, import boundaries, grants, blinded review and subscription adapter. Counts overlap other runs. A four-hour-only book can lack the fresh hourly observations required by the [range evidence rule](phase-5-range-gap.md).
- The frozen dependency check and installed wheel passed. Engine parity covered 196,253 input rows and 10,926 closed trades. First launch and restart served 35 pages, five dynamic links and 245 files. Both control-plane health responses reported only the two expected missing worker heartbeats. Upgrade, restore, rollback and forward recovery passed from v0.6.0 and v0.7.0 with the original 5,001 results and the upgraded 5,002. Both retained four portfolio receipts and the unresolved hold.
- Svelte reported no errors or warnings. The final unit run passed 1,899 tests across 166 files. Under load two earlier cases timed out or read incomplete state. The settings save test now waits for both writes and a clean form while still asserting there was never a concurrent write. The browser projects use a separate credential-free database for paper discovery. Earlier journeys left settings and event history behind in the shared database. After isolation and a rerun outside heavy backend load, **98 development and 99 packaged browser checks passed** with no automatic retries or timeout changes. The packaged run included protected deep links, event access and sign-out. The earlier timeouts remain a reason to measure latency under sustained load.

A private, unpublished Linux development snapshot started the unshortened 24-hour stability launcher and [forward paper exercise](phase-5-paper-pilot.md) on 30 December at approximately 17:27 UTC. Both are isolated from the working checkout. The short controls passed. The sustained checks were **in progress** at the time of this entry. The subsequent test harness and inventory corrections are outside that snapshot. These runs can inform development. A release still needs an approved revision, matching platform evidence, the full fault exercises, operator readbacks and a recorded decision.

## Earlier verification on the development tree

The [check record](phase-5-checks.json) lists the commands, file counts, source fingerprints and preflight result. The two final Python selections used the same source files on separate disposable profiles. Their test files are disjoint. Earlier and independent runs overlap these counts and are excluded.

- **486 targeted backend tests passed.** The 435-case run included 52 dispatch, 14 overlap, six exclusion and seven runtime cases. A separate 51 cases exercised archived reviewer controls, the recording service, guidance withdrawal, queue freshness and paper windows. No failures or skips. One dependency reported deprecated Python audio support.
- **1,895 frontend tests passed across all 166 files.** Svelte reported zero errors and warnings. Both the standard and packaged builds succeeded. Static verification checked 35 pages, 35 inline scripts and 178 assets. No browser walkthrough or end-to-end run was performed in this pass.
- **Inventory and static checks passed.** The capability inventory matched 22 workflows. Ruff and Git whitespace checks passed. The archived reviewer evaluation reproduced offline and remains insufficient.

Earlier iterations exposed two timing assumptions. The restart test originally checked a heartbeat before comparison completion. It now waits for the completed effect. Under concurrent load a sizing fixture received `arrival_quote_unavailable` before submission. Its recording venue now controls quote time throughout the sizing suite, including separate wall and monotonic expiry cases. The production freshness limit is unchanged. These targeted results do not cover the full backend suite or prove sustained operation.

## Reproduction and decision

Use the [disposable environment](local-handoff.md#reproduction) with the current source, a separate test profile and isolated data. The [runtime procedure](phase-5-runtime.md#disposable-profile-exercise) is specific to a disposable ordinary installation. Keep all opt-ins off on the operator profile. Run the following in a test copy with the project test dependencies and frontend lockfile installed.

```bash
python scripts/research_capabilities.py
python -m pytest -q tests/test_research_{exclusions,overlap_study,runtime}.py \
  tests/test_reviewer_qualification.py tests/test_paper_runtime_preflight.py \
  tests/test_finish_db_layering.py tests/test_pool_dispatch_recheck.py
(cd frontend && npm run check && npm test && FORVEN_PACKAGE_BUILD=1 npm run build)
python scripts/verify_release_frontend.py frontend/build
```

In the actual Git checkout, the following command reads candidate status and packaged files without starting Forven. Supply the actual build path if the artifact lives elsewhere.

```bash
python -B -m scripts.paper_runtime_preflight --revision "$(git rev-parse HEAD)" --frontend frontend/build
```

Exit 2 records a hold. The preflight cannot approve an installation. The [paper pilot verifier](phase-5-paper-pilot.md) checks the original sustained record and rejects short or incomplete exercises. A valid soak must also match the official launcher report and revision. Stop research before handback, preserve outstanding receipts, reconcile effects and verify restore and Directed restart. Local activation requires its own operator decision.
