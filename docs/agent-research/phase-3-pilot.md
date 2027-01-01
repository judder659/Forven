# Phase 3 · Discoveries pilot

[Five-phase plan](../agent-research-implementation-plan.md) · [Phase 3 work queue](phase-3-memory-and-discovery.md) · [Phase 2 studies](phase-2-pilot.md) · [Review decision](phase-2-audit.md#boundaries-for-the-next-decision)

**30 December 2026 UTC · Operator history and isolated paper exercise · Off by default**

Imagine changing every agent in Forven between Monday and Friday. Can you still tell which idea was tested, what the control was, how many observations counted and what would make the result unreliable? **Agents → Discoveries** answers those questions for the two existing directed comparisons. It can do so with every model disconnected. A new agent cannot inherit an independent review by taking a previous agent's name or job.

This pilot needs an operator to save a page of results. There is no background import. The [agent lookup](guidance.md) stays disabled and no prior findings enter prompts. It will not pick a new problem, change a setting, retire a strategy or start another test. The [coordination plan](phase-4-coordination.md#assign-work-by-capability) covers how those investigations can be staffed in future.

[Check prior evidence and version history](prior-evidence.md) · [Import older references](historical-import.md) · [Inspect the paper portfolio and follow one issue](phase-3-verification.md)

## Try it on a disposable paper profile

Use the [isolation and recovery guide](../UPGRADE.md). Use separate application, home, profile, market data, results, custom strategies, workspace, memory and credentials. Keep the profile in Manual mode. Do not point a test process at an operator installation. A real worker is needed only to make a new comparison or run a separately requested review.

1. Use the two [Phase 2 examples](phase-2-pilot.md#what-you-can-try) or an existing disposable copy with completed examples. Enable the following values in the disposable processes and restart normally. A control-plane-only API can read completed work. The earlier Phase 2 switch also changes new paired challenges on profiles that already permit scheduled discovery.

   ```dotenv
   FORVEN_RESEARCH_MISSIONS=1
   FORVEN_RESEARCH_PHASE2=1
   FORVEN_RESEARCH_PHASE3=1
   FORVEN_EXECUTION_MODE=paper
   FORVEN_SUPERVISED_PAPER=1
   FORVEN_ALLOW_MAINNET=0
   FORVEN_ALLOW_PROPR_LIVE=0
   ```

2. Open **Agents → Discoveries** at `/agents?tab=discoveries`. A newly upgraded profile has an empty history. **Check for new results** previews up to ten completed comparisons. For one study, open its completed mission and choose **View in Discoveries**. **All discoveries** removes that restriction.
3. Check each claim, control, scope and measurement before choosing **Save this page**. Use **Next preview** for more. Search filters apply only to saved history. They cannot silently limit or expand the preview. Closing the preview or reloading saves nothing. The next preview reports previously saved results as unchanged.
4. Choose **Contradicted**, search for `volume filter` and open **View details**. Check the actual sample, limitations and **Why this stays in history**. Expand **Evidence and versions** for the mission, experiment revision, review if present, four measurement references and previous record ID if present. **Open mission** leads to the original plan and evidence.
5. Repeat with **Setting** and `queues`. The comparison tested admission to the queue. Check how many ideas could actually run at once and whether any pair reached its target. A higher admission limit did not produce more useful investigations in these fixtures.
6. Reopen the saved detail after restarting the disposable API with no worker or connected provider. The record should have the same identity, numbers and holds as long as the source remains valid. Switching models, disabling a worker or renaming an agent cannot change the data. No new charge, review, experiment, authorization or workflow should appear.

### What the supplied examples show

| Example | Result to check | Limit on interpretation |
| --- | --- | --- |
| Volume filter on synthetic BTC/USDT four-hour bars | Filtered −14.224% on 32 closes. Control −6.437% on 80 closes. Filtered minus control was −7.787 percentage points. | Each side had one open position. It counted toward value only. This was the later 30% of the selection sample at normal costs. |
| Two versus four admitted ideas, one Strategy Developer | Each queue produced 11 valid investigations from 12 attempts per setting. Gains per active hour ranged from 0% to 2.19%. All four pairs missed 10%. | The workloads were seen during development. They cannot provide fresh confirmation. Replaying them does not edit the operator's settings. |

Both synthetic examples contradict their stated claims. A result labeled **Supported in scope** can still describe two losing rules. An **Inconclusive** result can have a measured return and too few closed trades. The pilot keeps all three outcomes in history with **0 trusted findings**. A scripted critique or a resolved objection grants no authority.

## Compare saved studies

1. Open **View details** on a saved result and choose **Compare studies**. The comparison checks other current, permitted missions of the same kind. It keeps the saved-through date, including after a reload. It deliberately looks beyond the current text, mission and outcome filters so a search for wins cannot hide contrary outcomes.
2. Read the two counts together. Two experiments with the same replay workload give **2 studies** and **1 distinct input set**. Four receipts from one experiment still give one study. Different input sets can overlap, so neither number counts independent confirmations.
3. Check the controls, costs, worker limits, sample sizes and source on both cards. A disagreement between the synthetic rule and the same rule on local data means the outcome varied across inputs. It does not identify a cause. **Same conclusion** can also mean both studies contradicted the claim.
4. Expand **Review coverage by outcome**. For each conclusion, compare completed critiques and correction flags with the number of eligible saved studies. These totals include comparable repeats even when only one example appears. If only favorable outcomes were reviewed, take that selection bias into account. No completed critique in this pilot counts as independent.
5. Use **Related study** when several examples qualify. Up to five examples appear, with space reserved for contrary conclusions. Equivalent repeats share one example per input and outcome, with the most recent measurement shown. Different scopes are labeled and excluded from the counts. **View related result** opens that version. **Open mission** returns to its source.
6. To report a problem, leave the comparison, select **Correction reason** and choose **Flag for correction**. One measurement, scope or source flag can be recorded on each version. An exact retry is safe. A competing reason requires a refresh. A flag remains a warning on the current record and in comparisons, including when the example is hidden among repeats. It does not settle the issue, edit the study or dispatch a reviewer.

An empty comparison means no other saved study qualified on the same terms. A missing source cannot count as a contradiction. A newly verified version must still be previewed and explicitly saved. A correction flag stays on its original version.

## If something changes

| What you see | What to do |
| --- | --- |
| Discoveries is off | Check all three opt-ins and the effective paper policy on the disposable profile. Source missions remain a separate view. |
| Results changed before saving | Recheck the page and review the new version. One changed result invalidates the whole pending save. |
| Save unconfirmed | Check the preview again. An exact retry can acknowledge the original count only. It cannot duplicate an import or recover an old result after permission changes. |
| A source or result is unavailable | Check the original mission, its permissions, inputs, references, review and receipts. An unavailable comparison is neither a negative measurement nor permission to repeat a test. |
| A page changed or timed out | Restart from the first page, clear filters, or open one mission. The service reports an incomplete search explicitly. |
| A review changed | Check for new results and explicitly save the update. The earlier ID remains in the audit trail. The current view hides older versions. An expired outstanding request is shown as blocked. Time alone cannot create another version. |

**Saved through (UTC)** includes current versions saved by the end of that date. Source access and correction warnings reflect the current state. It cannot recover an older, withdrawn or superseded version. Search uses only permitted comparison text. It excludes private operator reasons, prompts, response bodies and provider details. Returning to the tab rechecks the visible view. Use **Refresh history** to check again while staying on the page.

## How the pilot works

The [migration](../../forven/research_missions/finding_schema.py) adds import receipts, version records, ordered evidence links and version-specific correction flags in the profile database. Startup creates no history entries. The [verification service](../../forven/research_missions/findings.py) rebuilds measurements from the declaration and retained evidence, rechecks permissions and input identity, and verifies any completed review and disposition. A display wording change can improve a summary without creating a new measurement. A change of implementation or input that prevents verification withholds the result. The source mission remains the audit record.

The [operator API](../../forven/routers/research_missions.py) uses existing access controls. The [client](../../frontend/src/lib/api/researchFindings.ts) requests one page at a time. The [history service](../../forven/research_missions/retrieval.py) never calls a provider. It may read permitted local inputs to recheck a strategy. Local file identity is checked again under the writer without loading candles under that lock. A later external file change can still invalidate a result on the next read.

| Request | Effect |
| --- | --- |
| `GET /api/research/findings/preview` | Read a page of eligible source missions with an optional mission ID, cursor and limit of 1–20. Return new or changed items, unchanged and unavailable counts, and a digest of this exact preview. |
| `POST /api/research/findings/import` | Submit the same scope and preview digest. Revalidate and append the page in one transaction. A stale preview returns 409. A successful retry returns only the saved count. |
| `GET /api/research/findings` | Read current versions by mission, subject, conclusion, saved-through time and literal search text up to 100 characters. Use the returned cursor with the same filters. Verification has a cooperative eight-second budget. A timeout returns 408 without partial results. |
| `GET /api/research/findings/{id}` | Recheck a specific current version with optional `as_of`. Missing, superseded and inaccessible versions return the same 404. |
| `GET /api/research/findings/{id}/comparison` | Compare authorized versions with optional `as_of`. A changed local file during verification returns 409. Incomplete comparisons time out with 408 and no partial counts. |
| `POST /api/research/findings/{id}/correction` | Submit a single `reason` of `measurement`, `scope` or `source`. Return the recorded reason. A different second reason returns 409. |
| `POST /api/research/findings/rebuild` | Submit `{}` to refresh the private search index. Returns `available` and the number of authorized versions indexed. Retry if another database writer or a changed input invalidates the rebuild. |

The optional [SQLite FTS5 index](../../forven/research_missions/finding_index.py) is created on import or explicit rebuild. It stores searchable three-character tokens by field without copies of the original prose. Treat the tokens as private profile data. A withdrawn or superseded version may leave tokens until the next successful rebuild. Every lookup verifies authority first and checks current literal text even when the index is missing or stale. Index hits only suggest which fields to check first. This adds work on small records and cannot speed up the underlying evidence checks. Broad searches and comparisons retain the eight-second cooperative limit. Rebuilds also limit the write phase to one second of cooperative work.

## Verification on disposable profiles

### Original history pilot

The Linux exercise used Python 3.12 and Node 24. The pre-upgrade copy ran both synthetic studies using the normal comparison worker, then stopped before the history migration. A fresh installation of the wheel built from `36fdd09d` opened that copy. The tests also cover the subsequent change to keep the optional provider setup prompt off Discoveries while retaining critical service notices.

- **Upgrade and recovery.** Before the explicit save, the imported list was empty. Saving both examples, replaying the request, disabling all agents, restarting, switching history off and restoring it retained two results, eight measurement links and one import receipt. Across each history operation the contents of 148 pre-existing application tables matched their starting state. The migration ledger and SQLite internal tables were excluded. The original two simulated calls remained the only calls. SQLite integrity and foreign keys passed.
- **Replacement and removal.** A separate copy completed a scripted review of each example, an author readback and an operator disposition before upgrading. The exercise then removed every agent and task row from that test copy. The installed application imported both reviewed results and returned the same versions in another process with network access blocked. Private reasons stayed out of search. All four simulated call records were retained. Neither result became trusted.
- **More than one page.** A second fixture used 25 settings comparisons with recorded queue replays. Three separate processes saved 10, 10 and 5 results, repeating each submission. A fresh process read five pages of five results with no missing or duplicate IDs. There were 100 ordered links and zero validation workflows. Searching for a unique private objective returned no match. These repeated fixtures test storage behavior only.
- **Current authority.** The [evidence tests](../../tests/test_research_finding_evidence.py) and [history tests](../../tests/test_research_findings.py) cover damaged receipts, withdrawn inputs, a changed review, an expired queued request, interrupted writes, two tabs, denied access, clock changes, timeouts and a second profile. The [interface tests](../../frontend/src/tests/researchFindings.test.ts) and [browser journeys](../../frontend/e2e/research-missions.spec.ts) cover keyboard navigation at 320 pixels, stale previews, source links, lost responses and changes of roster.

The final Linux runs passed 16,771 backend tests, including 22 strategy checks run separately, and 1,815 frontend tests. Ten backend tests skipped because they require private strategies, PowerShell or Windows. Ruff and Svelte checks passed. All 96 development and 97 packaged browser journeys passed. An earlier packaged run lost keyboard focus in the dashboard and Lab navigation test. Four isolated repeats and both final suites passed. The cause remains unconfirmed.

The installed application served all 35 packaged pages. The installation probe deliberately left the scheduler and task worker stopped, so health reported their missing or stale heartbeats. This exercise did not test unattended operation.

### Comparison checkpoint

The [integration exercise](../../tests/test_discovery_comparisons.py) ran the same strategy on two offline fixtures. The synthetic comparison contradicted the claim and the generated local candle file supported it. Both were visible together. Withdrawing the local source removed its card and the conflict indicator. Moving the protected cutoff earlier also withheld the result before reading any local candles. Restoring the file restored the comparison. No protected test was spent. The [ranking tests](../../tests/test_finding_comparison.py) cover repeats, differences in scope, an inconclusive anchor and contrary studies among newer agreements.

A separate upgrade exercise copied the original 25-study profile with all agents disabled. Three offline processes searched before a rebuild, after a rebuild and after another rebuild. All 25 version IDs matched on every pass. Forven reported 25 studies, one input set and no conflict. One flag persisted. SQLite integrity and foreign keys passed. The same 25 simulated call records, 100 evidence links, three import receipts and zero validation workflows remained. The installed wheel repeated the check and reported zero completed reviews and one flagged result among the 25 contradictory outcomes.

The comparison checkpoint passed 718 targeted Python tests and 160 frontend tests. Ruff and Svelte checks passed. The packaged asset check verified 35 pages, 35 inline scripts and 178 local assets. All five research browser journeys ran successfully in development and packaged modes. The expanded keyboard exercise passed again in each mode after the date navigation change. It covers Back, reload, clearing the date, repeated inputs, review counts, recording a flag and returning to the source mission.

To reproduce the focused checks in an isolated checkout with the test extra installed, run the commands below. Run the browser suite only with the disposable configuration in [Playwright](../../frontend/playwright.config.ts). See the [release guide](../RELEASING.md) for wheel and packaged frontend checks.

```bash
python scripts/research_capabilities.py
python -m pytest -q tests/test_research_finding_evidence.py tests/test_research_findings.py
python -m pytest -q tests/test_finding_comparison.py tests/test_finding_index.py tests/test_discovery_comparisons.py
cd frontend
npm test -- src/tests/researchFindings.test.ts src/tests/agentsRoute.test.ts
npm run test:e2e -- --project=chromium e2e/research-missions.spec.ts --workers=1
```

## Containment and remaining decisions

Remove `FORVEN_RESEARCH_PHASE3` and restart the disposable API to turn off history reads and saves. This preserves the append-only records. The two earlier opt-ins and any separately enabled schedules retain their own behavior. For binary rollback, stop the processes and restore the complete matching backup using the [recovery guide](../UPGRADE.md). Keep the database, sidecars, profile, workspace and keys together.

The later [verification exercise](phase-3-verification.md) adds a preview-first historical importer, version and correction history, a prior-evidence panel and the isolated paper proposal workflow. A flag requests review. It does not resolve a dispute. The [publication and agent guidance boundary](guidance.md) stays closed. Independent qualification needs fresh blind evidence and a separate activation decision. Keep [S6](phase-2-experiment-review.md#s6-review-proof-and-rollback), the human walkthrough and release readiness separate from automated test results.
