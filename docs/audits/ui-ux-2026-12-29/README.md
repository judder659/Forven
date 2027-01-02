# Forven UI and UX review

29 December 2026 · Working tree on `plan/portfolio-manager` at `4781bd38`, including local changes

**30 December follow-up.** The three implementation passes are covered in [the verification notes](implementation.md). The observations and screenshots below describe the original review.

**Start with what users see immediately before they act.** A stop review reversed the sign of an estimate. A keyboard shortcut changed the strategy while focus was in the sidebar. A failed filter left a different run available to resume. The same problem occurs in research. The evidence display can say “every check passed” when none of five checks ran.

The existing visual system works well for a populated desk. Keep the dark panels, IBM Plex typography, aligned figures, visible simulation tag and chart beside the position. Spend the design effort on the transition between states, especially waiting, empty, failed, reviewing and returning to a task.

| Delivery order | Outcome | Work | Exit condition |
| --- | --- | --- | --- |
| 1 · Before the next operator release | A review identifies the right object, scope and consequence | 01–06, 16, 18–20, 21b | Every affected action passes the fixture and cancellation checks below |
| 2 · Next workflow pass | Users can trust status, recover and continue the same research | 07–12, 21a and 21c | Interrupted requests and round trips preserve identity and disclose uncertainty |
| 3 · Layout and navigation | The primary task stays visible on a phone, laptop or keyboard | 13–15, 17 | A user can reach the next step without hunting through empty panels or unrelated controls |

These are proposed priorities. Each numbered item is independently testable. An observed issue came from the running interface. A source finding is a reachable code path that still needs a dedicated reproduction. File references below start at `frontend/src` unless marked otherwise.

## 1 · Protect the decision

### 01 · Show the signed outcome in stop review

**Observed · Desk.** A simulated long of 2 BTC entered at $95, marked at $100, showed +$4 at its $97 stop. Moving that stop to $98 displayed “Loss if it fills −$6.00”. With this fixture the estimate is **+$6 before exit costs**. The review also omits the strategy, side and asset. [Position](screens/populated.png) · [Confirmation](screens/stop.png)

Use one signed estimate for the card, move-stop review and move-to-entry review. Show the strategy, mode, side, quantity, asset, old and proposed stop, and **Estimated P&L at stop**. State the cost basis and any exclusions. Preserve position verification and confirmation.

**Pass when** profitable, losing and breakeven stops agree in both directions across paper and mocked live views. Missing prices remain unknown. Cancel generates no order request.

Source · `lib/components/trading/desk/TradingDesk.svelte` lines 662–666 and 700–706, `DeskPositionCard.svelte` lines 53–55 and 114–117.

### 02 · Keep the action target stable while using the keyboard

**Observed · Desk and Settings.** With BTC selected, focusing the Dashboard link and pressing Arrow Down selected ETH and changed the URL while focus stayed on Dashboard. In the factory reset confirmation, Shift+Tab reached the background “Keep” checkbox for system documents. Escape left the dialog open. The confirmation phrase remained required.

Limit row shortcuts to the focused strategy list, honor handled events and suspend shortcuts while a dialog or helper has focus. Use the native modal pattern in `lib/components/forven/OperatorReview.svelte` for reset. Freeze the reviewed categories, focus Cancel, show failures inside the modal and return focus to the opener.

**Pass when** arrows, J/K and number keys in the sidebar, helper and global dialogs leave the desk unchanged. Tab cycles inside reset. Escape cancels and the exact phrase is still required. Mock all reset requests.

Source · `lib/components/trading/desk/TradingDesk.svelte` lines 445–462 and 775–796, `lib/components/settings/sections/SettingsDangerZone.svelte` lines 62–88 and 143–195.

### 03 · Make bulk selection explicit in The Forge

**Observed · Research.** With 101 matches and a 100-row page, the header checkbox selected 101. The toolbar simultaneously said “101 shown”, “101 selected” and “Select all 101 matching”. Permanent deletion confirms a count. The checkbox’s accessible label does describe the broader scope. [Selection on page 1 of 2](screens/bulk.png)

Show **1–100 of 101**. Select the current page first. Offer **Select all 101 matching** as a separate action, then show how many are off-page. Preview the affected strategy IDs, filter and action in destructive reviews. Invalidate the review if the target set changes.

**Pass when** the first click selects exactly 100, the explicit second step selects 101, and cancelling sends nothing. Repeat in the Graveyard, after filtering and after a refresh. Keep server gate checks for every strategy.

Source · `routes/lab/+page.svelte` lines 318–328, 757–795, 1262–1293 and 1710–1767.

### 04 · Prevent stale run actions and make model spend explicit

**Observed · Agents.** Switched from Blocked to Failed and returned an HTTP 503 for Failed. The old blocked task remained actionable under Failed. One click on Resume immediately issued a request, intercepted in the test. Overview already asks before resuming. [Failed filter with a blocked row](screens/runs.png)

Tie each response to the current agent and status filters. Ignore superseded responses. Disable actions on stale rows and in their detail panel. Use one review for row, detail, bulk and Overview actions showing run IDs, agent, stop reason and model spend. Preserve mission-specific ownership.

**Pass when** delayed or failed requests cannot expose actionable rows from another filter. Cancel sends zero requests. Confirm sends one request per reviewed eligible run and reports any refusals inline.

Source · `lib/components/agents/RunsView.svelte` lines 101–143, 211–224 and 261–316, `routes/agents/+page.svelte` lines 367–377.

### 05 · Reconcile mode, network and actual exposure

**Observed with conflicting inputs · Shell and Dashboard.** The heartbeat reported zero and the fleet reported one armed bot. The header remained “Paper · testnet configured” while Dashboard said “Live · testnet (simulated) · 1 bot” and correctly warned about disagreement. [Conflicting status](screens/conflict.png)

Use the same current exposure summary for both surfaces. Keep configured mode, network and observed activity distinct. On conflict show **Counts disagree · Review exposure** globally, including any positive evidence. Keep the network visible. When a required source is pending, use **Checking exposure**. Show verified alerts and emergency controls throughout.

**Pass when** the shell and Dashboard agree through zero, positive, stale, conflicting and recovering reads. Preserve the dedicated shared-account status path. Do not infer eligibility from these labels.

Source · `lib/components/forven/GlobalControlStrip.svelte` lines 96 and 344–394, `routes/+page.svelte` lines 158–163, `lib/utils/liveDashboard.ts` lines 35–59.

### 06 · Correct the explanation of live halts on Paper Risk

**Observed and backend-tested · Risk.** Paper Risk says “Live account halts pause paper trading too” and “Mirrors live kill switch”. The desk says paper ignores account halts. Two isolated tests confirm that the account kill switch blocks live opens while permitting otherwise eligible paper opens, and that the live flatten operation leaves paper rows open. [Paper Risk](screens/paperrisk.png) · [Desk explanation](screens/journal.png)

Label the live status **Live account · reference**. Explain that the account kill switch applies to live exposure. Show paper-specific restrictions separately. Align the summary, limit footer and activity timeline. Distinguish account protection from stopping processes or pausing a particular paper strategy.

**Pass when** the same simulated halt yields compatible wording in all four places. Run the existing backend tests unchanged. No risk policy changes are needed.

Source · `routes/risk/+page.svelte` lines 103, 130 and 564–568, `lib/components/risk/RiskOverview.svelte` line 162 and `overview.ts` line 184. Repository tests · `tests/test_risk_module.py` line 258 and `tests/test_kill_switch_close_integrity.py` line 45.

## 2 · Make uncertainty and recovery visible

### 07 · Only show a clean record when the evidence covers it

**Observed · Desk.** A journal 503 produced a green “No refusals in the last 30 days”. “Evaluated on schedule” appeared above “No scanner check recorded yet”. The desk also drops the truncation flag on a 600-event global read. [Strategy explanation during failure](screens/journal.png)

**Source findings.** The interactive risk panel substitutes hard-coded caps and zero missing stops for absent fields. The Agents summary can count unverified approvals as zero while its Decisions panel shows an error.

Follow the existing fills pattern. Track loading, complete, partial, stale and unavailable separately. Display last successful time and Retry where appropriate. Ask for strategy-specific history before asserting a complete window. Preserve real zeros.

**Pass when** a failed first read, failed refresh, missing cap, absent scan, truncated window and failed approvals read each show the correct limitation. Only a successful complete read can show an all-clear state.

Source · `lib/components/trading/desk/TradingDesk.svelte` lines 312–327, `DeskWhyPanel.svelte` lines 51–73 and 141, `DeskRiskPanel.svelte` lines 54–63 and 89–95, `routes/agents/+page.svelte` lines 300–312, `lib/components/approvals/DecisionsPanel.svelte` lines 63–70.

### 08 · Make the first dashboard readable during startup and on phones

**Observed.** While the initial reads were pending, a large “Unavailable” wallet message directed the user to Live Trades. Once settled, the page correctly offered a simulated backtest. On a phone, a single critical alert had 95 px for 219 px of content. Dismiss was visible, but the full reason depended on hover. [Loading](screens/home1366.png) · [Settled phone](screens/settled390.png)

Keep the heading and confirmed alerts in place while checking the account. Reserve wallet failure wording for a settled failure. On narrow screens put severity, count and time on the first line, wrap the reason below, and make the newest alert expandable even when it is the only one. Group optional provider setup below the primary paper task for manual users.

**Pass when** slow successful startup never flashes a wallet fault. At 320 and 390 px users can read the reason and reach emergency controls without hover, dismissal or horizontal scrolling.

Source · `routes/+page.svelte` lines 158–163 and 230–242, `lib/components/dashboard/AccountTiles.svelte` lines 61–67 and `CriticalAlertsBanner.svelte` lines 113–151.

### 09 · Shorten setup and make failures recoverable

**Observed.** The five-step guide explains the offline example, but Welcome has no direct launch. A simulated 503 when saving Skip left the wizard open with no visible save error. [Welcome](screens/welcome1366.png)

Add **Try the offline example** and **Continue setup** on Welcome. Preserve explicit data installation and Run actions. Keep setup resumable. Put an inline error and Retry beside the failed action. Route backdrop, Escape and close through the same draft and busy checks. Track starter jobs by ID across steps so the summary can distinguish queued, complete and failed work.

**Pass when** one action reaches the prefilled editor without a wallet, provider or background download. A failed save retains the current step. Backdrop dismissal cannot discard wallet edits without review. An unrelated download cannot mark setup ready.

Source · `lib/components/wizard/SetupWizardModal.svelte` lines 33–73, 195–201, 231–260 and 319, `steps/MarketDataStep.svelte` lines 147–186 and `steps/ReadyStep.svelte` line 141. Backdrop and job handling are source findings.

### 10 · Open the requested report and preserve strategy identity

**Observed.** With an ADX Trend draft saved, opening the ADL example from history and clicking “Run a backtest” restored ADX Trend. A resume notice appeared, but the user had asked from ADL. The saved report also sits below a new one-year run form, while the example covers three months. [Desktop report](screens/fullreport.png) · [Phone layout](screens/fullreport390.png)

When a result ID is present, put the saved run, dates, evidence status and out-of-sample metrics first. Collapse new-run controls under **Set up another run**. Pass the strategy explicitly. Offer a mismatched draft separately and keep it recoverable. Never promote example results to evidence.

**Pass when** report B opens above the new-run form on direct load, refresh and history navigation. Starting from B selects B or explains why it cannot load. Draft A remains available. No run starts automatically.

Source · `routes/lab/strategy/[id]/+page.svelte` lines 5855 and 6233–6249, `routes/backtest/new/+page.svelte` lines 647–661 and 680–709.

### 11 · Preserve research context across links

**Source findings.** “Get this data” passes only a symbol, so an absent 4h series can become a 1h request with other streams. The Forge detail return path omits search, sort, filters and page.

Carry the supported series fields through the existing prefill helper. Explain unavailable venue or stream choices. Save the Forge view and focused row in the URL or session, following Backtest history’s existing example. Clear bulk selection on return.

**Pass when** a 4h request retains the intended market, interval and venue through review. Filtering, opening page two, inspecting a neighbor and returning restores the shortlist and focus.

Source · `routes/data/series/[symbol]/[timeframe]/+page.svelte` lines 280–286, `routes/data/get/+page.svelte` lines 66–75 and 175–178, `routes/lab/+page.svelte` lines 514 and 1892.

### 12 · Preserve an uncertain idea submission

**Observed.** The dialog reuses a submission ID on retry while open. After a simulated lost response, closing and reopening cleared the draft. Retyping the same text produced two distinct submission IDs. Re-entering the same idea after a lost response can create another task.

Keep the pending submission in memory until resolved or explicitly discarded. Offer **Retry same submission** and link a confirmed receipt to **View task**. A deliberate new submission gets a fresh ID.

**Pass when** losing a response after acceptance, dismissing, reopening and retrying yields the original task. Verify that intentionally submitting another idea still works.

Source · `lib/components/lab/SubmitIdeaDialog.svelte` lines 42–59 and 100–166, `lib/utils/navigationLinks.ts` lines 16–24. Extend `frontend/journeys/idea-submission.spec.ts`.

## 3 · Improve layout and navigation

### 13 · Give empty views a useful next action

**Observed.** The empty Paper chart reserves 440 px and separates its explanation and link by roughly 220 px. The neighboring panel asks users to select a strategy when none exist. Empty All Trades puts part of its link off-screen inside a 683 px table on a 390 px viewport. Backtest history retains a 1,280 px table even at zero rows. [Paper Trades](screens/paper390.png) · [All Trades](screens/trades390.png)

Use one compact block above the table or chart area. For an empty library give a reason and one next action. For zero matches keep filters visible and offer **Clear filters**. For failed loads keep a visible retry. Show secondary panels only when their required data exists. Keep the full table for populated desktop use.

**Pass when** all text and the next action fit at 320 and 390 px with no sideways swipe. Clearing a filter restores the previous data. A read failure never invites the user to create duplicate work.

Source · `lib/components/trading/desk/TradingDesk.svelte` lines 1017–1039, `routes/all-trades/+page.svelte` lines 663–667 and `routes/lab/backtests/+page.svelte` lines 286–315.

### 14 · Separate navigation from filters and update status

**Observed and source review.** Fills, Performance and Risk sit behind a sliders icon in the desk. The Forge calls the WebSocket connection “Live” beside Live and Live probation stages. Risk and PnL Calendar start on Live even from a paper workspace. Risk’s default is deliberate and tested.

Use **Streaming**, **Polling** or **Updated … ago** for freshness. Make the desk views visible at wide widths, with **More views** beside the tabs at narrow widths. Keep Filters independent. For paper entry points link to the explicit paper scope. Preserve direct live links, existing default monitoring behavior and all exposure warnings.

**Pass when** users can open each view by keyboard and pointer without toggling filters. Paper links retain scope on reload. A change of view cannot change execution mode. Freshness always reads differently from execution.

Source · `lib/components/trading/desk/DeskBlotter.svelte` lines 56–83, `routes/lab/+page.svelte` line 1471, `routes/risk/+page.svelte` line 61 and `routes/pnl-calendar/+page.svelte` lines 35 and 185–189.

### 15 · Give explanations room and provide a keyboard shortcut to content

**Observed.** On the Data page at 390 px, the fixed action group squeezes the missing series explanation into a handful of characters per line. The shell’s navigation, notifications and operator controls precede page content in the tab order. [Data attention list](screens/data390.png)

At narrow widths put asset, interval and status on the first line, the reason at full width and the actions below. Apply the pattern to long alert and recovery rows. Keep the existing desktop density and Comfortable spacing preference. Add a first-focus **Skip to page content** link that targets the route container after the global controls.

**Pass when** reasons remain legible with long venue names at phone width, including Comfortable spacing. Tab, Enter, Tab reaches the first route control on Dashboard and Forge. Test with notices visible and the helper open.

Source · `routes/data/+page.svelte` lines 264–309, `routes/+layout.svelte` lines 337–356 and 424–430, `app.css` lines 132–142.

## Additional checks by workflow

These findings belong in the delivery passes above. The numbers match the reproduction files.

### 16 · Report actual test coverage · Pass 1

**Reproduced in the frontend display functions.** Both a held-back review and a configuration hold render as **Pass · thin**. With a positive out-of-sample return, five unrun checks and a missing, errored or unavailable holdout, the headline says **every check passed**. Measured pass and fail controls render correctly.

Keep the hold reason visible. Derive completion from required checks and their current evidence. Reserve an all-passed claim for a complete set of measured passes. A positive result with unrun checks could read **Profitable out of sample · 0 of 5 checks run**. Keep approval holds, unavailable evidence and measured failure distinct. Verify with synthetic summaries only, without spending a held-back test.

Source · `lib/utils/strategyContainer/evidence.ts` lines 546–568 and 622–628, `lib/utils/strategyContainer/verdict.ts` lines 239–256. [Checks](checks/evidence.spec.ts)

### 17 · Keep controls usable when the Helper is open · Pass 3

**Observed.** At 390 px the health trigger works, but the Helper covers its Diagnostics link. At 1366 px the docked Helper covers both Save all and Revert all. On touch, an invisible Mute button accepted a tap and attempted to change the approval notification preference. The test intercepted that request.

Reserve dock width for the fixed save bar. Present popovers above the Helper or collapse the overlay when opening them. Make covered content inert and restore focus. Put Mute in a visible menu with the category name and an undo action. Keep locked alerts protected. Verify the destination of each click by hit-testing the control, including after transitions.

Source · `routes/+layout.svelte` lines 339–355 and 424–446, `lib/components/AIChatPanel.svelte` lines 630–636, `lib/components/NotificationCenter.svelte` lines 158–199. [Checks](checks/overlay.spec.ts)

### 18 · Bind data actions to the last verified preview · Pass 1

**Observed with synthetic previews.** Changing a CSV’s time zone from UTC to New York and failing the second preview left Import enabled. A two-interval estimate with 4h blocked offered **Start 1 download** but sent both 1h and 4h to the intercepted endpoint.

Only enable Import for a successful preview matching the current file, parsing settings and destination. Invalidate it immediately on input changes. For mixed estimates either require resolution or offer the exact permitted subset for review. Require the displayed count and item identities to match the request. Keep server-side validation intact.

Source · `routes/data/import/+page.svelte` lines 54–62, 93–105 and 290, `routes/data/get/+page.svelte` lines 205–235 and 511–517. [Checks](checks/data.spec.ts)

### 19 · Separate exchange exposure from strategy counts · Pass 1

**Observed with testnet fixtures.** A signed report with stale exchange observations, unknown venue quantity and zero recorded strategy legs produced **Account is flat**. A separate current fixture labeled $11.45 of stressed loss as **total at stops**.

Show **Exchange exposure unknown** until a current observation establishes the quantity. Distinguish verified net zero with opposing strategy legs from a book with no legs. Label stress as **Projected loss under stress** and show stop risk only from a stop-risk measure. Verify all four states, retaining any protection warnings and the existing read-only behavior.

Source · `routes/risk/+page.svelte` lines 94–99 and 596–603, `lib/components/risk/RiskOverview.svelte` lines 171–183 and 245–249. [Checks](checks/operator.spec.ts)

### 20 · Bind Strategy Creator work to its source · Pass 1

**Observed with intercepted writes.** Opening BTC revision 1, editing its name and browsing a newer ETH revision without opening it caused the BTC overwrite to send `expected_version=2`. A separate failed ETH preview left the prior BTC return of +12.3% on screen without identifying it as an older result.

Keep the originally opened revision with the draft. Reject conflicting overwrites, preserve edits and offer Reload or Save as new. Invalidate all preview-dependent figures immediately when inputs change. After a failure show the error and identify any retained result by its original market, parameters and date range.

**Pass when** a library refresh cannot advance the draft’s expected revision, and a failed ETH request never shows BTC figures as current. No actual library overwrite was performed.

Source · `routes/strategy-creator/+page.svelte` lines 591–705, 921–935, 1057–1093 and 1639–1687. [Checks](checks/creator.spec.ts)

### 21 · Make save scope and failed reads explicit · Passes 1 and 2

**Observed with mocks.** The Research panel’s global Save all submitted a grid change and omitted a feed coverage change from 50 to 70. Leaving and returning restored 50 without a warning. Clearing that field and using local Save sent zero, which disables the check. In Diagnostics a failed Inbox read showed both the error and “No actionable notifications”.

First require an explicit zero and block invalid or blank values. Include local changes in review or clearly label each save scope and guard navigation. Then limit the empty Inbox state to successful reads and add Retry.

**Pass when** users see exactly what will be saved, both save orders retain unsaved edits, and failed reads carry no all-clear message.

Source · `lib/components/settings/blocks/ResearchBlock.svelte` lines 50–68, `lib/components/settings/ResearchSettingsPanel.svelte` lines 170–183 and 365–371, `lib/components/diagnostics/NotificationsInbox.svelte` lines 84–99 and 224–234. [Checks](checks/settings.spec.ts)

## Verification and handoff

The review covered 18 route destinations at 1366 × 768 and 390 × 844 CSS pixels, plus the welcome state, populated desk, synthetic failures and an offline saved result. The 15 linked screenshots are a selection. All browser tests used desktop Chrome, including narrow viewport and simulated touch checks. No physical-device or screen-reader testing, user interviews, production account checks or live orders were performed.

A disposable profile ran the control plane with paper execution, mainnet disabled and separate market data, results and custom strategy paths. The offline journey used the shipped BTC sample. A stopped scheduler, missing providers and unknown account status are expected in parts of this setup. They helped test presentation and are not recorded as service faults.

**Existing coverage.** The repository’s Chromium and first-run projects passed all 91 cases across runs. The initial three-worker run passed 88, timed out waiting for the selected account in one pool case and skipped two dependent journeys. Those three passed together on a focused single-worker rerun. Keep the timeout on the watch list. Two isolated backend tests for item 06 also passed. These results do not establish that the UX findings have been fixed.

**Audit baseline.** The custom checks recorded 27 symptoms across focused runs. Two probe selectors were corrected and their cases rerun successfully. The results combine the completed observations.

**Run the audit.** With the project’s Python environment active, supported Node on PATH, existing frontend dependencies installed and Playwright Chromium available, run from the repository root.

```bash
python docs/audits/ui-ux-2026-12-29/reproduce.py
```

Use `--browser /usr/bin/google-chrome` for the browser used in this review. Use `--grep 'first page versus'` for the bulk selection case. The [runner](reproduce.py) copies the current source and installed frontend dependencies into a temporary directory and starts isolated loopback services on two free ports. It reads no operator profile or repository environment file. The probes intercept mutations and use synthetic records. The printed evidence directory contains a JSON observation for each check and screenshots for browser checks. The temporary app and profile are removed after the run.

A completed probe means the observation was collected. **REVIEW** means the defect reproduced. **CLEAR** means the specific symptom was absent. Exit code 0 indicates successful collection, and `--strict` returns 2 for reproduced findings. A broken fixture, changed selector or server error requires investigation. Use [the recorded observations](observations.json) to compare a later run. The follow-up adds automated checks for the two round trips in item 11 and both save orders in item 21. The repository browser suites also exercise the linked report, desk navigation and skip link.

**Before closing a finding**, add the positive assertion to the relevant existing frontend suite. Run a direct load, in-app navigation, keyboard path and failure-to-recovery case. Preserve confirmation, account checks, kill switches, server gates and paper defaults. No recommendation requires changing exchange behavior or consuming holdout evidence.
