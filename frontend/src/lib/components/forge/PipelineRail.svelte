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
	export let ready = true;
	// Compare current stage populations only. The archive is cumulative.
	$: activeTotal = RAIL_STAGES.reduce((sum, key) => sum + counts[key], 0);
	const stageStyles = {
		quick_screen: { color: '#8dbfff', path: 'M21 21l-5.5-5.5M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0ZM7 10l2 2 4-4' },
		gauntlet: { color: '#b9a3ff', path: 'M12 2 4 5v6c0 6 8 11 8 11s8-5 8-11V5zM8 11l3 3 5-6' },
		paper: { color: '#68d8f3', path: 'M5 3h10l4 4v14H5zM14 3v5h5M9 12h6M9 16h4' },
		probation: { color: '#efbc77', path: 'M3 12a9 9 0 1 1 18 0 9 9 0 1 1-18 0ZM12 7v5l3 2' },
		live_graduated: { color: '#59dabc', path: 'M2 12h5l3-9 4 18 3-9h5' },
		graveyard: { color: '#a4b5cc', path: 'M3 4h18v5H3zM5 9v11h14V9M10 13h4' },
	};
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

{#snippet icon(stage: keyof typeof stageStyles)}
	<svg aria-hidden="true" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
		<path d={stageStyles[stage].path} />
	</svg>
{/snippet}

<section class:compact={!detailed} data-testid="forge-pipeline" aria-label="Strategy stages">
	<div class="rail">
		{#each RAIL_STAGES as stage, index (stage)}
			{@const f = stage === 'probation' ? null : (flow?.byStage[stage] ?? null)}
			{@const segs = segments(statusByStage, stage, sharedPool)}
			<button
				type="button"
				style:--stage={stageStyles[stage].color}
				aria-pressed={selected === stage}
				data-testid={`forge-stage-${stage}`}
				on:click={() => select(stage)}
			>
				<div class="label">{@render icon(stage)}{LABELS[stage]}</div>
				<div class="count">
					<span class="font-plex-mono text-[26px]">{ready ? n(counts[stage]) : '—'}</span>
					{#if index < RAIL_STAGES.length - 1 && f}
						<span
							class="extra hidden items-center gap-1 rounded-full border border-sc-line2 bg-sc-bg px-1.5 py-px font-plex-mono text-[10.5px] text-sc-ink2 lg:inline-flex"
							title={`${f.promoted} promoted from ${LABELS[stage].toLowerCase()} to ${LABELS[RAIL_STAGES[index + 1]].toLowerCase()} in the last ${windowLabel}`}
						>{f.promoted}<span aria-hidden="true" class="text-sc-ink3">→</span></span>
					{/if}
				</div>
				{#if !detailed && ready && activeTotal > 0}
					<div class="share" title={pct(counts[stage] / activeTotal) + ' of strategies currently in the pipeline'}>
						<i style:width={counts[stage] / activeTotal * 100 + '%'}></i>
					</div>
				{/if}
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
			style:--stage={stageStyles.graveyard.color}
			aria-pressed={selected === 'graveyard'}
			data-testid="forge-stage-graveyard"
			on:click={() => select('graveyard')}
		>
			<div class="label">{@render icon('graveyard')}Graveyard</div>
			<div class="count">
				<span class="font-plex-mono text-[26px]">{n(graveyardTotal)}</span>
				<span class="text-[12px] text-sc-ink3">total</span>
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
	section { container: stages / inline-size; }
	.rail { display: grid; grid-template-columns: repeat(6, minmax(0,1fr)); gap: 10px; }
	button {
		display: flex; flex-direction: column; gap: 9px; min-width: 0; padding: 14px 15px; text-align: left;
		background: #101824; border: 1px solid #253146; border-radius: 12px; transition: background .15s, border-color .15s;
	}
	button:hover { border-color: #415675; background: #162234; }
	button[aria-pressed=true] { border-color: var(--stage); background: color-mix(in srgb, var(--stage) 9%, #101824); }
	.label, .count { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; }
	.label { flex-wrap: nowrap; color: #c4d5ed; font-size: 13px; font-weight: 500; line-height: 1.3; }
	.label svg { color: var(--stage); flex: none; }
	.count { width: 100%; color: #edf5ff; gap: 4px; justify-content: space-between; }
	.count > span:first-child { font-size: 25px; font-family: inherit; font-weight: 550; line-height: 1.15; letter-spacing: -.5px; }
	.compact .count { margin-top: auto; }
	.share { width: 100%; height: 4px; border-radius: 3px; background: #253146; overflow: hidden; }
	.share i { display: block; height: 100%; border-radius: inherit; background: var(--stage); }
	.extra { max-width: 100%; }
	button > .extra { width: 100%; font-size: 12px; }
	.compact .extra { display: none; }
	@container stages (max-width: 1010px) {
		.rail { grid-template-columns: repeat(3,minmax(0,1fr)); gap: 8px; }
		button { padding: 12px; gap: 7px; }
		.count > span:first-child { font-size: 22px; }
	}
	@container stages (max-width: 590px) {
		.rail { grid-template-columns: repeat(2,minmax(0,1fr)); }
		.label { font-size: 12px; }
		.count > span:first-child { font-size: 20px; }
	}
</style>
