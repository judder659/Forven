<script lang="ts">
	import { page } from '$app/stores';
	import { portfolio } from '$lib/stores/portfolio';
	import type { ViewName } from '$lib/api/portfolio';
	import { viewLink } from './display';
	import PortfolioBudgetStrip from './PortfolioBudgetStrip.svelte';
	import ExposureBreakdown from './ExposureBreakdown.svelte';
	import DecisionFeed from './DecisionFeed.svelte';
	import PerformanceAudit from './PerformanceAudit.svelte';
	import ReplayPanel from './ReplayPanel.svelte';
	import RehearsalPanel from './RehearsalPanel.svelte';
	import { pilot } from '$lib/stores/pilot';
	import PilotPanel from './PilotPanel.svelte';
	import PoolOverview from './PoolOverview.svelte';
	import PolicyReview from './PolicyReview.svelte';

	export let shared = false;
	export let network: string | null | undefined = null;
	const watermark = new Map<string, { as_of_ms:number; revision:number }>();
	const sections: [ViewName, string][] = [
		['exposure', 'Exposure'], ['pool', 'Shared capital'], ['decisions', 'Decisions'], ['performance', 'Performance'],
		['replay', 'Replay and shadow'], ['policy', 'Policy review'], ['rehearsal', 'Recovery rehearsal']
	];
	$: active = sections.find(([view]) => view === $page.url.searchParams.get('portfolio'))?.[0] ?? 'exposure';
	$: decisionId = $page.url.searchParams.get('decision') ?? '';
	$: simulated = !!$page.url.searchParams.get('run_id') && ['replay','shadow','paper','rehearsal'].includes($page.url.searchParams.get('mode') ?? '');
	$: snapshot = $portfolio.value;
	$: mismatch = !!snapshot && !!network && network !== 'unknown' && snapshot.scope.network !== 'unknown' && snapshot.scope.network !== network;
</script>
<section id="portfolio" aria-labelledby="portfolio-heading" class="min-w-0 scroll-mt-4 rounded-md border border-sc-line bg-sc-panel text-[13px] text-sc-ink2">
	<header class="flex flex-wrap items-center gap-x-6 border-b border-sc-line px-3">
		<h2 id="portfolio-heading" class="py-3 text-[15px] font-semibold text-sc-ink">Portfolio</h2>
		<nav aria-label="Portfolio sections" class="flex flex-wrap gap-x-3">
			{#each sections as [view, name]}
				<a href={viewLink(view)} aria-current={view === active ? 'page' : undefined} data-sveltekit-noscroll
					class="inline-flex min-h-11 items-center border-b-2 px-1 text-[13px] font-medium hover:text-sc-ink {view === active ? 'border-sc-accent text-sc-ink' : 'border-transparent text-sc-ink2'}">{name}</a>
			{/each}
		</nav>
	</header>
	{#if active === 'exposure' || (active === 'decisions' && !simulated)}
		<div class="border-b border-sc-line"><PortfolioBudgetStrip {network} {shared} /></div>
	{/if}
	{#if active === 'exposure'}
		{#if snapshot && !mismatch}<ExposureBreakdown data={snapshot} stale={$portfolio.stale} />{/if}
	{:else if active === 'decisions'}
		{#if (snapshot && !mismatch) || simulated}<DecisionFeed {snapshot} />{/if}
	{:else if active === 'pool'}
		{#if $pilot.mode==='pool' || $pilot.mode==='unknown'}
			<PilotPanel {network} />
		{:else if $pilot.mode==='checking'}
			<p role="status" class="p-3">Checking the execution mode…</p>
		{:else if snapshot && !mismatch && !$portfolio.stale}
			{#key snapshot.scope_id}
				<PoolOverview {watermark} scope={snapshot.scope_id} updated={snapshot.as_of_ms} />
			{/key}
		{:else}
			<p class="p-3" role="status">Account details unavailable. <button class="min-h-10 text-sc-accent underline" on:click={portfolio.refresh}>Refresh portfolio</button></p>
		{/if}
	{:else if active === 'performance'}
		<PerformanceAudit />
	{:else if active === 'replay'}
		{#key $page.url.searchParams.get('run')}<ReplayPanel runId={$page.url.searchParams.get('run') ?? ''} />{/key}
	{:else if active === 'rehearsal'}
		<RehearsalPanel />
	{:else if active === 'policy'}
		{#key JSON.stringify([decisionId, $page.url.searchParams.get('run_id')])}<PolicyReview {decisionId} runId={$page.url.searchParams.get('run_id') ?? undefined} />{/key}
	{/if}
</section>
