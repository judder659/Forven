<script lang="ts">
	import { onDestroy } from 'svelte';
	import { getAdmissionHistory, type ArchivedTrial, type TrialReviewRow, type Venue } from '$lib/api/exchangeAccount';
	import { stamp, usd } from './display';

	export let accountTag: string;
	export let network: Venue;
	export let prior: number;
	export let matched: number;
	export let sizes: TrialReviewRow[] = [];
	$: byId=new Map(sizes.map(x=>[x.strategy,x]));

	function sizing(row: ArchivedTrial, size?: TrialReviewRow) {
		if (!size || size.asset!==row.asset) return 'Previous size unavailable';
		if (!size.reviewable) return 'Previous limit only';
		if (row.status!=='recorded_pass' || !row.paper_closes || row.paper_unresolved!==0 || row.paper_positive!==true)
			return 'Evidence needs review';
		if (!row.sample) return 'Paper sample unverified';
		if (!row.sample.sufficient) return 'More paper evidence required';
		return (size.prior_pct==='25'?'25 / 50 / 75%':'50 / 75%')+' proposed · unsigned';
	}

	const tests = {
		cost_stress: 'Cost stress', param_jitter: 'Parameter jitter',
		monte_carlo: 'Monte Carlo', walk_forward: 'Walk-forward', regime_split: 'Market regimes'
	};
	const outcomes = {recorded_pass: 'All passed', recorded_failure: 'Failed', incomplete: 'Incomplete', review: 'Review contract'};
	let rows: ArchivedTrial[] = [];
	let error = false;
	let controller: AbortController | null = null;
	let query = '';
	let filter = '';
	let observed = 0;
	let current = 0;
	$: positive = rows.filter(r=>r.status==='recorded_pass' && r.paper_positive===true).length;
	$: proposals = rows.filter(r=>byId.get(r.strategy)?.asset===r.asset && byId.get(r.strategy)?.reviewable && r.status==='recorded_pass' && r.paper_closes && r.paper_unresolved===0 && r.paper_positive===true && r.sample?.sufficient===true);
	$: short = rows.filter(r=>r.status==='recorded_pass' && r.paper_positive===true && r.sample?.sufficient===false);
	$: older = rows.filter(r=>r.older_validations?.length).length;

	$: passes = rows.filter(r=>r.status === 'recorded_pass').length;
	$: failed = rows.filter(r=>r.status === 'recorded_failure').length;
	$: shown = rows.filter(r=>(!filter || (filter==='proposed' ? proposals.includes(r) : filter==='short' ? short.includes(r) : filter==='paper' ? r.paper_positive!==true : filter==='older' ? !!r.older_validations?.length : r.status===filter))
		&& (r.strategy+' '+r.asset).toUpperCase().includes(query.trim().toUpperCase()));

	function clear() {
		controller?.abort();
		controller = null;
		rows = [];
		error = false;
		query = '';
		filter = '';
	}
	onDestroy(clear);

	function valid(row: ArchivedTrial) {
		if (!row?.asset || !row.strategy || !Object.hasOwn(outcomes,row.status)) return false;
		const sample=row.sample;
		if (sample!=null && (
			typeof sample.slow!=='boolean' || typeof sample.sufficient!=='boolean'
			|| ![sample.required_closes,sample.days,sample.required_days].every(n=>Number.isSafeInteger(n) && n>=0)
			|| (!sample.slow && sample.required_days!==0)
			|| row.status!=='recorded_pass' || row.paper_positive!==true
			|| sample.sufficient!==((row.paper_closes??-1)>=sample.required_closes && sample.days>=sample.required_days)
		)) return false;
		if (row.older_validations!=null && (!Array.isArray(row.older_validations)
			|| !row.older_validations.every(n=>Number.isSafeInteger(n) && n>0))) return false;
		if (['review','incomplete'].includes(row.status)) return !row.older_validations;
		const scope = row.reviewed_tests;
		if (!Array.isArray(scope) || new Set(scope).size !== scope.length
			|| !scope.every(t=>Object.hasOwn(tests,t))
			|| !(['walk_forward','cost_stress','monte_carlo','param_jitter'] as const).every(t=>scope.includes(t))
			|| !Array.isArray(row.failed) || !Array.isArray(row.missing)
			|| !Number.isSafeInteger(row.engine) || !Number.isSafeInteger(row.paper_closes)
			|| (row.paper_closes ?? -1)<0 || ![null,true,false].includes(row.paper_positive ?? null)
			|| ![...row.failed,...row.missing].every(t=>scope.includes(t))) return false;
		return row.status==='recorded_pass' ? !row.failed.length && !row.missing.length : !!row.failed.length;
	}

	async function inspect(event: Event) {
		clear();
		if (!(event.currentTarget as HTMLDetailsElement).open) return;
		const pending = new AbortController();
		controller = pending;
		try {
			const report = await getAdmissionHistory(pending.signal);
			if (pending.signal.aborted) return;
			if (report.version!==1 || report.network!==network || report.account_tag!==accountTag
				|| report.activation_allowed!==false || report.prior_ms!==prior
				|| !Number.isSafeInteger(report.observed_ms) || report.observed_ms<prior
				|| !Array.isArray(report.strategies) || report.strategies.length!==matched
				|| !report.strategies.every(valid) || new Set(report.strategies.map(r=>r.strategy)).size!==matched)
				throw Error('Wrong admission history');
			if (!Number.isSafeInteger(report.current_engine) || report.current_engine<1) throw Error('Unknown engine version');
			current = report.current_engine;
			observed = report.observed_ms;
			rows = report.strategies.sort((a,b)=>Number(a.status==='recorded_pass')-Number(b.status==='recorded_pass')
				|| a.strategy.localeCompare(b.strategy));
		} catch {
			if (!pending.signal.aborted) error=true;
		}
	}
</script>

<details class="min-w-0 border-t border-sc-line pt-2" on:toggle={inspect} data-testid="pool-admission-history">
	<summary class="cursor-pointer font-medium text-sc-accent">Inspect original research and paper results · {matched} strategies</summary>
	{#if rows.length}
		<div class="mt-2 flex flex-wrap items-baseline gap-x-4 gap-y-1">
			<strong class="text-sc-ink">{passes} passed all reviewed tests</strong>
			<strong class="text-amber-300">{failed} with failed tests</strong>
			<span>{matched-passes-failed} need review</span>
			<span class="text-sc-ink2">Read {stamp(observed)}</span>
		</div>
		<p class="my-2 max-w-5xl">The review includes market regimes when the original workflow required that test. Paper results include only matched trades on its own market that closed before admission. Review counts use the current settings. Proposals still need current validation, account checks and signed approval.</p>
		{#if positive}
			<p class="mb-2 text-sc-ink">{positive} with all passes and positive paper results.
				{#if short.length}<span class="text-amber-300">{short.length} fall short of current paper requirements.</span>{/if}
				{#if older}<span class="text-amber-300">{older} still have validation records from an earlier engine. Current engine v{current}.</span>{/if}
			</p>
		{/if}
		<div class="mb-2 flex flex-wrap gap-2">
			<input aria-label="Find strategy or market" bind:value={query} class="min-w-0 rounded border border-sc-line bg-sc-panel px-2 py-1" placeholder="Strategy or market" />
			<select aria-label="Filter original results" bind:value={filter} class="min-w-0 rounded border border-sc-line bg-sc-panel px-2 py-1">
				<option value="">All results</option>
				{#if sizes.length}<option value="proposed">Proposed size reviews ({proposals.length})</option>{/if}
				{#if short.length}<option value="short">More paper evidence required ({short.length})</option>{/if}
				<option value="recorded_failure">Failed tests</option>
				<option value="recorded_pass">All reviewed tests passed</option>
				<option value="paper">No positive paper result</option>
				{#if older}<option value="older">Earlier engine checks</option>{/if}
			</select>
		</div>
		<div class="max-h-72 overflow-y-auto">
			{#each shown as row (row.strategy)}
				{@const size=byId.get(row.strategy)}
				<div class="grid items-baseline gap-x-3 gap-y-0.5 border-t border-sc-line py-1.5 sm:grid-cols-[minmax(9rem,.8fr)_minmax(10rem,1.5fr)_minmax(9rem,1fr)]">
					<span class="font-medium text-sc-ink">{row.strategy} · {row.asset}{row.engine ? ' · v'+row.engine : ''}
						{#if size && size.asset===row.asset}
							<span class="block text-sc-ink2">Prior {size.prior_pct}%{size.cap_usd?' · Cap '+usd(size.cap_usd):''}</span>
							<span class="block font-normal text-sc-ink2">{sizing(row,size)}</span>
						{/if}
					</span>
					<span class:text-amber-300={row.status!=='recorded_pass'}>
						{outcomes[row.status]}{#if row.reviewed_tests?.length} · {row.reviewed_tests.length} checks{/if}
						{#if row.older_validations?.length}<span class="text-amber-300"> · Earlier checks v{row.older_validations.join(', v')}</span>{/if}
						{#if row.failed?.length} · {row.failed.map(t=>tests[t]).join(', ')}{/if}
						{#if row.missing?.length} · Missing {row.missing.map(t=>tests[t]).join(', ')}{/if}
					</span>
					<span class="text-sc-ink2">
						{#if row.paper_unresolved}Unresolved paper trades
						{:else if row.paper_closes===0}No matched paper closes
						{:else if row.paper_closes && typeof row.paper_positive==='boolean'}
							{row.paper_closes} paper {row.paper_closes===1?'close':'closes'} · {row.paper_positive?'Positive':'Zero or negative'}
						{:else}Paper result unavailable{/if}
						{#if row.sample}
							<span class="block" class:text-amber-300={!row.sample.sufficient}>
								{row.sample.required_closes} required {row.sample.required_closes===1?'close':'closes'}{row.sample.slow?' · '+row.sample.days+' days in paper ('+row.sample.required_days+' required)':''}
							</span>
						{/if}
					</span>
				</div>
			{:else}<p class="py-2">No matching strategies</p>{/each}
		</div>
	{:else}
		<p class="py-2 text-sc-ink2" role="status">{error?'Unable to verify original research. Reopen to retry.':'Checking original research…'}</p>
	{/if}
</details>
