# Forven UI changes and verification

30 December 2026 · Follow-up to [the original review](README.md)

## What changed

| Pass | Changes | What to try |
| --- | --- | --- |
| 1 · Review decisions | The desk uses the same signed stop estimate throughout. Reset, Forge and agent reviews identify the target. The header and Dashboard share exposure status. Risk distinguishes simulated restrictions, exchange observations and stress estimates. Research checks, previews, revision checks and coverage inputs no longer present missing information as success. | Select the first page of a 101-row list. Confirm that 100 are selected, select all matches, review the 101 IDs and cancel. |
| 2 · Resume interrupted work | Journal, approvals, wallet and Inbox reads distinguish missing or delayed data. Welcome links to an offline example. Reports open on the requested run. Forge and Data links keep their context. An interrupted idea can reuse its original receipt. Research changes stay separate from grid updates. | Open a saved report with a different manual draft already saved. Verify the market, dates and out-of-sample figures above the collapsed setup form. Open the requested strategy, then follow the link back to the previous draft. |
| 3 · Layout and navigation | Empty trade and report views show a next action. The desk separates views from filters. Paper links keep their scope. Data explanations wrap, keyboard users can skip the shell, and the Helper leaves toolbar and save actions available. Notification muting has a visible review and Undo. | At 390 px, open the Helper, then System health and Diagnostics. At desktop width, dock the Helper alongside Settings and use both save-bar controls. |

## Deliberate choices

- A mixed estimate with a blocked interval requires resolving the conflict before review. No subset is silently submitted.
- **Save Research Settings** covers the Research panel. **Save all** covers other settings. The bar calls out pending panel edits, and leaving the panel requires a decision. Each write includes only its own changes.
- A lost idea receipt stays in memory for this tab until a successful retry or explicit discard. A page reload or closing the tab clears it. Manual backtest drafts use session storage, and explicit strategy links have separate drafts.
- Paper remains the default. No exchange implementation, approval rule, eligibility gate, account limit or held-back sample was changed.

## Results on 30 December

- Svelte reported zero errors and zero warnings. All 1,814 frontend tests passed across 160 files.
- All 95 browser cases passed across runs. The first run passed 88 cases. Five desk tests still used an old button or an incomplete journal fixture, so the two dependent first-run journeys did not run. After updating those fixtures, the five desk cases, both journeys and three cross-checks passed together.
- Both existing backend checks for paper trading during a live account halt passed unchanged. Only those two backend tests were run.

## Repeatable checks

Use the [project test setup](../../FIRST_RUN_CHECKLIST.md) with the Python test dependencies, a supported Node version, frontend dependencies and Chromium. Use an isolated profile. Run from the repository root.

```sh
python docs/audits/ui-ux-2026-12-29/reproduce.py --strict
(cd frontend && npm run check && npm test -- --maxWorkers=4)
(cd frontend && npm run test:e2e -- --workers=2)
python -m pytest tests/test_risk_module.py tests/test_kill_switch_close_integrity.py -q \
  -k 'test_kill_switch_does_not_block_paper_opens or test_kill_switch_flatten_spares_paper_rows'
```

The [original observations](observations.json) remain unchanged. The [follow-up observations](after.json) include all 27 original cases plus the two research round trips and a second settings save order. The isolated audit ran 27 tests covering 30 observations with no reproduced findings. The audit intercepts writes, uses synthetic account data and supports `--browser /usr/bin/google-chrome`. The separate first-run journey uses the bundled BTC data and a disposable paper profile.

These checks cover desktop Chrome, narrow viewports, keyboard paths and simulated touch. They do not cover physical devices, screen readers or real trading accounts.
