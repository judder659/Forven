<script lang="ts">
	import { afterNavigate, goto } from '$app/navigation';
	import { page } from '$app/stores';
	import { onMount, tick } from 'svelte';
	import { getDecisions, lotChecks, portfolioError, type DecisionPage, type EvaluationMode, type Filters, type PortfolioSnapshot } from '$lib/api/portfolio';
	import AllocationReceipt from './AllocationReceipt.svelte';
	import MinimumChecks from './MinimumChecks.svelte';
	import { label, receiptLink, scanLabel, stamp, units, usd, viewLink } from './display';

	export let snapshot: PortfolioSnapshot | null;
	const fields = ['asset', 'family', 'strategy_id', 'stage', 'side', 'outcome', 'reason'] as const;
	const allowed = [...fields, 'lot_check', 'batch_id', 'mode', 'run_id', 'window', 'day'];
	const modes: EvaluationMode[] = ['observe', 'replay', 'shadow', 'paper', 'rehearsal'];
	let ready = false;
	let pageData: DecisionPage | null = null;
	let request = 0;
	let pending = false;
	let error = '';
	let key = '';
	let restoreRow = '';
	let seenBatch = '';
	let initialFilters: Filters = {};
	let asset = '';
	let strategy = '';
	let family = '';
	let reason = '';
	let outcome = '';
	let stage = '';
	let side = '';
	let windowDays = '';

	$: params = Object.fromEntries([...$page.url.searchParams].filter(([name, value]) => allowed.includes(name) && value));
	$: selected = $page.url.searchParams.get('decision') ?? '';
	$: mode = modes.find(m => m === params.mode) ?? 'observe';
	$: latest = snapshot?.latest;
	$: queryKey = JSON.stringify([params, mode === 'observe' ? snapshot?.scope_id : '']);
	$: if (ready && key !== queryKey) {
		key = queryKey;
		reload(params, mode);
	}
	$: newest = !!latest && latest.batch_id !== seenBatch && mode === 'observe' && !params.batch_id;
	$: links = { ...params, ...(mode !== 'observe' ? { mode } : {}) };

	// Preserve the pinned row on background refresh. Move focus only on explicit navigation.
	afterNavigate(({ from, to }) => {
		if (to?.url?.searchParams.get('portfolio') !== 'decisions') return;
		const prior = from?.url?.searchParams.get('decision');
		const next = to.url.searchParams.get('decision');
		if (next && next !== prior) {
			document.getElementById('allocation-receipt')?.focus();
		} else if (!next && prior) {
			restoreRow = prior;
			void restoreFocus();
		}
	});

	async function restoreFocus() {
		await tick();
		if (!ready || !restoreRow || pending || selected) return;
		const row = document.getElementById('decision-' + restoreRow);
		(row ?? document.getElementById('decision-list'))?.focus();
		restoreRow = '';
	}

	onMount(() => {
		ready = true;
		return () => { ready = false; request++; };
	});

	function reload(next: Record<string, string>, source: EvaluationMode) {
		({ asset = '', family = '', strategy_id: strategy = '', reason = '', stage = '', side = '', outcome = '', window: windowDays = '' } = next);
		seenBatch = latest?.batch_id ?? '';
		const day = source !== 'observe' && next.day ? Date.parse(next.day + 'T00:00:00Z') : undefined;
		if (day !== undefined && (!Number.isFinite(day) || day < 0 || new Date(day).toISOString().slice(0, 10) !== next.day)) {
			request++;
			pageData = null;
			pending = false;
			error = 'The UTC day is invalid. Return to the full simulation.';
			return;
		}
		const days = [1, 7, 30].includes(Number(windowDays)) ? Number(windowDays) : 0;
		initialFilters = {
			mode: source, run_id: next.run_id, batch_id: next.batch_id, asset, strategy_id: strategy,
			lot_check: source === 'observe' ? lotChecks.find(item => item === next.lot_check) : undefined,
			family, outcome, reason, stage, side, limit: 20,
			scope_id: source === 'observe' ? snapshot?.scope_id : undefined,
			as_of_ms: source === 'observe' ? snapshot?.as_of_ms : day === undefined ? undefined : day + 86399999,
			since_ms: days && source === 'observe' ? (snapshot?.as_of_ms ?? Date.now()) - days * 86400000 : day
		};
		pageData = null;
		void load();
	}

	async function load(cursor?: string) {
		const token = ++request;
		pending = true;
		error = '';
		try {
			const next = await getDecisions({ ...initialFilters, cursor });
			if (token !== request) return;
			if (next.mode !== initialFilters.mode || next.run_id !== (initialFilters.run_id || 'scanner')
				|| (initialFilters.scope_id && next.scope_id !== initialFilters.scope_id)
				|| (cursor && pageData && next.scope_id !== pageData.scope_id)) {
				pageData = null;
				error = 'Portfolio scope changed. Refresh the list.';
				return;
			}
			pageData = cursor && pageData ? { ...next, items: [...pageData.items, ...next.items] } : next;
		} catch (e) {
			if (token === request) error = portfolioError(e);
		} finally {
			if (token === request) {
				pending = false;
				if (restoreRow) void restoreFocus();
			}
		}
	}
	function apply() {
		void goto(viewLink('decisions', {
			mode: params.mode, run_id: params.run_id, batch_id: params.batch_id, day: params.day,
			asset: asset.trim().toUpperCase(), strategy_id: strategy.trim(), family: family.trim(),
			outcome, stage, side, reason: reason.trim(), window: windowDays, lot_check: initialFilters.lot_check
		}), { keepFocus: true, noScroll: true });
	}
	const field = 'min-h-9 w-full min-w-0 rounded border border-sc-line2 bg-sc-panel2 px-2 text-[13px] text-sc-ink';
</script>

<div id="decision-list" tabindex="-1" class="grid min-w-0 gap-3 p-3 text-xs text-sc-ink2 md:p-4" data-testid="decision-feed">
	<div class="flex flex-wrap items-center justify-between gap-2">
		{#if mode === 'observe'}
			<div>
				<h3 class="text-[14px] font-semibold text-sc-ink">{params.batch_id ? 'Selected scan' : 'Observed decisions'} · {snapshot?.scope.network ?? 'Unknown network'}</h3>
				{#if latest}
					<p>Latest · {scanLabel(latest)} · {stamp(latest.as_of_ms)} · {latest.duration_ms ?? 'Unknown'} ms</p>
					{#if !latest.complete}<p>Missing {latest.missing?.join(', ') || 'none'} · Failed {latest.failed?.join(', ') || 'none'}</p>{/if}
				{/if}
			</div>
			{#if params.batch_id}
				<a class="min-h-8 text-sc-accent hover:underline" href={viewLink('decisions')}>All scans</a>
			{:else if latest}
				<a class="min-h-8 text-sc-accent hover:underline" href={viewLink('decisions', {batch_id: latest.batch_id})}>Latest scan only</a>
			{/if}
		{:else}
			<div class="min-w-0 [overflow-wrap:anywhere]">
				<b class="text-sm text-sc-ink">{label(mode)} · Simulation only{params.run_id?.endsWith('.adverse') ? ' · Higher fees' : ''}</b><p>Run {params.run_id}</p>
				{#if params.day}
					<p>{params.day} UTC · <a class="text-sc-accent hover:underline" href={viewLink('decisions', {...params, day: undefined})}>All days</a></p>
				{/if}
			</div>
			<a href={viewLink('decisions')} class="min-h-8 text-sc-accent hover:underline">Return to observed decisions</a>
		{/if}
	</div>
	{#if newest && pageData}
		<div role="status">A newer scan is available. Your selection is pinned.
			<button class="min-h-9 text-sc-accent underline" on:click={() => reload(params, mode)}>Refresh list</button>
		</div>
	{/if}
	<form class="flex flex-wrap items-end gap-2" on:submit|preventDefault={apply}>
		<label class="grid min-w-0 flex-[1_1_6rem] gap-1">Strategy<input class={field} bind:value={strategy} placeholder="All IDs" /></label>
		<label class="grid min-w-0 flex-[1_1_5rem] gap-1">Asset<input class={field} bind:value={asset} placeholder="All" /></label>
		<label class="grid min-w-0 flex-[1_1_7rem] gap-1">Outcome<select class={field} bind:value={outcome}>
			<option value="">All</option>
			{#each ['skipped','held','filled','pending','observed','proposed'] as choice}<option value={choice}>{label(choice)}</option>{/each}
		</select></label>
		<label class="grid min-w-0 flex-[1_1_7rem] gap-1">Stage<select class={field} bind:value={stage}>
			<option value="">All</option><option value="probation">Probation</option><option value="graduated">Graduated</option><option value="unknown">Unknown</option>
		</select></label>
		{#if mode === 'observe'}
			<label class="grid min-w-0 flex-[1_1_6rem] gap-1">Window<select class={field} bind:value={windowDays}>
				<option value="">All time</option><option value="1">24 hours</option><option value="7">7 days</option><option value="30">30 days</option>
			</select></label>
		{/if}
		<details open={!!(family || side || reason)} class="min-w-0">
			<summary class="min-h-8 cursor-pointer pt-1 text-sc-accent">More filters</summary>
			<div class="flex flex-wrap gap-2">
				<label class="grid min-w-0 flex-1 gap-1">Family<input class={field} bind:value={family} /></label>
				<label class="grid min-w-0 flex-1 gap-1">Reason code<input class={field} bind:value={reason} /></label>
				<label class="grid min-w-0 flex-1 gap-1">Side<select class={field} bind:value={side}><option value="">Both</option><option value="long">Long</option><option value="short">Short</option></select></label>
			</div>
		</details>
		<button class="min-h-9 rounded bg-sc-raise px-4 font-semibold text-sc-ink hover:bg-sc-hover">Apply</button>
		<a href={viewLink('decisions', { mode: params.mode, run_id: params.run_id })} class="inline-flex min-h-9 items-center px-2 text-sc-accent">Reset</a>
	</form>
	<div class="grid min-w-0 items-start gap-3 {selected ? 'lg:grid-cols-[minmax(0,1fr)_minmax(18rem,23rem)]' : ''}">
		<div class="min-w-0 {selected ? 'hidden lg:block' : ''}">
			{#if error}<p role="alert">{error} <button class="min-h-9 text-sc-accent underline" on:click={() => reload(params, mode)}>Retry</button></p>{/if}
			{#if pageData}
				<div class="flex flex-wrap items-center gap-x-3 gap-y-1 border-y border-sc-line py-2">
					<b role="status" class="text-sc-ink">{pageData.total} decisions</b>
					{#each Object.entries(pageData.counts) as [name, amount]}<span>{amount} {label(name).toLowerCase()}</span>{/each}
					{#each Object.entries(pageData.reasons).slice(0, 8) as [name, amount]}
						<a class="inline-flex min-h-8 items-center rounded border border-sc-line px-2 text-sc-accent hover:bg-sc-hover"
							href={viewLink('decisions', { ...params, reason: name })}>{label(name)} · {amount}</a>
					{/each}
				</div>
				{#if pageData.lot_checks && mode === 'observe' && (pageData.total || params.lot_check)}
					<MinimumChecks summary={pageData} {params} />
				{/if}
				{#each pageData.items as row (row.decision_id)}
					<a id={"decision-" + row.decision_id} href={receiptLink(row.decision_id, links)} aria-current={row.decision_id === selected ? 'true' : undefined}
						class="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] gap-2 border-b border-sc-line px-2 py-3 hover:bg-sc-hover {row.decision_id === selected ? 'bg-sc-raise' : ''}">
						<div class="min-w-0 [overflow-wrap:anywhere]">
							<strong class="text-[13px] text-sc-ink">{row.strategy_id} · {row.side} {row.asset}</strong>
							<p>{stamp(row.as_of_ms)} · {label(row.stage)} · {row.source}{row.complete ? '' : ' · Incomplete'}</p>
							<p>Full {units(row.full_units)} → Allowed {units(row.stage_units)} → Rounded {units(row.fitted_units ?? row.rounded_units)}</p>
						</div>
						<div class="max-w-40 text-right [overflow-wrap:anywhere]">
							<b class="text-[13px] text-sc-accent">{label(row.outcome)} →</b>
							{#if row.reasons.length}<p>{label(row.reasons[0])}</p>{/if}
							{#if row.minimum_gap_units != null && Number(row.minimum_gap_units) > 0}
								<p class="tabular-nums">{units(row.minimum_gap_units)} units short of minimum</p>
							{:else}
								<p class="tabular-nums">{usd(row.risk_usd)} risk</p>
							{/if}
						</div>
					</a>
				{:else}
					<p class="py-6">{!latest && mode === 'observe' ? 'No observations yet. The next live scan will record decisions.' : 'No decisions in this selection. A scan with no entry signal creates no order.'}</p>
				{/each}
				{#if pageData.next_cursor}
					<button disabled={pending} class="mt-2 min-h-10 text-sc-accent hover:underline" on:click={() => load(pageData?.next_cursor ?? undefined)}>Load more decisions</button>
				{/if}
			{/if}
			{#if pending}<p role="status" class="py-3">Reading decisions…</p>{/if}
		</div>
		{#if selected}
			{#key JSON.stringify([selected, queryKey])}<AllocationReceipt decisionId={selected} {mode} scopeId={mode === 'observe' ? snapshot?.scope_id : undefined} linkParams={links} closeHref={viewLink('decisions', links).replace('#portfolio', '#decision-' + encodeURIComponent(selected))} />{/key}
		{/if}
	</div>
</div>
