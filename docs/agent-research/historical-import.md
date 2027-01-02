# Historical references

The operator can keep a list of earlier work in the current paper profile. Each reference identifies an old hypothesis, source artifact, verdict memo or ordinary backtest. A reference cannot establish when a prediction was made. It carries no review authority and cannot become an experiment, finding, citation for agents, portfolio proposal or trade.

For ordinary backtests, Forven checks the status, errors, offline and protected markers, timeframe and declared window in both configuration and result metadata. A legacy job may lack a status. A failed, cancelled, queued or conflicting result cannot supply an ordinary reference. The projection omits performance and error text. Source dates and cache dates must be verifiable by the authorized cutoff.

## Walkthrough

Use the [pilot setup](phase-3-pilot.md) with an isolated, disarmed paper profile. Leave live and proprietary trading disabled. The same operator access and research switches apply as for Discoveries.

1. Open **Agents → Discoveries** without a mission filter. Expand **Historical references**. Opening the panel makes no request.
2. Select **Preview historical references**. Check the record type, source labels and short reference ID. **Unresolved link** means that timestamps or the recorded association require verification. For example, a strategy named in the backtest configuration may differ from the registration. Never treat such a row as proof that the strategy tested an idea.
3. Select **Save references** to keep only the displayed page. **Next references** advances without saving any additional pages. Closing the app is safe. A fresh preview skips every previously saved reference, including those saved just before a lost confirmation.
4. Choose **Saved references** to see the current authorized list. The UTC date filter limits the sources eligible for a preview and limits saved history to entries already saved by then. Clear an earlier date to see a new import. Search text, subject and outcome filter the comparison list only.

If the preview changes or a cursor stops working, start another preview. An unavailable source may disappear from either list. Restoring the same authorized source can make its reference visible again. A timeout or denial gives no partial page. The original record remains in its own system.

## Import contract

The private operator routes under `/api/research/history` accept `limit` from 1 to 20 (default 10), an optional opaque `cursor` and an optional timezone-aware `as_of`. Reads use a single profile snapshot. No importer runs at startup.

| Request | Effect |
| --- | --- |
| GET `/preview` | Returns unsaved pointers with a page digest and an optional continuation. |
| POST `/import` | Accepts the exact page parameters and `preview_digest`. Rechecks eligibility and commits one complete page or rejects the stale confirmation. A retry acknowledges only the saved count. |
| GET on the base route | Returns previously saved references that remain visible and match the authorized source headers. |

Two append-only tables store opaque reference IDs and import receipts. They contain no original descriptions, model output, source URLs, raw result keys, dates of market samples, performance, verdicts or private notes. The save never edits the source tables, creates a finding or touches a protected-test counter. A lookup reconstructs each visible pointer from current records. An operator cannot use a saved cursor to retrieve a withdrawn record.

## Coverage and limits

- The importer recognizes active root hypotheses from known origins. It skips deleted, archived, derived and placeholder hypotheses. A benchmark requires an authorized source type for every attached artifact, a verifiable timestamp and a source reference. Unsupported origins and ambiguous groups of more than 32 artifacts are skipped.
- A normalized memo and an inline memo at the same instant count once. Only identifiers and timestamps establish these associations. Memo bodies remain private.
- Backtests require a recorded strategy association, an ordinary backtest type and a usable market window. The importer excludes trashed records, unfinished or malformed configurations, simulations marked as what-if, held-back results and windows crossing the effective seal. It uses the stricter of today's and the requested date's holdout cutoff. The original files and performance fields are never needed.
- Missing or conflicting registration details leave an unresolved reference when the source itself is safe to identify. An unverifiable access decision, data window or ownership path prevents inclusion.
- A pointer tracks the association only. It cannot verify unchanged market data or establish an independent outcome. The list is separate from the comparison search index, Brain, bot memory and agent workspaces.

[Backend checks](../../tests/test_historical_research.py) cover two restarts, duplicate confirmations, revoked sources, concurrent withdrawal, cutoff changes, profile isolation and strict operator access. [Panel checks](../../frontend/src/tests/historicalImport.test.ts) exercise confirmation, interruptions and stale replies.
