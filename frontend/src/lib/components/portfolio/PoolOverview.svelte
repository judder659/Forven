<script lang="ts">
	import { onDestroy } from 'svelte';
	import { page } from '$app/stores';
	import { getPool, getPoolDetail, type PoolSnapshot, type Preview, type PoolDecision as Decision } from '$lib/api/pool';
	import { portfolioError } from '$lib/api/portfolio';
	import { portfolio } from '$lib/stores/portfolio';
	import { receiptLink, stamp, units, usd, viewLink, width } from './display';
	import { reasonText, validSnapshot } from './poolDisplay';
	import PoolDecision from './PoolDecision.svelte';
	import PoolSandbox from './PoolSandbox.svelte';
	import PoolQueue from './PoolQueue.svelte';
	import PoolDrill from './PoolDrill.svelte';
	import PoolSignals from './PoolSignals.svelte';
	import PoolCompetition from './PoolCompetition.svelte';

	export let scope: string;
	export let updated: number;
	let data: PoolSnapshot|null = null;
	let selected: Decision|null = null;
	let preview: Preview|null = null;
	let error='';
	let message='';
	let pendingMessage='';
	let request=0;
	let pinned='';
	export let watermark = new Map<string, { as_of_ms:number; revision:number }>();
	let receiptError='';
	let detailRequest=0;
	let expired=false;
	let timer:ReturnType<typeof setTimeout>;

	function invalidate() {
		request++;
		detailRequest++;
		clearTimeout(timer);
	}
	onDestroy(invalidate);
	async function refresh(id: string, timestamp: number) {
		const ticket=++request;
		if (!timestamp || !id) return;
		error='';
		try {
			const response=await getPool(id);
			if (ticket!==request) return;
			if (!validSnapshot(response,id,watermark.get(id) ?? null,timestamp)) {
				data=null;
				throw Error('Snapshot mismatch');
			}
			watermark.set(id,{ as_of_ms:response.as_of_ms, revision:response.revision });
			data=response;
			if (pendingMessage) {
				message=pendingMessage;
				pendingMessage='';
			}
			expired=false;
			clearTimeout(timer);
			timer=setTimeout(() => {expired=true;data=null;error='Pool update overdue. Current values are unknown.';},45000);
		} catch(err) {
			if (ticket!==request) return;
			error=pendingMessage
				? 'The simulation was saved. Refresh to load the current settings.'
				: portfolioError(err);
			data=null;
		}
	}
	function committed(text: string, revision: number) {
		if (!data) return;
		// A confirmed write makes the previous controls obsolete immediately.
		// Keep the revision floor across retries and competing portfolio polls.
		watermark.set(scope, { as_of_ms:data.as_of_ms, revision });
		pendingMessage=text;
		void refresh(scope,updated);
	}
	async function inspect(id:string, batch:string, intent:string) {
		const ticket=++detailRequest;
		pinned=JSON.stringify([id,batch,intent]);
		selected=null;
		receiptError='';
		if (!batch || !intent) return;
		try {
			const detail=await getPoolDetail(id,batch,intent);
			if (ticket!==detailRequest) return;
			if (id!==detail.scope_id || batch!==detail.batch_id || intent!==detail.decision.intent || !detail.complete) {
				throw Error('Receipt not available');
			}
			selected=detail.decision;
		} catch {
			if (ticket===detailRequest) receiptError='This exact receipt is unavailable. No other decision has been substituted.';
		}
	}

	$: void refresh(scope,updated);
	$: batch=$page.url.searchParams.get('pool_batch') ?? '';
	$: intent=$page.url.searchParams.get('pool_intent') ?? '';
	$: if (JSON.stringify([scope,batch,intent])!==pinned) void inspect(scope,batch,intent);
	$: safe=!!data?.available && !data.reasons.length && !data.entry_veto;
</script>

<section class="grid min-w-0 gap-4 p-3 text-[13px] leading-5 md:p-4" aria-label="Shared capital" data-testid="pool-overview">
	{#if error}
		<p class="text-amber-300" role="alert">{error} <button class="min-h-10 text-sc-accent underline" on:click={() => {portfolio.refresh();void refresh(scope,updated);}}>Refresh</button></p>
	{:else if !data || expired || data.scope_id!==scope}
		<p role="status">Checking the selected account…</p>
	{:else}
		{@const week=data.week}
		<header class="flex flex-wrap items-center justify-between gap-3">
			<div>
				<h3 class="text-lg font-semibold text-sc-ink">Shared capital</h3>
				<p>{reasonText(data.scope.network)} · Wallet {data.scope.wallet==='profile'?'unverified':data.scope.wallet.slice(0,8)} · {stamp(data.as_of_ms)}</p>
			</div>
			<div class="flex flex-wrap items-center gap-3">
				<span class="rounded-md border border-sc-line2 bg-sc-panel2 px-2 py-1">Allocator · {reasonText(data.allocation)}</span>
				<a href={viewLink('replay')} class="text-sc-accent">Compare replays →</a>
			</div>
		</header>
		{#if data.exit_health==='review'}
			<p role="alert" class="rounded border border-red-700 bg-red-950/30 p-3 text-red-200">Check protection immediately. Last watcher update {stamp(data.watcher_ms)}. <a class="underline" href="/live-trades">Open live controls</a></p>
		{/if}
		{#if data.entry_veto || data.reasons.length}
			<p class="rounded border border-amber-500/50 p-3 text-amber-300" role="status">Current capacity unavailable · {[...(data.entry_veto ? [data.entry_veto]:[]), ...data.reasons].map(reasonText).join(' · ')}</p>
		{/if}
		<dl class="grid grid-cols-2 gap-px overflow-hidden rounded-md border border-sc-line bg-sc-line sm:grid-cols-4">
			{#each [['Equity',usd(data.equity)],['Loss at stops',usd(safe?data.budget.forward_usd:null)],
				['Stop budget left',usd(safe?data.budget.remaining_usd:null)],['Protection',reasonText(data.exit_health)]] as [title,value]}
				<div class="min-w-0 break-words bg-sc-panel2 p-3">
					<dt class="text-xs">{title}</dt><dd class="mt-1 text-base font-semibold tabular-nums text-sc-ink">{value}</dd>
				</div>
			{/each}
		</dl>
		<p class="text-xs">Observed account · Prices {stamp(data.mark_ms)} · Balance {stamp(data.equity_ms)} · The pool has no live order authority.</p>
		{#each data.coins as coin}
			<div class="grid gap-2 border-b border-sc-line pb-3">
				<div class="flex flex-wrap justify-between gap-2"><strong class="text-sc-ink">{coin.asset} · {coin.legs} open legs</strong><span>Exchange net {units(coin.venue_units)} {coin.asset}</span></div>
				<div class="grid grid-cols-2 gap-px" aria-hidden="true">
					<div class="flex justify-end rounded-l bg-sc-line"><span class="h-2 rounded-l bg-emerald-400" style:width={width(coin.long,Math.max(Number(coin.long),Number(coin.short)))}></span></div>
					<div class="rounded-r bg-sc-line"><div class="h-2 rounded-r bg-orange-400" style:width={width(coin.short,Math.max(Number(coin.long),Number(coin.short)))}></div></div>
				</div>
				<div class="flex justify-between"><span>Long {units(coin.long)}</span><span>Short {units(coin.short)}</span></div>
				{#if coin.legs && coin.venue_units==='0'}<strong class="text-sc-ink">Net flat · Strategy exits still need monitoring.</strong>{/if}
				<p>Carry {units(coin.carry_units)} · Emergency stop {coin.venue_units==='0'?'No net position':usd(coin.disaster_stop)} {coin.issue?'· '+reasonText(coin.issue):''}</p>
				<details><summary class="cursor-pointer text-sc-accent">Strategy legs</summary><p class="break-all">{coin.strategies.join(' · ') || 'No attributed legs'}</p></details>
			</div>
		{/each}
		<div class="grid min-w-0 gap-5 border-t border-sc-line pt-4 xl:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)]">
			<div class="min-w-0">
				{#if pendingMessage}
					<p role="status">Refreshing simulation settings…</p>
				{:else}
					{#if message}<p role="status" class="mb-3 text-emerald-300">{message}</p>{/if}
					{#key data.scope_id + '/' + data.revision}<PoolSandbox {data} {committed} bind:preview/>{/key}
				{/if}
			</div>
			<div class="grid min-w-0 content-start gap-4">
				{#if preview && preview.scope_id === data.scope_id && preview.revision === data.revision && preview.competition?.length}
					<PoolCompetition {preview} />
				{/if}
				<section class="grid min-w-0 content-start gap-3 rounded-md border border-sc-line p-3" aria-label="Observed signals">
				<h3 class="text-base font-semibold text-sc-ink">Signal outcomes · 7 days</h3>
				<p>{week.complete} of {week.scans} scans complete · {week.repeated} repeat observations</p>
				{#if !week.schedule_verified}<p class="text-xs">The expected scan schedule is unverified. The full seven-day rate is unknown.</p>{/if}
				{#if week.signals === null || week.scans!==week.complete}
					<p class="text-amber-300">Coverage incomplete. Missing scans cannot be counted as quiet periods.</p>
				{:else if !week.signals}
					<p>No entry signal was recorded in these scans.</p>
				{/if}
				{#each Object.entries(week.groups) as [key,n]}
					{@const latest=week.examples[key]}
					<div>
						<div class="flex justify-between"><span>{reasonText(key)}</span><b class="text-sc-ink">{n}{week.signals != null ? ` / ${week.signals}` : ''}</b></div>
						<div aria-hidden="true" class="my-1 h-1.5 rounded bg-sc-line2"><div class="h-full rounded bg-sc-accent" style:width={width(n,week.signals)}></div></div>
						{#if latest}<a class="text-sc-accent" href={receiptLink(latest.id)}>{latest.strategy} · {latest.asset} · {reasonText(latest.reason||latest.outcome)} →</a>{/if}
					</div>
				{/each}
				<p class="text-xs">Observed scans only · Last scan {stamp(week.last_ms)}</p>
				{#key scope}<PoolSignals {scope} {week}/>{/key}
				<h4 class="border-t border-sc-line pt-3 font-semibold text-sc-ink">Pool comparison · Last 100 scans</h4>
				{#if data.comparison.scans}
					<p>{data.comparison.complete} of {data.comparison.scans} paired · {data.comparison.distinct} distinct decisions</p>
					{#each Object.entries(data.comparison.gaps) as [key,n]}<p>{reasonText(key)} · {n}</p>{/each}
				{:else}<p>No paired scans yet. Simulation results stay separate from the account above.</p>{/if}
				{#if data.latest?.complete}
					{#each data.latest.decisions as d}
						<a class="min-h-9 text-sc-accent" href={viewLink('pool',{pool_batch:data.latest.batch_id,pool_intent:d.intent})}>
							{d.strategy} · {d.asset} · {reasonText(d.status)} · {reasonText(d.reasons[0]??d.fit.status)} →
						</a>
					{/each}
				{/if}
				{#if receiptError}<p role="alert">{receiptError}</p>{/if}
				{#if selected && intent===selected.intent}
					<h4 class="font-semibold text-sc-ink">{selected.strategy} · {selected.asset} · {stamp(selected.bar_ms)}</h4>
					<PoolDecision decision={selected}/>
				{/if}
				</section>
			</div>
		</div>
		<PoolDrill />
		{#key $page.url.searchParams.get('pool_strategy')}<PoolQueue {data} initialSearch={$page.url.searchParams.get('pool_strategy') ?? ''} />{/key}
	{/if}
</section>
