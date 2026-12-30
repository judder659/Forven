# Phase 3 · Discoveries pilot

[Five-phase plan](../agent-research-implementation-plan.md) · [Phase 3 work queue](phase-3-memory-and-discovery.md) · [Phase 2 studies](phase-2-pilot.md) · [Review decision](phase-2-audit.md#boundaries-for-the-next-decision)

**30 December 2026 UTC · Operator history only · Off by default**

Imagine changing every agent in Forven between Monday and Friday. Can you still tell which idea was tested, what the control was, how many observations counted and what would make the result unreliable? **Agents → Discoveries** answers those questions for the two existing directed comparisons. It can do so with every model disconnected. A new agent cannot inherit an independent review by taking a previous agent's name or job.

This pilot needs an operator to save a page of results. It has no background importer, agent search tool or connection to prompts. It will not pick a new problem, change a setting, retire a strategy or start another test. The [coordination plan](phase-4-coordination.md#assign-work-by-capability) covers how those investigations can be staffed in future.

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

## If something changes

| What you see | What to do |
| --- | --- |
| Discoveries is off | Check all three opt-ins and the effective paper policy on the disposable profile. Source missions remain a separate view. |
| Results changed before saving | Recheck the page and review the new version. One changed result invalidates the whole pending save. |
| Save unconfirmed | Check the preview again. An exact retry can acknowledge the original count only. It cannot duplicate an import or recover an old result after permission changes. |
| A source or result is unavailable | Check the original mission, its permissions, inputs, references, review and receipts. An unavailable comparison is neither a negative measurement nor permission to repeat a test. |
| A page changed or timed out | Restart from the first page, clear filters, or open one mission. The service reports an incomplete search explicitly. |
| A review changed | Check for new results and explicitly save the update. The earlier ID remains in the audit trail. The current view hides older versions. An expired outstanding request is shown as blocked. Time alone cannot create another version. |

**Saved through (UTC)** includes current versions saved by the end of that date. It cannot recover an older, withdrawn or superseded version. Search uses only permitted comparison text. It excludes private operator reasons, prompts, response bodies and provider details. Returning to the tab rechecks the visible view. Use **Refresh history** to check again while staying on the page.

## How the pilot works

The [migration](../../forven/research_missions/finding_schema.py) adds only import receipts, version records and ordered evidence links in the profile database. Startup creates no history entries. The [verification service](../../forven/research_missions/findings.py) rebuilds measurements from the declaration and retained evidence, rechecks permissions and input identity, and verifies any completed review and disposition. A display wording change can improve a summary without creating a new measurement. A change of implementation or input that prevents verification withholds the result. The source mission remains the audit record.

The [operator API](../../forven/routers/research_missions.py) uses existing access controls. The [client](../../frontend/src/lib/api/researchFindings.ts) requests one page at a time. The [history service](../../forven/research_missions/retrieval.py) never calls a provider. It may read permitted local inputs to recheck a strategy. Local file identity is checked again under the writer without loading candles under that lock. A later external file change can still invalidate a result on the next read.

| Request | Effect |
| --- | --- |
| `GET /api/research/findings/preview` | Read a page of eligible source missions with an optional mission ID, cursor and limit of 1–20. Return new or changed items, unchanged and unavailable counts, and a digest of this exact preview. |
| `POST /api/research/findings/import` | Submit the same scope and preview digest. Revalidate and append the page in one transaction. A stale preview returns 409. A successful retry returns only the saved count. |
| `GET /api/research/findings` | Read current versions by mission, subject, conclusion, saved-through time and literal search text up to 100 characters. Use the returned cursor with the same filters. Verification has a cooperative eight-second budget. A timeout returns 408 without partial results. |
| `GET /api/research/findings/{id}` | Recheck a specific current version. Missing, superseded and inaccessible versions return the same 404. |

### Containment and remaining decisions

Remove `FORVEN_RESEARCH_PHASE3` and restart the disposable API to turn off history reads and saves. This preserves the append-only records. The two earlier opt-ins and any separately enabled schedules retain their own behavior. For binary rollback, stop the processes and restore the complete matching backup using the [recovery guide](../UPGRADE.md). Keep the database, sidecars, profile, workspace and keys together.

This is the first part of K1–K3. General historical import, a rebuildable full-text index, cross-study comparisons, correction requests, automatic guidance, exports and portfolio proposals remain open. Independent qualification needs fresh blind evidence and a separate activation decision. Keep [S6](phase-2-experiment-review.md#s6-review-proof-and-rollback), the human walkthrough and release readiness separate from automated test results.
