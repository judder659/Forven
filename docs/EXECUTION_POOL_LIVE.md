# Shared capital pilot — operating and acceptance guide

**Local release candidate. Paper is the default. Trading is unapproved.** This guide covers the separate Hyperliquid pilot. The [R8 guide](EXECUTION_POOL_R8.md) covers the interactive exercises. The installed command with no arguments performs a disconnected check. Installation, study registration, viewing a receipt and signing a mandate cannot by themselves start trading.

## Decision before deployment

| Decision | Required evidence | On a missing or failed check |
| --- | --- | --- |
| Can the build be evaluated? | Verified file inventory and identical backend build ID across roles, selected paper profile, approved strategy bindings, authentic data, synchronized clocks | Stay in paper. Resolve drift or incomplete research before registering. |
| Can this policy be considered? | Advance registration, uninterrupted forward study, complete matched observations and after-cost comparison under ordinary and adverse assumptions | Keep monitoring under a valid registration. A missing interval or changed design requires a new prospective window. |
| Can this account enter the pilot? | Confirmed identity, exact route certification, a flat account, independent inventory, capacity for each admitted direction, verified remote restore, response drills and two independent signatures | Withhold approval. Do not adopt, cancel, or flatten a pre-existing book to make the check pass. |
| Can this signer take custody? | Exclusive authority, prior writer fenced, healthy guardian and watchdog, live control witnesses, complete qualifying paper receipts, two quiet venue checks at least 60 seconds apart | Start paused. Resolve every open issue and repeat the handoff. |
| Can an order be sent? | Explicit arm, separate resume, current eligible signal, per-order economics, risk, depth, precision, identity, exposure and protection checks | Refuse new risk. Continue authorized recovery and verify every effect independently. |

The real account has **no verdict from this package**. No credential, operational profile, real order, account census, remote restore, independent evidence or trading authority is included. Test times, reports, prices and balances are synthetic. A successful local check cannot establish future performance or a guaranteed maximum loss.

## Scope of the first pilot

- Start on one explicitly identified account and network, with a separate approved agent, native perpetuals and **one instrument for the first pilot**. Multiple qualified strategies can share that instrument. Supported routes include Standard cross margin, Unified cross margin and separately certified Unified 1× isolated margin. Vaults, portfolio margin, foreign orders, untracked inventory and an unverified agent fail admission. See [account modes](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes) and [perpetuals data](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals).
- A reviewed expansion can add strategies or markets. The adapter caps stress at the lower of the signed dollar amount and 1% of eligible equity. Leverage must be integral and at most 3×. The daily-loss and drawdown limits cannot exceed 3% and 5%. Tighter operator settings bind. Gaps, liquidations, failed stops and outages can cause larger losses.
- The pilot uses shared capital. Waiting strategies hold no standing allocation. Live reservations, automatic scope expansion, scheduled partial exits and contracts with a maximum holding time are outside this pilot. The rehearsal can evaluate broader designs. Supported order sizing follows the frozen execution contract and quote, including cost, liquidity, stop, exit and lot constraints. There is no automatic minimum-size top-up.
- Separate strategy legs retain direction, fill history, leverage assumptions, protective thresholds and attribution. The venue sees a signed net quantity and one coin leverage. Simultaneous equal opposite quantities can give a flat venue while liability, monitoring and future margin requirements remain. Closing one leg can require a new position. That action needs signed reopening permission, an eligible state, fresh capacity, independent coverage and a new check. A reversal first reduces only to zero. The residual waits for a new reconciled decision. Never assume P&L equivalence with separate wallets.
- A signer needs matching leases, a trusted build and active custody even to reduce. The protected window is finite. Arrange staffed intervention well before `protect_until_ms`. A hard halt, lost custody or process death can leave positions open. An exchange stop cannot protect virtual legs that offset to zero.

## Disconnected checks

Run from the isolated source environment or matching installed wheel. Use a disposable home, separate market data, results and strategy directories, with no broker secrets. These commands are read-only apart from shell redirection into a private evidence directory.

```bash
python -m forven.exchange.pool_live --help
python -m forven.exchange.pool_live build-id
python -m forven.exchange.pool_live schemas > "$EVIDENCE/schemas.json"
python -m forven.exchange.pool_live check
python -m forven.portfolio.pool_drill
```

An unconfigured check returns exit 2 with `external_trust_required`. It distinguishes absent inputs from observed failures. With current receipts, `monitored` describes a point-in-time, independently reviewed runtime. The check never grants order authority and always reports `activation_allowed=false`. The drill uses an isolated in-memory venue.

## Roles and custody

Use dedicated POSIX service identities and independent fault domains. Each root must be a new absolute path under an existing protected parent. No symlinks or shared writable directories. The service creates `in/` and `out/`, private files and a `service.json` binding. Maintain owner-only directories (0700) and regular files (0600 or read-only 0400), one link each. Never pass secrets as command arguments, publish them in the UI, or share a service root between roles.

Provision `Trust` out of band. It identifies the environment, owner, agent, deployment and five distinct role names and public keys. Check the trust digest over a separate trusted channel on every host. A locally supplied digest cannot authenticate its own origin. Role files contain a 32-byte Ed25519 seed in hex matching the pinned public key. The signing agent has its own exchange key. Only that service receives `agent.key`, a 32-byte hex agent key with an optional `0x`. It must match the approved agent and must never be the owner's wallet key. Follow [API wallet and nonce guidance](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/nonces-and-api-wallets).

| Role | Local material | Responsibility |
| --- | --- | --- |
| scanner | Explicit dedicated paper profile, no signing key | Evaluate current research and the accepted shared execution kernel. Isolate custom strategy code from all credentials. |
| recorder | `observer.key`, `campaign.sqlite` | Record an independently observed, preregistered comparison. Protect the append-only archive. |
| reviewer | `reviewer.key` | Register the design, verify paper history, examine all evidence and sign the reviewed packet. |
| operator | `operator.key` | Independently examine the handoff, approve the mandate and issue scoped commands. |
| guardian | `guardian.key`, `guardian.sqlite` | Grant exclusive 15-second leases and permanently revoke old epochs. Keep this database outside restorable application state. |
| observer | `observer.key`, read-only access to the named application profile | Check current controls and issue short-lived signed observations. It shares the designated observation principal with the recorder. |
| watchdog | `watchdog.key`, signed public feed only | Independently check the session, supervision, net position, protective deadlines and freshness. Page on alarms and missing heartbeats. |
| signer | `agent.key`, `ledger.sqlite`, separately stored `fence.sqlite` and `requests.json` | Reconcile, size, submit and protect. Keep the anchor on independently persistent, non-rollback storage. |

The scanner, recorder, reviewer, guardian, observer, watchdog, operator and signer are separate service processes. Use a trusted deployment for encrypted, authenticated file delivery, source ownership checks, network isolation, immutable executable files and paging. The package implements the endpoints of this handoff. It does not install infrastructure, create accounts, provision production secrets or send files to another machine.

## Prepare an evidence-only study

Here `pilot` is a shell function for the installed command. The examples use named paths to pre-provisioned inputs. All document times are UTC milliseconds, monetary and size values use exact decimal strings and identifiers come from the local program. The exported schemas describe each document. Treat `trust.json`, balances and trading decisions as private even when they contain no secret key. No network inspection or service startup is part of the disconnected smoke test.

```bash
pilot() { python -m forven.exchange.pool_live "$@"; }
pilot scope --trust "$TRUST" --metadata "$META" --coin "$COIN"
pilot init --trust "$TRUST" --role scanner --root "$SCANNER"
pilot init --trust "$TRUST" --role reviewer --root "$REVIEWER"
pilot init --trust "$TRUST" --role recorder --root "$RECORDER"
pilot init --trust "$TRUST" --role operator --root "$OPERATOR"
```

Run only the command for each host's role. `META` is a previously retained raw native perpetuals metadata object. Omitting both metadata and coin gives just the local public identities. Use the calculated account key for `--account`. Do not use a wallet address in its place. Initialization creates empty stores once and generates no keys.

### 1. Screen the selected paper cohort

In a credential-free scanner environment set `FORVEN_ALLOCATION_MODE=pool`, `FORVEN_EXECUTION_MODE=paper` and an explicit `FORVEN_HOME` pointing at a dedicated paper profile. Keep mainnet disabled. Explicitly isolate `FORVEN_DATA_DIR`, `FORVEN_REPO_RESULTS_DIR` and the custom strategy directory. The requested database must match the profile exactly. Use the accepted data sources and live clocks. Simulated paper shortcuts cannot qualify.

```bash
pilot screen --trust "$TRUST" --root "$SCANNER" --profile-db "$PAPER_DB" --strategy "$STRATEGY"
```

Repeat the `--strategy` option for each selected version. `out/research.json` separates current reviews from holds. Screening checks existing verdicts and sealed evidence without submitting a new held-back test. The incumbent remains barred from execution. A paper label, chart, performance ranking or old live position never substitutes for version-bound evidence.

For an already admitted trial on the same account, use the [existing trial screen](EXECUTION_UPGRADE.md#screening-an-existing-trial) with `--existing` in a separate invocation. This preserves verifiable historical research, locks the existing tier and keeps the current execution and prospective checks. An ordinary screen never falls back to an old trial.

Choose `PaperPolicy` per registered application. The frozen monthly pace selects fast (at least 12 closes), regular (3 to under 12), or slow (under 3 and positive). Missing pace requires evidence. Each cell below gives completed paper cycles and monitored days.

| Preset | Fast | Regular | Slow |
| --- | --- | --- | --- |
| Balanced | 5 and 3 | 3 and 7 | 1 and 14 |
| Faster | 3 and 2 | 2 and 5 | 1 and 7 |
| Stricter | 8 and 7 | 5 and 14 | 2 and 21 |

The presets govern the new check. Existing research, robustness, paper confirmation, cost and holdout requirements still apply. Account for outages, refused, missed and divergent decisions and every partial. Only complete reconciled cycles with verified costs count. Live verification uses a separate setting of one to five completed cycles. A completed cycle alone cannot override a hold.

### 2. Freeze the comparison and release policy

Fill a `Blueprint` using `scope`, the selected research records, accepted contracts, explicit risk settings, instrument revision and a reviewed future window. Include each independent source digest. The required entries in `study.sources` are defined by `forven.portfolio.pool_campaign.REQUIRED`. Name the actual threshold derivations, policy, balances, fee assumptions and universe. Retain the underlying records. The study plan must cover enough UTC days, independent blocks, families, regimes and trading opportunities.

```bash
pilot draft --trust "$TRUST" --root "$REVIEWER" --blueprint "$BLUEPRINT"
pilot examine register --trust "$TRUST" --document "$REVIEWER/out/design.json"
```

The compiler constructs `design.json` and `mandate.json`. It derives identities, calendar and eligibility bindings. Each unique bar close and each UTC day is represented. Use a positive scan delay inside the approved signal lifetime, sufficient for the kernel to receive and evaluate a *closed* bar. Rehearse this with measured scanner latency. The capture lag must also accommodate arrival, horizon and markout quotes. A monthly calendar bar is unsupported.

Read the actual document as well as its summary. Verify the selected network, owner, custody horizon, deployment, caps, directions, leverage, fee floors, routes, thresholds, paper policy, monitor identities, emergency automation and consent rights. On the reviewer host, only after independent authorization, sign the examined document with the separately checked values.

```bash
pilot sign register --trust "$TRUST" --root "$REVIEWER" --document "$REVIEWER/out/design.json" --account "$ACCOUNT" --confirm-document "$REVIEWED_DIGEST"
```

Deliver `out/study.json` to scanner and recorder. Registration and the recorder's first durable event must both precede the first evaluation. Keep the signed study immutable. Refreshing only the current passing report version at handoff is supported if the scope and declaration remain identical. A build, route, account, signal, costs, template, policy, roster or design change requires a new comparison.

### 3. Record both independent inputs

On their respective hosts start the evidence-only roles before evaluation. These commands never send exchange orders. The research scanner can still need its configured market data supply.

```bash
pilot scanner --trust "$TRUST" --root "$SCANNER" --study "$STUDY" --profile-db "$PAPER_DB"
pilot record --trust "$TRUST" --root "$RECORDER" --study "$STUDY"
```

Use the following recorder inbox contract. All referenced raw observations must be independently retained and traceable. A trusted operator-supplied sensor and authenticated delivery are prerequisites. Publishing self-reported success flags or fabricated zeros would invalidate the evidence.

| Recorder input | Required content |
| --- | --- |
| `health.json` | `Health` from an independent continuous monitor. Cover the whole window, including quiet days. No interval may exceed 60 seconds. Deliver within 10 seconds. Report outages and unexplained differences. |
| `reading-<scan_ms>.json` | `Reading` from the study scanner outbox for that scheduled decision. Keep every strategy and silent scan. |
| `scan-<scan_ms>.json` | `Measurements` from the instrument and benchmark sensor. Include the registered manifest, contemporaneous simulation-scoped market and account snapshot, benchmark sizes, signal-time quotes, observed arrivals and protection clocks, source digests, funding and the intervening mark history. |

Each new decision arrives inside the declared capture lag. The recorder joins the two sources, derives the direction, exits, sizing, fees, liquidity and price constraints with the same projection as live. The benchmark's `first_quote` must have been available at the signal's `known_ms`. Arrival, markout and horizon observations are later measurements. The flat snapshot contains no simulated positions from either path. Each arm maintains and compounds its own book.

For the first decision `watch` is empty. Every later `Measurements.watch` is an ordered, contiguous list of `Span` records from the previous decision through the new one. Keep the following invariants.

- Each interval covers `(since_ms, end_ms]`. Preserve the true count, maximum observation gap and source digest. Supply timestamped high and low for all marks strictly before the final mark. One observation has no earlier extrema. Monitoring gaps exceeding the approved maximum invalidate a comparison.
- Split the record at every possible first stop or target touch across either path and at every UTC funding hour. At a touch provide the contemporaneous actionable two-sided quote. Earlier extrema that could contain an unlocated crossing invalidate the replay. Never interpolate a price at which to claim an exit.
- At each hour retain the actual oracle, settled funding rate and their evidence digests. The hourly calculation uses signed units and the settlement oracle. At midnight value each book separately. The final interval must match the decision mark and book. See [funding mechanics](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding).
- If an endpoint, time anchor or measurement is unavailable, preserve the gap. The implementation will withhold approval. Capture files are bounded to 4 MiB and an interval to 4,096 spans. Verify headroom before registration.

After the recorded end, stop the recorder cleanly before taking its lock for scoring.

```bash
pilot score --trust "$TRUST" --root "$RECORDER" --study "$STUDY"
```

A signed `out/report.json` requires a continuous, ordered archive, at least seven monitored days and 25 distinct eligible strategy signals. The configured holding-block, participation, costs, uncertainty, family, regime, latency, drawdown and tail-loss tests can require more observations. The replay compares the incumbent and pool under ordinary and adverse assumptions. A cash comparison is allowed only if registered in advance and both incumbent cases are demonstrably flat. The lower confidence bound must clear the declared hurdle after operating costs. Removing the best day and applying the adverse case must still leave enough gain. A failed or inconclusive comparison never authorizes an entry. Keep the original archive and all failures.

## Independent evidence and handoff

### 4. Verify ownership, route and recovery

Run the following **only in a separately authorized environment**. `inspect` connects to the named venue for read-only queries. Keep agent keys away from this operation. `RECORDS` must be a new empty private directory. The operator must know the intended account and network before running it.

```bash
pilot inspect --read-only --trust "$TRUST" --mandate "$MANDATE" --account "$ACCOUNT" --network "$NETWORK" --records "$RECORDS"
pilot capacity --trust "$TRUST" --mandate "$MANDATE" --records "$RECORDS"
```

`inspect` retains `account.json` and `capacity.json`. `capacity` recalculates the assessment locally. Review every candidate and direction under the current marks, venue data, account balance, caps, leverage, stress, entry and exit floors. Recheck the real ATR and quote on each signal. A hypothetical survey cannot guarantee that a later signal will execute.

- If a tested reduced tier fits, selection is automatic inside the signed policy. If only normal size fits, remain in paper until an informed, version-specific operator exception. A decision applies only to its own approved strategy. If no size fits, stay in paper or reconsider funding. Retain all refusal reasons. Never round up beyond the strategy or risk cap.
- Hold the release if any current strategy, carry, unresolved order, unknown fill, manual order, foreign account activity or signing process is unaccounted for. Enumerate every accepted and excluded version. Reconcile all physical and virtual positions and working orders, including residual stops. A zero position alone is insufficient. The pilot has no automatic conversion of an existing book.
- Verify both sides against the exact asset, price and size grid, order type, account mode, network and candidate build. The mandatory per-asset evidence names are `ioc_buy`, `ioc_sell`, `partial`, `stop_long`, `stop_short`, `atomic_modify`, `stop_trigger`, `flat_cancel`, `minimum_recovery`, `gap_reduction`, `timeout`, `restart`, `funding` and `cross_margin`. If reopening is enabled, also require `net_flat`, `reopen_long`, `reopen_short` and `staged_reversal`. Exercise positive and negative acknowledgements, lost replies, races between stop and reduction, partial fills, cancellation, recovery and independent status readback.
- `Route.residual_lots` defaults to empty. For every authorized integer lot count N require all four exact results `residual_stop_buy_N`, `residual_stop_sell_N`, `residual_ioc_buy_N` and `residual_ioc_sell_N`. A general recovery assertion never waives the minimum. Even a certified residual is limited to an already-due, reduce-only IOC that would end at exactly zero. A smaller remainder from a partial must pass independently. Unproven sizes stay pending with a visible incident.
- Audit [order semantics](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/exchange-endpoint), [price and size rules](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size), [signing](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/signing) and [error handling](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/error-responses) at certification time. A network-specific test result cannot silently authorize a different network.

Build a private `Dossier` in `RECORDS/dossier.json`. Include the exact account, release, study, current report versions, strategy inventory, survey results and every required finding. The census must match the reviewed account observation taken after the study and at most 60 seconds before the recorded check time. Keep each nonempty redacted finding as `<sha256>.receipt`, named for its actual bytes. Declare the artifact's observation time, digest and independent reference. A hash validates byte identity. The reviewers must establish authenticity, recency and substance.

| Common finding | Verification |
| --- | --- |
| `inventory` | Complete census including ownership, excluded versions, pending actions and economic legs. |
| `remote_backup`, `restore` | Confirm direct receipt at the approved remote destination and independently restore the same manifest in isolation. Verify decryption, profile completeness, SQLite integrity, foreign keys, WAL recovery, journal replay and rollback compatibility with signing disabled. |
| `compatibility` | Check installed version, data migration and service rollback without enabling two writers. |
| `prior_revocation`, `sole_custody` | Prove old signing authorities are disabled, old leases have expired, the dedicated agent is isolated and no competing writer can sign. |
| `response_drill`, `operator_ui` | Independently exercise alerts, takeover, stale status, recovery and the operator's ability to distinguish venue exposure from virtual exposure. |

Do not upload backup contents, seeds, SQLite files, WAL files or access tokens into this dossier. The pilot verifies documentary evidence. It does not run the backup or change its destination. Never restore a signer and its anti-rollback anchor or guardian together. Keep independently durable guardian and anchor history. Missing or disagreeing histories require a new, independently reviewed recovery.

### 5. Obtain separate signatures

Each role must inspect the bytes it is about to sign, compare the account and copy the exact `document` digest returned by its own examination. The second signature binds the first. Use the new digest at each step. The following are reference commands for authorized roles only.

```bash
pilot prepare --trust "$TRUST" --root "$REVIEWER" --mandate "$MANDATE" --report "$REPORT" --records "$RECORDS"
pilot examine review --trust "$TRUST" --document "$HANDOFF" --records "$RECORDS"
pilot sign review --trust "$TRUST" --root "$REVIEWER" --document "$HANDOFF" --records "$RECORDS" --account "$ACCOUNT" --confirm-document "$HANDOFF_DIGEST"
pilot examine mandate --trust "$TRUST" --document "$REVIEWED" --records "$RECORDS"
pilot sign mandate --trust "$TRUST" --root "$OPERATOR" --document "$REVIEWED" --records "$RECORDS" --account "$ACCOUNT" --confirm-document "$REVIEWED_DIGEST"
```

The outputs are `handoff.json`, `reviewed.json` and then `approval.json` in each applicable outbox. The reviewer and operator both recompute the dossier bindings. Keep the approved packet ID returned by `prepare`.

For each eligible binding, the reviewer must also examine `PaperReview` containing the same mandate and the historical `PaperPrefix`. The prefix's fit, design, version and monitored history must agree with the census and candidate. Sign only authentic coverage.

```bash
pilot examine paper --trust "$TRUST" --document "$PAPER_REVIEW"
pilot sign paper --trust "$TRUST" --root "$REVIEWER" --document "$PAPER_REVIEW" --account "$ACCOUNT" --confirm-document "$PAPER_DIGEST"
```

Continue the independent paper monitor after the prefix. Deliver a current `ContinuingPaper` to the observer under the same filename, `paper-<binding>.json`. Preserve the signed prefix exactly. Its tail contains every subsequent coverage interval, outage and trading event through the current timestamp. A copied historical file cannot substitute for an up-to-date enrollment.

## Controlled service startup after separate authorization

**This stage opens network connections and can lead to real orders. It is excluded from local verification.** A new signer starts paused for growth. A restarted signer with existing exposure can still perform approved protective work. Have a trained operator with direct venue access on duty throughout.

### Environment and inboxes

1. Set `FORVEN_ALLOCATION_MODE=pool` consistently on the separately provisioned application, signer, scanner and observer. Remove incumbent order credentials from the application, observer and scanner. Verify that prior agents, services, jobs and alternate send paths have lost venue authority. A process environment flag alone cannot revoke an external writer.
2. The application and observer need separate nonempty `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY` values provisioned privately and access controls enabled. Use `FORVEN_AUTH_REQUIRED=true` on the application. The control observer must read the selected application database and match `FORVEN_EXECUTION_MODE=live` and `FORVEN_POOL_NETWORK` to the intended network. Set neither flag on the paper scanner in place of its explicit paper settings. Beta environments are ineligible. Mainnet growth additionally requires `FORVEN_ALLOW_MAINNET=1` on the authorized signer and observer and a valid arming window. Never apply those settings globally.
3. For the operator app pin `FORVEN_POOL_TRUST_ID`, `FORVEN_POOL_PACKET_ID`, `FORVEN_POOL_NETWORK` and `FORVEN_POOL_STATUS_DIR`. Mirror only the verified `trust.json` and current signed `public.json` into the private status directory. Keep status files outside the web root. The operator-only `GET /api/portfolio/pool/status` returns a redacted no-store view. The browser receives no signature, raw operator card or signer key. Status expires. A missing feed is unknown, not a flat account.
4. Run each role on its own service account. Keep a separate trusted transport for every row below, limited to the named files. Preserve exact bytes. Write a private temporary file, flush it, atomically rename and flush the destination directory. Retain the ordered command/audit history separately. Never relay a directory wholesale. Reject replayed or misrouted input. Page on transport failure. Keep relay latency within the short lease, control and watchdog lifetimes.

| Sender | Files | Receiver |
| --- | --- | --- |
| signer | `challenge.json` | guardian |
| guardian | `lease.json` | signer and observer |
| scanner in approved mode | `reading.json` | observer |
| approved paper monitor | `paper-<binding>.json` | observer |
| confirmed funding sensor | `funding-<UTC-hour-ms>.json` containing `Point` | observer |
| observer | `pulse.json`, `enroll-<binding>.json`, `signal.json`, signed `funding-<UTC-hour-ms>.json` containing `Proof` | signer |
| signer | `status.json` | observer |
| observer | `public.json` | operator, watchdog and private application status mirror |
| watchdog | `alert.json` | signer and an independent paging sink |
| operator | `command.json` | signer, one command at a time with positive readback |

Role output is under `out/` and input under `in/`. A file emitted into an outbox is not proof of delivery. Never infer the execution of a command from a file copy. A control receipt must show the expected request ID, result, state and actual venue effects.

For offsetting legs, supply the UTC-hour settlement oracle and hourly rate with distinct retained source IDs, the certification reference from the approved asset's `funding` report, network, account packet and actual settlement timestamp. Deliver promptly within the first minute. The observer only handles the current hour during its first two minutes. An estimated rate, current mark or zero venue cash flow cannot settle a synthetic pair. Missing proof blocks new risk. A late or inconsistent correction needs independent reconciliation.

### Start roles only for an approved cutover

Provision the four remaining roots once via `init`. Keep the guardian store and signer anchor separate from application backup rollback. Use a fresh application profile for a fresh pilot and preserve the exact stores on restart.

```bash
pilot init --trust "$TRUST" --role guardian --root "$GUARDIAN"
pilot init --trust "$TRUST" --role observer --root "$OBSERVER"
pilot init --trust "$TRUST" --role watchdog --root "$WATCHDOG"
pilot init --trust "$TRUST" --role signer --root "$SIGNER" --anchor "$ANCHOR"
```

The reference service invocations below run independently in their role-specific environments. Arrange process supervision and the independent alert sink before authorizing any custody. Observe clock drift, storage, network egress, queue age, disk flush failures and available request budget.

```bash
pilot guardian --trust "$TRUST" --root "$GUARDIAN" --approval "$APPROVAL"
pilot observer --trust "$TRUST" --root "$OBSERVER" --approval "$APPROVAL" --profile-db "$APP_DB"
pilot watchdog --trust "$TRUST" --root "$WATCHDOG" --approval "$APPROVAL"
pilot scanner --trust "$TRUST" --root "$SCANNER" --approval "$APPROVAL" --profile-db "$PAPER_DB"
pilot supervise --trust "$TRUST" --root "$SIGNER" --anchor "$ANCHOR" --approval "$APPROVAL" --account "$ACCOUNT" --network "$NETWORK" --accept-packet "$PACKET"
```

Expect an initial lease challenge and held controls. The guardian grants a lease only for a matching packet, epoch, session, signer and fence. The signer checks the approved owner, agent, mode, venue metadata, leverage, history, cash, working orders, stops and fresh book. The observer checks kill switches, separate access keys, incumbent conflicts, operator limits and scanner health. Allow the two quiet venue observations at least 60 seconds apart. The first real order must still be a fresh eligible signal. Never submit a placeholder trade to test readiness.

Check the independently delivered public status and watchdog together.

```bash
pilot check --trust "$TRUST" --approval "$APPROVAL" --public "$PUBLIC" --alert "$ALERT"
```

A paused, unarmed or degraded runtime should return a hold. Read the individual checks. Before arming, verify the specific expected hold, every unrelated check, the enrollment and the exit responder. Verify the exact release, balance range, protection horizon, approved strategies, no incidents, account mode and empty venue book on the independent venue screen. Use **Live trades** and **Risk → Shared capital** to compare source time, custody, monitor freshness, virtual longs and shorts, venue position, stop coverage, pending operations, decision reasons and outstanding funding. On a stale or unverified panel check the venue directly.

### Operator commands

The form below stages a signed instruction in a private outbox. It does not deliver it. Require a current signed operator view and a separately verified request and outcome before staging another command. The reason should be a short audit reference without secrets.

```bash
pilot command "$ACTION" --trust "$TRUST" --root "$OPERATOR" --approval "$APPROVAL" --account "$ACCOUNT" --confirm "$TYPED_CONFIRMATION" --reason "$CHANGE_REFERENCE"
```

| Action | Confirmation and additional checks |
| --- | --- |
| `arm` | The operator types `GO LIVE` after verifying the handoff. No subject argument. Reconciliation, mandate, version, capacity and quiet-window checks still apply. Arming leaves entry paused. |
| `resume` | Separately type `RESUME` only against a fresh paused state and valid approval. Verify the running receipt and recheck monitoring. |
| `pause`, `reduce_only` | Use the uppercase action as confirmation. Check open orders and continuing exit permissions. Paused exits that increase venue exposure require additional explicit authority. |
| `halt` | `HALT` blocks sends. It can leave existing exposure and stops in place. Use the venue directly when urgent. |
| `flatten` | `FLATTEN` requests reductions of reconciled physical net. A flat venue can still have opposite strategy legs. Verify each fill and any outstanding stop. |
| `match` | `MATCH` requires `--subject` with the asset and `--review` with the exact current pair digest. Only a separately reviewed, equal, opposite pair at a verified mark in permitted emergency states qualifies. It is an internal ledger operation. |
| `exception` | `EXCEPTION` requires `--subject` with that specific strategy binding, `--review` with the current exceptional-risk digest and `--exception-ms` with a UTC expiry inside the consent window. Inform the user that the reduced real-money trial would be skipped. No prior refusal is replayed. A new signal must satisfy all limits. |
| `revoke` | `REVOKE` plus the binding revokes the strategy's size exception. Guardian epoch revocation is a separate operation. |
| `leverage` | `LEVERAGE` plus `--subject` with the approved asset. Only the preapproved instrument setting with verified readback is supported. |
| `recover` | `RECOVER` plus `--resolution` with the verified resolution digest. Reconcile first. Recovery returns to paused and cannot override a quarantined wallet. |
| `disarm` | `DISARM` requires a clean ledger and venue. Verify no funding, residual, protection or execution obligation remains. |

Keep the review hashes and command details on the operator channel. If state or risk changes, discard the stale instruction and review the new receipt. The application cannot sign these actions. No control in the example sizing panel or browser approves trading.

## Incident handling and orderly shutdown

The watchdog cannot close trades. Independently monitor its signed output and process health, the application, guardian, signer, data channels, storage, private-network egress and receipt age. A watchdog process that stops sending alerts must itself generate an external alarm. See the venue's [subscription definitions](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions) and [rate limits](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits). The local request budget is conservative. Other clients on the same account or IP can consume capacity the signer cannot see.

| Condition | Expected behavior and operator response |
| --- | --- |
| Lost acknowledgement or crash during signing | The signer records the attempt and uses a separately persisted nonce and effect ID. An uncertain transmission stays unresolved. Reconcile order by client ID, order ID, fill history and fresh positions. Never resend from an acknowledgement alone. Validate the ledger, anchor, lease, cursor and budget before recovery. |
| Late fill, partial or cancellation | Rebuild the actual signed net and cover it immediately. A crossing during reconciliation retains its original observed timestamp and only becomes an exit against a proven fill. Do not infer fills from prices. Verify the stop's side, quantity, ID, mark trigger, grid and reduce-only flag. |
| Gap through an emergency trigger | A breached trigger cannot count as coverage. Keep any known existing stop in place. Where certified and authorized, use only an already-due, independently reconciled reduction to zero. Recheck the IOC after a partial. An unconfirmed residual, short depth or ambiguous order requires immediate intervention. |
| Unmatched transfers, unknown funding or missing valuation | New risk and progression stop. Matched reductions may still be possible within custody. Preserve the source history, exposure, balance and audit log. An unresolved cash quarantine requires a reviewed offline reconstruction. An operator command cannot invent a new balance. |
| Lost market feed, stale witness, lost lease or hard halt | Check the venue immediately. Stop growth. Keep independent coverage under observation. A local `REDUCE_ONLY` file in the signer root blocks growth. A local `HALT` file blocks sends including protective actions. Removal alone never clears the journaled incident. |
| Application emergency control | Persists a pause and a scoped request when available. Only an explicitly approved `web_emergency_flatten` response can request net reductions from the fresh witnessed emergency. It cannot override a hard halt. The UI must never report a confirmed flatten until venue reconciliation. |
| Operator or signing host compromised | Use the pre-authorized alternative venue access and incident procedure. Fence the old agent and guardian, account for in-flight requests and already signed envelopes, verify remaining exposure directly, then investigate in isolation. |
| Pilot ending or rollback required | Pause growth, resolve outstanding sends, settle funding and exits, reconcile any opposing virtual legs, prove all positions, orders and obligations flat, disarm and independently verify the result. Only then retire the old signer and revoke the epoch. Restore only with signing disabled. |

Use the guardian's separate `revoke --trust "$TRUST" --root "$GUARDIAN" --account "$ACCOUNT" --epoch "$EPOCH"` procedure only after an independently authorized custody decision. Revocation is permanent for the epoch. It cannot retract an existing short-lived lease or a request already delivered to the venue. Observe the reported final expiry, account for clock skew, and establish that all prior authority and in-flight effects are gone before transferring control. A same-scope renewal requires a clean paused book, a fresh review, a new epoch and a matching predecessor. Never start the incumbent alongside a possibly authorized signer.

Record every response, independent confirmation and incident ID. Re-evaluate each policy and release against realized fills, costs, missed opportunities, protection latency, daily losses, drawdown, and discrepancies between the two books. A favorable short run grants no scope expansion.

## Account and market checks

For Standard accounts use `target.account_mode=standard`, an empty `other_dexes` list and `venue=hyperliquid_cross`. For Unified specify `account_mode=unified`, the complete sorted list of non-native DEX identifiers from `perpDexs` and `venue=hyperliquid_unified`. Never guess a missing mode or modify a wallet as part of discovery. Regenerate and separately review the exact build, trust and registration inputs when any of these bindings change.

- Use one native USDC total. Compare independent spot reads against the authenticated scope and verify native positions against all active markets. Check all DEX states, foreign open orders, venue leverage, isolated cash, current liquidation prices and the credit already included in collateral. Any discrepancy blocks growth. The decision and send use separate read-only subscription channels with exact acknowledgements. A stale result cannot extend the one-second deadline.
- Provide `unified_collateral`, `other_dexes`, `mode_change` and `unified_settlement` evidence for **each** Unified route. Also supply `cross_margin` for a cross route. For isolated margin use `cross=false`, `max_leverage=1`, a 1× target and a retained `isolated_proof` equal to that route's `isolated_margin` evidence digest. Exercise adverse long and short fills, funding, partial fills, liquidation buffers, stop replacement, restart, settlement and complete retirement. A flat wallet read cannot prove nonflat settlement.
- Reconcile the signed study with the [current exchange subscriptions](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions). The signer observes mark, depth and best bid and offer. It requests fresh compressed mark snapshots as needed, accepts only complete bounded snapshots, and retains brief crossings. Best bid and offer cannot authorize a fill or replace the final depth and price check. Respect the persisted [request and connection budgets](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits) including all independent clients sharing the IP.
- Follow [existing-account review](EXECUTION_UPGRADE.md) for proposed size changes. Never count an old fill toward a new engine's pilot cycles.

### Subsequent signed scopes

`renew` requires the same registered design. For `cohort`, add candidates only on existing markets. For `market`, keep the original route and its leverage and add `additional_routes` entries containing `route` and `leverage`. Keep every incumbent application unchanged. Each new market must be covered by a new candidate and every added candidate must belong to an added market. A change to an old route, build, contract, limit, signer or strategy requires its own review and cannot be bundled into expansion.

Verify at least ten qualifying settled cycles under the active mandate before expansion. Check them again at arm time. Require a separately registered comparison and signed approval for the expanded design, the prior release digest, the next epoch, a new provision, a clean paused predecessor, renewed protection, complete evidence for every route, independent enrollments for additions and two fresh quiet observations. Preserve incumbent losses, pins and lifecycle state. Arming and resuming remain separate operator actions.

