<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import { RAIL_STAGES, type FlowSummary, type RailStage } from '$lib/utils/forge/flow';
	import { STATUS_META, TONE_BAR, type ForgeStatusKey } from '$lib/utils/forge/status';
	import type { BookTotals, LiveTotals } from '$lib/utils/forge/forward';
	import type { CauseCount } from '$lib/utils/forge/causes';
	import { fmtUsd, signClass } from '$lib/utils/strategyContainer/format';

	/** Strategies in each stage right now (the Forge's own rows). */
	export let counts: Record<RailStage, number>;
	/** Explainer status tallies per stage; empty while the explainer runs. */
	export let statusByStage: Record<RailStage, Partial<Record<ForgeStatusKey, number>>>;
	export let flow: FlowSummary | null = null;
	export let detailed = false;
	export let sharedPool = false;
	export let windowLabel = '24h';
	export let paper: BookTotals | null = null;
	export let live: LiveTotals | null = null;
	export let graveyardTotal: number | null = null;
	export let topCause: CauseCount | null = null;
	/** What the top cause was computed over, e.g. "last 24h" or "newest 500 loaded". */
	export let topCauseScope = '';
	/** The stage the table is filtered to ('all' for none, 'graveyard' for the graveyard). */
	export let selected = 'all';
	/** False until the gate explainer has answered once. */
	export let statusReady = false;

	const dispatch = createEventDispatcher<{ stage: string }>();

	let LABELS: Record<RailStage, string>;
	$: LABELS = {
		quick_screen: 'Quick screen',
		gauntlet: 'Gauntlet',
		paper: 'Paper',
		probation: sharedPool ? 'Live checks & pauses' : 'Live · probation',
		live_graduated: 'Live',
	};
	const ORDER: ForgeStatusKey[] = ['awaiting_operator', 'entries_held', 'blocked_merit', 'slot_contention', 'ready', 'in_flight', 'waiting_evidence', 'probation', 'live', 'unknown'];

	// Takes the tallies as an argument so the template re-runs it when they change.
	function segments(byStage: typeof statusByStage, stage: RailStage, sharedPool: boolean) {
		const tally = byStage?.[stage] ?? {};
		const total = ORDER.reduce((sum, key) => sum + (tally[key] ?? 0), 0);
		return ORDER.filter((key) => (tally[key] ?? 0) > 0).map((key) => ({
			key,
			count: tally[key] ?? 0,
			share: total > 0 ? (tally[key] ?? 0) / total : 0,
			meta: sharedPool && key === 'probation' ? { ...STATUS_META[key], label: 'Live checks', short: 'checks' } : STATUS_META[key],
		}));
	}

	function pct(rate: number | null): string {
		if (rate === null) return '';
		const value = rate * 100;
		return value > 0 && value < 1 ? '<1%' : `${Math.round(value)}%`;
	}

	function n(value: number | null | undefined): string {
		return typeof value === 'number' && Number.isFinite(value) ? value.toLocaleString('en-US') : '—';
	}

	function select(key: string) {
		dispatch('stage', selected === key ? 'all' : key);
	}
</script>

<section class:compact={!detailed} class="overflow-hidden rounded-lg border border-sc-line bg-sc-panel" data-testid="forge-pipeline">
	<div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-[repeat(5,minmax(0,1fr))_minmax(0,1.05fr)]">
		{#each RAIL_STAGES as stage, index (stage)}
			{@const f = stage === 'probation' ? null : (flow?.byStage[stage] ?? null)}
			{@const segs = segments(statusByStage, stage, sharedPool)}
			<button
				type="button"
				class="group relative grid min-w-0 content-start gap-1.5 border-b border-r border-sc-line px-4 pb-3 pt-3 text-left transition-colors hover:bg-sc-hover lg:border-b-0 {selected === stage ? 'bg-sc-panel2 shadow-[inset_0_-3px_0_0_#85b6ff]' : ''}"
				aria-pressed={selected === stage}
				data-testid={`forge-stage-${stage}`}
				on:click={() => select(stage)}
			>
				<div class="flex items-center justify-between gap-2">
					<span class="text-[13px] font-medium text-sc-ink2 group-hover:text-sc-ink">{LABELS[stage]}</span>
					{#if index < RAIL_STAGES.length - 1 && f}
						<span
							class="extra hidden items-center gap-1 rounded-full border border-sc-line2 bg-sc-bg px-1.5 py-px font-plex-mono text-[10.5px] text-sc-ink2 lg:inline-flex"
							title={`${f.promoted} promoted from ${LABELS[stage].toLowerCase()} to ${LABELS[RAIL_STAGES[index + 1]].toLowerCase()} in the last ${windowLabel}`}
						>{f.promoted}<span aria-hidden="true" class="text-sc-ink3">→</span></span>
					{/if}
				</div>
				<div class="flex items-baseline gap-1.5">
					<span class="font-plex-mono text-[26px] font-medium leading-none tracking-[-0.02em] text-sc-ink">{n(counts[stage])}</span>
					<span class="extra text-[11px] text-sc-ink3">now</span>
				</div>
				<div class="extra flex h-1.5 w-full overflow-hidden rounded-full bg-sc-line" title={segs.map((s) => `${s.count} ${s.meta.label.toLowerCase()}`).join(' · ')}>
					{#each segs as seg (seg.key)}
						<i class={`block h-full ${TONE_BAR[seg.meta.tone]}`} style={`width:${(seg.share * 100).toFixed(2)}%`}></i>
					{/each}
				</div>
				{#if segs.length > 0}
					<div class="extra break-words text-xs text-sc-ink2" title={segs.map((s) => `${s.count} ${s.meta.label.toLowerCase()}`).join(' · ')}>
						{#each segs.slice(0, 3) as seg, i (seg.key)}{#if i > 0}<span class="text-sc-ink4">{' · '}</span>{/if}<span class={seg.meta.tone === 'caution' ? 'text-[#e7b24a]' : seg.meta.tone === 'fail' ? 'text-[#f2956f]' : ''}>{seg.count} {seg.meta.short}</span>{/each}
					</div>
				{:else}
					<div class="extra text-[11px] text-sc-ink4">{counts[stage] === 0 ? 'Empty right now' : statusReady ? 'Not assessed' : 'Reading the gates…'}</div>
				{/if}
				<div class="extra mt-0.5 grid gap-0.5 border-t border-sc-line pt-1.5 text-[11px] leading-snug">
					{#if stage === 'probation'}
						<span class="text-sc-ink2">Live checks and pauses</span>
						{#if flow}<span class="text-sc-ink3"><b class="font-plex-mono font-medium text-sc-ink">{n(flow.byStage.live_graduated.entered)}</b> started in the last {windowLabel}</span>{/if}
					{:else if !f}
						<span class="text-sc-ink4">Loading flow…</span>
					{:else if stage === 'quick_screen'}
						<span class="text-sc-ink2"><b class="font-plex-mono font-medium text-sc-ink">{n(flow?.screened)}</b> screened{#if f.passRate !== null}<span class="text-sc-ink3"> · {pct(f.passRate)} pass</span>{/if}</span>
						<span class="text-sc-ink3"><b class="font-plex-mono font-medium text-[#f2956f]">{n(f.archived)}</b> to graveyard</span>
					{:else if stage === 'live_graduated'}
						<span class="text-sc-ink2">{sharedPool ? 'Shared capital' : 'Outside probation'}</span>
						<span class="text-sc-ink3"><b class="font-plex-mono font-medium {f.archived > 0 ? 'text-[#f2956f]' : 'text-sc-ink2'}">{n(f.archived)}</b> to graveyard</span>
					{:else}
						<span class="text-sc-ink2"><b class="font-plex-mono font-medium text-sc-ink">{n(f.entered)}</b> entered{#if f.passRate !== null}<span class="text-sc-ink3"> · {pct(f.passRate)} pass</span>{/if}</span>
						<span class="text-sc-ink3"><b class="font-plex-mono font-medium {f.archived > 0 ? 'text-[#f2956f]' : 'text-sc-ink2'}">{n(f.archived)}</b> to graveyard</span>
					{/if}
					{#if stage === 'paper' && paper}
						<span class="text-sc-ink3" title="Realized P&L across every paper session, booked net on each strategy's simulated paper book. Not wallet money.">
							Paper book <b class={`font-plex-mono font-medium ${signClass(paper.pnlUsd)}`}>{paper.coverage || fmtUsd(paper.pnlUsd, 0)}</b>{#if paper.open > 0} · {paper.open} open{/if}
						</span>
					{:else if stage === 'live_graduated' && live}
						<span class="text-sc-ink3" title="Realized live P&L in wallet dollars, net of recorded fees and funding. Not the wallet balance.">
							All live P&amp;L <b class={`font-plex-mono font-medium ${signClass(live.pnlUsd)}`}>{live.coverage || fmtUsd(live.pnlUsd, 2)}</b>{#if live.open > 0} · {live.open} in position{/if}
						</span>
					{/if}
				</div>
			</button>
		{/each}
		<button
			type="button"
			class="group grid min-w-0 content-start gap-1.5 bg-[repeating-linear-gradient(135deg,transparent_0_6px,rgba(255,255,255,0.012)_6px_12px)] px-4 pb-3 pt-3 text-left transition-colors hover:bg-sc-hover {selected === 'graveyard' ? 'bg-sc-panel2 shadow-[inset_0_-3px_0_0_#85b6ff]' : ''}"
			aria-pressed={selected === 'graveyard'}
			data-testid="forge-stage-graveyard"
			on:click={() => select('graveyard')}
		>
			<span class="text-[13px] font-medium text-sc-ink2 group-hover:text-sc-ink">Graveyard</span>
			<div class="flex items-baseline gap-1.5">
				<span class="font-plex-mono text-[26px] font-medium leading-none tracking-[-0.02em] text-sc-ink2">{n(graveyardTotal)}</span>
				<span class="extra text-[11px] text-sc-ink3">total</span>
			</div>
			<div class="extra text-[11px] text-sc-ink2">
				{#if flow}
					<b class="font-plex-mono font-medium text-[#f2956f]">+{n(flow.archivedTotal)}</b> in the last {windowLabel}
				{:else}
					<span class="text-sc-ink4">Loading flow…</span>
				{/if}
			</div>
			<div class="extra mt-0.5 grid gap-0.5 border-t border-sc-line pt-1.5 text-[11px] leading-snug">
				{#if topCause}
					<span class="text-sc-ink3">Top cause{#if topCauseScope} · {topCauseScope}{/if}</span>
					<span class="truncate text-sc-ink2" title={`${topCause.label}${topCause.topDetail ? ` — mostly ${topCause.topDetail}` : ''}`}>
						{topCause.label} <b class="font-plex-mono font-medium text-sc-ink">{Math.round(topCause.share * 100)}%</b>
					</span>
				{:else}
					<span class="text-sc-ink4">Causes load with the graveyard</span>
				{/if}
			</div>
		</button>
	</div>
</section>

<style>
	.compact .extra { display: none; }
</style>
