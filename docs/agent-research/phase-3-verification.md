# Phase 3 · What is ready to try

[Work queue](phase-3-memory-and-discovery.md) · [Discoveries walkthrough](phase-3-pilot.md) · [Independent review decision](phase-2-audit.md#boundaries-for-the-next-decision)

**30 December 2026 · Isolated paper only.** The [audit](phase-3-audit.md) led to a [remediation pass](phase-3-remediation.md) and a new measurement version. The original record below predates those repairs. Trusted publication and unattended proposals remain off.

**Development scope, 30 December 2026 UTC.** The operator can review what has already been tested, measure the paper portfolio, and decide whether to follow one issue through a fresh week. History, portfolio observation and proposal conversion each have a separate switch. Everything is off by default. A proposal is a question. Creating one cannot commission an agent, edit a setting, remove a strategy, change an allocation, request approval, enter validation or place an order.

**Release remains on hold.** The current reviewer failed qualification. No route in this build can publish trusted findings or supply agent guidance. An isolated test simulates a qualified decision to check withdrawal and the permitted citation format. That simulation supplies no evidence of reviewer quality. The control-plane demonstration below is independent of trusted findings. It stores an empty citation list and shows the absence of qualified prior work. It cannot be enabled for normal scheduled operation.

## Walkthrough on a disposable profile

Use [the isolation checklist](phase-3-pilot.md#try-it-on-a-disposable-paper-profile) and a copy of **paper** history with no live connections. Use separate storage for the profile, market data, results, workspace, keys and strategies. Stop every worker for this exercise. Set the following on the disposable API only, then restart. Do not apply this setup to a running installation.

```dotenv
FORVEN_EXECUTION_MODE=paper
FORVEN_ALLOW_MAINNET=0
FORVEN_ALLOW_PROPR_LIVE=0
FORVEN_API_CONTROL_PLANE_ONLY=1
FORVEN_RESEARCH_MISSIONS=1
FORVEN_RESEARCH_PHASE2=1
FORVEN_RESEARCH_PHASE3=1
FORVEN_RESEARCH_PORTFOLIO=1
FORVEN_RESEARCH_PROPOSALS=1
```

1. Open **Agents → Discoveries**. Check the claim, control, sample and limitations on a saved comparison. Compare it with another study and open **Selected study · Plan and version history**. See [prior evidence](prior-evidence.md) for the difference between a prior measurement and a cited study. A reference to a [historical artifact or result](historical-import.md) does not prove it was predicted in advance.
2. Choose **Inspect paper portfolio**, or open `/agents?tab=discoveries&paper=1`. Opening or refreshing the page reads saved observations. **Check latest week** explicitly measures the last seven complete UTC days. Checking the same window twice cannot satisfy persistence. **Compare two weeks** measures both adjacent windows. A single-week check can also use an already saved, still verifiable preceding week.
3. Inspect the dates, members, verified closes, missing bars and cost assumptions. With no eligible history, expect a data explanation. A halt or unsettled reconciliation points to existing risk controls. These warnings do not create performance proposals. Inspect the [calculation rules](paper-observations.md) before interpreting a result.
4. Open **Review proposal**. Check both source weeks, the alternative explanation, control, prediction, falsifier, stop rule and model cost. Open **Second week and simulations** to compare keeping the book with exclusions and any matched challenger. The test fixture contains two profitable strategies with overlapping exposure. Excluding either alone preserves their joint market coverage. Excluding both loses it. The third covers another market and regime. No exclusion is recommended.
5. To dismiss, choose a reason, select **Dismiss proposal** and confirm. Two complete new weeks following the decision are required for reconsideration. The same issue keeps its identity, earlier dismissal and recheck date. Other questions are unaffected.
6. Alternatively, select **Create mission draft** and confirm. Inspect the linked draft. No work has started. Two tabs confirming the same version converge on one mission. Changed receipts, a new paper admission or departure, or expiry at the next UTC midnight prevent a stale start. Cancel an obsolete draft and recheck after two fresh weeks.
7. **Start mission** freezes the first seven complete UTC days strictly after the start decision. A Wednesday afternoon start measures from Thursday 00:00 UTC up to, but excluding, the following Thursday 00:00 UTC. The mission deadline is midnight UTC 15 calendar days after drafting. The mission cannot collect data. The disposable API has no worker. The automated test advances a controlled clock over generated paper receipts.
8. After the window ends, **Close with report** checks that exact week, even if the operator returns later. Use **View paper proposal** to inspect the result and the frozen follow-up week. A comparable repeated issue is recorded as persisted. A complete sample outside the threshold is recorded as not repeated. A different cohort, insufficient data or missing comparison stays unresolved. A later correction withholds the invalid outcome. None of these observations establishes an improvement caused by an intervention.

## Evidence and boundaries

| Area | Checks | What they establish |
| --- | --- | --- |
| History and versions | [Source verification](../../tests/test_research_finding_evidence.py), [comparison](../../tests/test_discovery_comparisons.py), [declaration and cutoff](../../tests/test_research_prior_evidence.py) | Only currently verifiable measurements contribute. A later flag is hidden from earlier display cutoffs but continues to disqualify guidance. Repeated inputs are counted separately from studies. Source changes during pagination invalidate the page. |
| Import and retrieval | [Historical references](../../tests/test_historical_research.py), [index](../../tests/test_finding_index.py), [restore](phase-3-pilot.md#comparison-checkpoint) | Restart and repeated saves preserve one reference. An uncertain association stays unresolved. Private notes, held-back results, a weekly bar crossing the protected period and withdrawn material are excluded. Absent or stale postings confer no access. |
| Agent boundary | [Guidance policy](guidance.md), [conditional reader tests](../../tests/test_research_guidance.py) | The real path denies access even with an allow override. Tests simulate eligible evidence to check a bounded projection, contrary references, contract checks, withdrawal and transactional rollback. No model or private material is required. |
| Forward paper data | [Adapter and scenario tests](../../tests/test_mission_paper_observation.py) | Production-format execution patches and kernel closes, missing terms, changing membership, live and simulated contamination, opposite directions, shared drawdown, risk incidents and combinations of exclusions. The previous paper week is a descriptive reference. |
| Decisions and recovery | [Proposal service](../../tests/test_research_portfolio_proposals.py), [rechecks](../../tests/test_portfolio_rechecks.py) | Replay, separate start, version checks, restored inputs, changed membership, concurrent correction, data expiry and forward outcomes. Snapshots exclude changes to trading, strategy, worker, protected usage and risk tables. |
| User interface | [Paper decisions](../../frontend/src/tests/researchPortfolio.test.ts), [browser exercise](../../frontend/paper-research/portfolio.spec.ts), [comparison navigation](../../frontend/e2e/research-missions.spec.ts) | Keyboard dismissal, a direct observation URL at 320 px, simultaneous conversion, separate start, unresolved follow-up, withdrawal after confirmation opens and return links. |

### Isolated verification

On Linux, a copy of a pre-upgrade profile with every agent disabled retained 25 exact study IDs, one repeated input set, 100 measurement links, three import receipts, one correction flag, 25 prior simulated calls and zero validation workflows. Rebuilding the index and comparing the 25 studies took 0.65 and 0.42 seconds respectively on one run. SQLite integrity and foreign-key checks passed. No new call was made.

A separate installed-wheel exercise seeded 5,000 synthetic, internal hypotheses with no artifacts or results. After saving 20, two full scans for the saved list took 0.263 and 0.260 seconds. Both returned exactly the same 20 permitted references and no continuation. The operator notes and title marker stayed private. There were zero findings, model calls, proposals or validation workflows. These timings describe those fixtures only. Large real candle collections may reach the verification timeout.

### Integration results

- The parallel Linux backend run on the integration snapshot passed 16,825 tests and skipped 10. Six warnings concerned the Discord dependency's use of the deprecated Python audio module. The two serial strategy files passed 22 tests. A separate rerun of 1,324 focused tests passed on the final Phase 3 code, including the review fixes. The two sets overlap.
- The frontend passed 1,843 unit and component tests across 163 files. Svelte reported zero errors and warnings. All 97 development and 98 packaged browser journeys passed. Two early attempts at the new browser exercise read the URL before client navigation completed. The test now waits for the destination URL before saving or reloading it.
- The packaged frontend check verified 35 HTML pages, 35 inline scripts and 178 local assets. The clean wheel installation verified all 35 pages, five dynamic links and three rejected paths on initial boot and restart. The disabled scheduler and task worker produced expected heartbeat warnings. This check cannot establish unattended health. The installed dependency check passed with no orjson present.
- Ruff, the documentation-linked workflow inventory and whitespace checks passed. The inventory covers 22 workflows including the separate paper research controls. The [release checklist](release-readiness.md) remains separate from this Linux exercise.

### Reproduce the focused checks

Use the [development setup](../FIRST_RUN_CHECKLIST.md) in an isolated source copy. Install the test requirements and frontend lockfile first. The paper browser project uses its own disposable API home and generated receipts. The regular full Playwright suite runs it after the untouched-profile journeys. Run the two browser modes sequentially.

```bash
python scripts/research_capabilities.py
python -m pytest -q tests/test_research_findings.py tests/test_research_finding_evidence.py tests/test_research_prior_evidence.py tests/test_discovery_comparisons.py tests/test_finding_comparison.py tests/test_finding_index.py tests/test_historical_research.py tests/test_research_guidance.py
python -m pytest -q tests/test_mission_paper_observation.py tests/test_research_portfolio_proposals.py tests/test_portfolio_rechecks.py
cd frontend
npm run check
npm test -- src/tests/researchPortfolio.test.ts src/tests/researchFindings.test.ts src/tests/researchMissions.test.ts src/tests/historicalImport.test.ts
npm run test:e2e -- --project=paper-discovery --no-deps --workers=1
FORVEN_PACKAGE_BUILD=1 npm run build
FORVEN_E2E_PACKAGED=1 npm run test:e2e -- --project=paper-discovery --no-deps --workers=1
```

## Rollback and next decision

Disable `FORVEN_RESEARCH_PROPOSALS` first, then `FORVEN_RESEARCH_PORTFOLIO`, and restart the isolated API. Draft creation, starts and forward evaluation stop. An existing mission remains readable and cancellable before its deadline. Removing `FORVEN_RESEARCH_PHASE3` also disables private discovery reads and imports. History, dismissals, flags and links survive. Preserve the whole matching backup for [binary rollback](../UPGRADE.md). Never delete Brain notes or bot memory to rebuild research history.

Keep [S6](phase-2-experiment-review.md#s6-review-proof-and-rollback) open. A replacement route needs fresh blinded cases, useful independent findings, measured cost, a real accepted negative, closed material objections, unchanged protected counters and a separate activation decision. Recheck exact guidance citations and withdrawal at every dispatch and resume before permitting release. The [Phase 4 coordinator](phase-4-coordination.md) and any authority to make operational changes are separate work.
