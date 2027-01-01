<script lang="ts">
	import { getForwardEvidence, retryPaperFunding, type Evidence, type Proposal } from '$lib/api/forwardEvidence';
	import WalletAudit from '$lib/components/portfolio/WalletAudit.svelte';

	let data: Evidence | null = null;
	let busy = false;
	let error = '';
	let proposal: Proposal | null = null;
	let trade = '';
	const label = (value: string) => value.replaceAll('_', ' ');
	const counts = (items: Record<string, number>) => Object.entries(items).map(([k,v]) => label(k) + ' ' + v).join(' · ') || 'No observations';
	const pct = (n: number | null) => n == null ? '—' : n.toFixed(2) + '%';
	const money = (n?: number) => n == null ? '—' : n.toLocaleString('en-US',{style:'currency',currency:'USD'});
	async function load(id?: string) {
		if (busy) return;
		busy = true;
		error = '';
		proposal = null;
		try {
			if (id) proposal = await retryPaperFunding(id);
			else data = await getForwardEvidence();
		} catch {
			error = 'Could not load operator evidence. Check access and retry.';
		} finally { busy = false; }
	}
	$: coverage = data?.baseline.baseline_coverage;
	$: total = Object.values(coverage ?? {}).reduce((n,v) => n+v, 0);
	$: exceptions = data?.admissions.filter(row => row.issues.length) ?? [];
	$: gaps = data?.funding.filter(row => row.missing) ?? [];
</script>

<section class="rounded-xl border border-sc-line bg-sc-panel" aria-label="Forward evidence">
	<header><h3>Forward evidence</h3>
		<button disabled={busy} on:click={() => load()}>{busy ? 'Checking…' : data ? 'Refresh review' : 'Load review'}</button>
	</header>
	{#if error}<p role="alert">{error}</p>{/if}
	{#if data}
		<p>All strategies · last {data.days} days · {new Date(data.generated_at).toLocaleString()}</p>
		<div class="summary">
			<div>Measured live · {data.desk.counts.measured ?? 0}<strong>{money(data.desk.usd.measured)}</strong></div>
			<div>Estimated live · {data.desk.counts.estimated ?? 0}<strong>{money(data.desk.usd.estimated)}</strong></div>
			<div>Unknown live<strong>{data.desk.counts.unknown ?? 0}</strong></div>
			<div>Admissions to review<strong>{exceptions.length}</strong></div>
		</div>
		{#if data.desk.truncated}<p class="warn">Partial history. The desk returned only the latest 5,000 records.</p>{/if}
		<details open={exceptions.length > 0}>
			<summary>Probation · {data.admissions.length} records</summary>
			<p>Historical paper returns before admission. Sensitivity omits disputed exits. Recorded grants do not establish current exposure or permission.</p>
			<div class="scroll"><table><thead><tr><th>Market</th><th>Probation</th><th>Pool grant</th><th>Open</th><th>Closes</th><th>Home</th><th>Pooled</th><th>Sensitivity</th><th>Evidence</th><th>Size review</th></tr></thead>
				<tbody>{#each data.admissions as r}
					<tr><td>{r.strategy_id} · {r.asset}</td><td>{r.state} {r.size_pct}%</td><td>{pct(r.retained_pct ?? null)}</td><td>{r.open_count}</td><td>{r.home_count}</td><td>{pct(r.home_pct)}</td><td>{pct(r.pooled_pct)}</td><td>{pct(r.sensitivity_pct)}</td><td class:warn={r.issues.length > 0}>{r.issues.map(label).join(', ') || '—'}</td><td class:warn={!!r.increase_hold} title={r.increase_hold ?? undefined}>{r.increase_hold ? 'Increase held' : '—'}</td></tr>
				{/each}</tbody></table></div>
		</details>
		<details><summary>Live receipts · {data.desk.unresolved.length} incomplete</summary>
			<p>{counts(data.desk.gaps)}</p>
			{#if coverage}<p>Baseline matches · {coverage.matched ?? 0} / {total} · {data.baseline.window_days} days ending {data.baseline.generated_at?.slice(0,10)}</p><p>{counts(coverage)}</p>
			{:else}<p>Waiting for the next attribution summary.</p>{/if}
			<div class="scroll">{#each data.desk.unresolved as r}<p>{r.id} · {r.strategy_id} · {r.category} · {label(r.reason)} · {r.age_days} days</p>{/each}</div>
		</details>
		{#if data.retirement_reviews?.length}
			<details open>
				<summary>Archived drawdowns · {data.retirement_reviews.length} to review</summary>
				<p>Omitting disputed exits shows how they affected each decision. Archives and independent failures remain in place.</p>
				<div class="scroll"><table>
					<thead><tr><th>Strategy</th><th>Decision</th><th>Excluded trades</th><th>Recorded</th><th>Threshold</th><th>Without disputed exits</th><th>Review</th></tr></thead>
					<tbody>{#each data.retirement_reviews as r}
						<tr><td>{r.strategy_id}</td><td>{r.at.slice(0,10)}</td><td>{r.flagged.join(', ')}</td>
							<td>{pct(r.recorded_pct)}</td><td>{pct(r.threshold_pct)}</td><td>{pct(r.sensitivity_pct)}</td>
							<td class="warn">{r.disposition === 'review_drawdown' ? 'Below threshold' : 'Unresolved'}</td></tr>
					{/each}</tbody>
				</table></div>
			</details>
		{/if}
		<details><summary>Paper exits · {data.stops.length} flagged</summary>
			<p>Operator review required. Preserve the original ledger and check each asset’s price path.</p>
			<div class="scroll">{#each data.stops as r}<p>{r.at.slice(0,10)} · {r.strategy_id} · {r.id} · {r.asset} · {r.entry ?? '—'} → {r.exit ?? '—'} · {label(r.close_reason ?? 'stop_loss')} · {label(r.reason)}</p>{/each}</div>
		</details>
		<details><summary>Paper funding · {gaps.reduce((n,r) => n+(r.missing ?? 0),0)} missing · {data.funding.reduce((n,r) => n+(r.unknown ?? 0),0)} unclassified</summary>
			<p>Check a trade against local funding history. Proposals leave P&amp;L and promotion evidence unchanged.</p>
			<input aria-label="Paper trade ID" placeholder="Paper trade ID" bind:value={trade} />
			<button disabled={busy || !trade.trim()} on:click={() => load(trade.trim())}>Check interval</button>
			{#if proposal}<p role="status">{proposal.trade_id} · {proposal.status === 'proposal' ? 'Proposed funding cost ' + money(proposal.proposed_funding_usd) + ' · verify source, contract and settlements' : label(proposal.reason ?? 'unavailable')}</p>{/if}
			<div class="scroll">{#each gaps as r}<p>{r.strategy_id} · {r.venue} · {label(r.reason)} · {r.missing} missing · {r.overdue ?? 0} older than 24h
				{#if r.example}<button disabled={busy} on:click={() => {trade = r.example ?? ''; load(trade);}}>Check {r.example}</button>{/if}</p>{/each}</div>
		</details>
		<details><summary>Execution and concentration</summary>
			<p>{data.clusters} entry time and side combinations · {data.clustered_closes} closes sharing a decision</p>
			<p>{counts(data.quotes)}</p>
			{#each Object.entries(data.execution ?? {}) as [phase, receipt]}
				<p>{label(phase)} · {receipt.fills} fills · decision to arrival {receipt.delay_bps ?? '—'} bps ({receipt.paired_samples} paired) · arrival to fill {receipt.fill_bps ?? '—'} bps ({receipt.arrival_samples} priced)</p>
			{/each}
			<div class="scroll">{#each data.slippage as r}<p>{r.asset} · {r.usd_band} USD · {r.exit ?? 'unknown exit'} · {r.n} observations · p90 {r.p90_bps.toFixed(1)} bps</p>{/each}</div>
		</details>
		<details><summary>Research and shadow decisions</summary>
			<p>Workflows · {counts(data.workflow_counts)}</p>
			<p>Repeated checks · {data.repeated_checks ?? 0}</p>
			<p>{data.research.profitable_lineages} profitable first observations across {data.research.measured} measured lineages · {data.research.task_hours.toFixed(1)} timed task hours · {data.research.per_hour?.toFixed(3) ?? '—'} per hour</p>
			<p>{data.research.similar_pairs} similar selection previews · prospective decisions · {counts(data.policies.counts)}</p>
			{#if Object.keys(data.policies.profiles ?? {}).length > 1}<p class="warn">Settings changed. Combined outcome totals are withheld.</p>{/if}
			{#each Object.entries(data.policies.arms) as [name, stats]}<p>{label(name)} · {counts(stats)}</p>{/each}
			{#if data.paper}
				<p>Forward paper studies · {label(data.paper.status)} · {data.paper.observations} bars · {data.paper.markets ?? 0} markets</p>
				{#each data.paper.comparisons ?? [] as row}
					<p>{label(row.name)} · {row.pairs} pairs in {row.weeks} weeks · mean Δ {row.mean_delta_bps.toFixed(2)} bps · doubled costs {row.double_cost_bps.toFixed(2)} bps · {label(row.status)}</p>
				{/each}
			{/if}
			{#if data.studies}
				<p>Selection only · before {data.studies.end_exclusive.slice(0,10)} · {data.studies.fee_bps} bps fee + {data.studies.slippage_bps} bps slippage per side</p>
				<div class="scroll"><table><thead><tr><th>Comparison</th><th>Sample</th><th>Pairs</th><th>Weeks</th><th>Mean Δ bps</th><th>Double cost</th><th>Evidence</th></tr></thead>
				<tbody>{#each data.studies.comparisons as r}<tr><td>{label(r.name)}</td><td>{r.sample}</td><td>{r.pairs}</td><td>{r.weeks}</td><td>{r.mean_delta_bps.toFixed(2)}</td><td>{r.double_cost_bps.toFixed(2)}</td><td>{label(r.status)}</td></tr>{/each}</tbody></table></div>
				<p>Awaiting coverage or replay · {data.studies.pending.map(label).join(', ') || '—'}</p>
			{:else}<p>Waiting for the next selection panel.</p>{/if}
		</details>
		<p>Daily account residual requires an independent statement covering the day.</p>
		<WalletAudit />
	{:else}
		<p>Review paper admissions, live receipts, funding gaps and shadow studies across the fleet.</p>
	{/if}
</section>
<style>
	section {padding:16px;min-width:0;font-size:13px;line-height:1.55;color:var(--text-secondary)}
	header {display:flex;align-items:center;justify-content:space-between;gap:8px}
	h3,strong,summary,td {color:var(--text-primary)}
	h3,strong {font-size:16px;font-weight:600}
	strong {display:block;font-variant-numeric:tabular-nums}
	p {margin:6px 0;overflow-wrap:anywhere}
	.summary {display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:12px;margin:16px 0}
	details {border-top:1px solid var(--line);padding:10px 0}
	summary,button {cursor:pointer;color:var(--desk-accent);font-weight:600}
	button,input {padding:5px 9px;background:var(--desk-selected);border-radius:6px}
	input {width:130px;margin-right:6px;color:var(--text-primary)}
	button:disabled {cursor:default;opacity:.6}
	.scroll {overflow:auto;max-height:280px}
	table {width:100%;font-variant-numeric:tabular-nums}
	th,td {text-align:left;white-space:nowrap;padding:5px 9px 5px 0}
	.warn {color:#f3be7a}
</style>
