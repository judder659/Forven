<script lang="ts">
	import { createEventDispatcher, onMount } from 'svelte';
	import type { AgentFleet, AgentYield } from '$lib/api/agentsHub';
	import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
	import { fmtSpend, plural } from '$lib/utils/agentsHub/format';
	import { parseUtc, shortDateTime } from '$lib/utils/forge/time';
	import { furthestReach } from '$lib/utils/agentsHub/yield';
	import AgentIcon from './AgentIcon.svelte';

	export let fleet: AgentFleet;
	export let produced: AgentYield | null;
	export let mainnet: MainnetResearchStatus | null;
	export let headline: string[];
	export let issues: number | null;
	export let stale: boolean;
	const dispatch = createEventDispatcher<{ attention: void; output: void; research: void }>();

	let dialog: HTMLDialogElement;
	let previous: number | null = null;
	const key = 'forven.agents.lastOutput';
	// Store a time only. The yield feed covers the selected window in full,
	// whereas the activity feed is truncated and cannot give a visit total.
	function markSeen() {
		const until = parseUtc(produced?.until);
		if (!until || stale || !completeDates) return;
		try {
			if (until > (Number(localStorage.getItem(key)) || 0)) localStorage.setItem(key, String(until));
		} catch { /* Storage disabled. Keep the selected time window. */ }
	}

	onMount(() => {
		try { previous = Number(localStorage.getItem(key)) || null; } catch { /* First visit */ }
		return markSeen;
	});

	$: since = parseUtc(produced?.since);
	$: end = parseUtc(produced?.until);
	$: completeDates = produced?.strategies.every(item => parseUtc(item.created_at) !== null);
	$: cutoff = completeDates && previous && since && end && previous >= since && previous < end ? previous : null;
	$: candidates = produced?.strategies.filter(item => !cutoff || (parseUtc(item.created_at) ?? 0) > cutoff) ?? [];
	$: paper = candidates.filter(item => ['paper', 'live'].includes(furthestReach(item))).length;
	$: period = cutoff ? 'Since your last visit' : fleet.window === '7d' ? 'Last 7 days' : 'Last 24 hours';
	$: outcome = produced && !stale
		? plural(candidates.length, 'candidate') + ' created' + (paper > 0 ? ', ' + paper + ' reached paper' : '') + '.'
		: stale ? 'Latest output unavailable.' : 'Reading strategy output…';
	function jump(target: 'attention' | 'output' | 'research') {
		dialog.close();
		dispatch(target);
	}
</script>

<svelte:window on:pagehide={markSeen} />
<button class="brief" type="button" data-testid="agents-brief" on:click={() => dialog.showModal()}>
	<AgentIcon name="brief" size={19} />
	<span class="grow"><b>{period}</b> · {outcome}
		{#if issues !== null}<span class:pending={issues > 0}> {headline.at(-1)}</span>{/if}
	</span>
	<AgentIcon name="chevron" size={15} />
</button>
<dialog bind:this={dialog} aria-labelledby="brief-title" class="agents-popup">
	<div class="flex items-center justify-between gap-3">
		<h2 id="brief-title" class="flex items-center gap-2"><AgentIcon name="brief" size={20} />{period}</h2>
		<button type="button" aria-label="Close briefing" class="icon-btn" on:click={() => dialog.close()}><AgentIcon name="close" /></button>
	</div>
	<p>{outcome} {#if cutoff}Since {shortDateTime(cutoff)} on this browser.{/if}</p>
	{#if mainnet?.active && mainnet.report?.study}
		{@const study = mainnet.report.study}
		<button class="readout" on:click={() => jump('research')}>
			<strong>{study.title}</strong>
			<span>{study.conclusion || study.evidence}</span>
		</button>
	{/if}
	<div class="readout" data-testid="agents-headline">
		<strong>Fleet · {fleet.window === '7d' ? '7 days' : '24 hours'}</strong>
		{#each headline as sentence}<span>{sentence}</span>{/each}
		<span>30-day spend · {fmtSpend(fleet.totals.spend_details?.d30, fleet.totals.spend_d30)}</span>
	</div>
	<div class="flex flex-wrap items-center justify-between gap-2">
		<button class="terminal-button" on:click={() => jump('output')}>View strategy output</button>
		{#if issues || issues === null}<button class="terminal-button-primary" on:click={() => jump('attention')}>Review alerts</button>{/if}
	</div>
</dialog>

<style>
	.brief {
		display: flex; align-items: center; gap: 10px; width: 100%; padding: 14px 18px;
		font-size: 13px; text-align: left; line-height: 1.5; color: #bdcfe7;
		border-top: 1px solid #29374c; background: #1523398c; transition: background .2s;
	}
	.brief:hover { background: #1e304b; }
	.brief b { color: #e9f1fe; font-weight: 600; }
	.brief :global(svg:first-child) { color: #8dbfff; }
	.pending { color: #f8c582; }
	@container dashboard (max-width: 600px) {
		.brief { font-size: 12px; padding: 12px; gap: 8px; }
	}
</style>
