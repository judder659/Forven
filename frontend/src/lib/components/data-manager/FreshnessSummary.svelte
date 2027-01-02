<script lang="ts">
	import type { SlaCensus, SlaState } from '$lib/api/dataManagerTypes';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { STATE_LABEL, STATES, TIER_HELP, TIER_LABEL, TIERS, formatCount, formatPercent, stateTextClass } from './format';
	import { tierTotal } from './health';
	import { catalogHref } from './links';
	import StackedBar from './StackedBar.svelte';

	export let census: SlaCensus;
	const colors: Record<SlaState, string> = {
		fresh: '#59dabc', late: '#efbc77', breach: '#ff95a5', missing: '#a5bfff', frozen: '#65748d',
	};

	// The denominator includes frozen series. Only the server assigns states.
	function distribution(report: SlaCensus) {
		let end = 0;
		return STATES.filter(state => report.states[state] > 0).map(state => {
			const start = end;
			end += report.states[state] * 100 / report.total;
			return colors[state] + ' ' + start + '% ' + end + '%';
		}).join(', ');
	}
</script>

<section class="freshness" aria-label="Series freshness">
	<div class="overview">
		<div class="ring" style:background={'conic-gradient(' + distribution(census) + ')'}>
			<div><strong>{formatPercent(census.states.fresh / census.total)}</strong>fresh</div>
		</div>
		<div class="legend">
			<h2><a href={catalogHref({})}>All series <AgentIcon name="chevron" size={14} /></a></h2>
			{#each STATES as state}
				<a href={catalogHref({ state })}>
					<i style:background={colors[state]}></i>
					{STATE_LABEL[state]} <b>{formatCount(census.states[state])}</b>
				</a>
			{/each}
		</div>
	</div>
	<div class="tiers" aria-label="Freshness by tier">
		{#each TIERS as tier (tier)}
			{@const counts = census.by_tier[tier] ?? {}}
			{@const total = tierTotal(census, tier)}
			<a href={catalogHref({ tier })} title={TIER_HELP[tier]} data-testid="tier-{tier}">
				<strong>{TIER_LABEL[tier]}</strong>
				<b>{formatCount(total)}</b>
				<div class="bar"><StackedBar {counts} height={7} /></div>
				<span class="counts">
					{#each STATES.filter(state => counts[state] > 0) as state (state)}
						<span class={stateTextClass(state)}>{formatCount(counts[state])} {STATE_LABEL[state].toLowerCase()}</span>
					{:else}
						No series
					{/each}
				</span>
				<AgentIcon name="chevron" size={14} />
			</a>
		{/each}
	</div>
</section>

<style>
	.freshness { display: grid; grid-template-columns: minmax(315px, 32%) minmax(0, 1fr); background: #101824; border: 1px solid #253146; border-radius: 14px; }
	.overview { display: flex; justify-content: center; align-items: center; gap: clamp(16px,2vw,32px); padding: 20px; border-right: 1px solid #253146; }
	.ring { width: min(46%,144px); aspect-ratio: 1; border-radius: 50%; padding: 10px; }
	.ring div { background: #101824; height: 100%; display: flex; align-items: center; justify-content: center; flex-direction: column; border-radius: 50%; color: #a4b5cc; font-size: 13px; }
	.ring strong { font-size: clamp(18px, 2cqi, 24px); line-height: 1.3; letter-spacing: -.6px; color: #e9f1fe; font-weight: 600; }
	.legend { flex: 1; max-width: 240px; }
	h2 { margin-bottom: 5px; font-size: 16px; font-weight: 600; }
	h2 a, .legend > a { display: flex; align-items: center; gap: 8px; }
	.legend > a { padding-block: 2px; color: #b7c7dd; font-size: 13px; }
	.legend a:hover { color: #8dbfff; }
	.legend b { margin-left: auto; }
	i { width: 8px; height: 8px; border-radius: 3px; }
	b { font-weight: 550; color: #e9f1fe; }
	.tiers { display: grid; padding: 7px 18px; }
	.tiers a { display: grid; grid-template-columns: 70px 55px minmax(72px, 1fr) minmax(0, 1.55fr) 14px; align-items: center; gap: 14px; padding-block: 10px; }
	.tiers a + a { border-top: 1px solid #223044; }
	.tiers strong { font-size: 14px; font-weight: 500; }
	.tiers b { text-align: right; }
	.bar { overflow: hidden; border-radius: 5px; }
	.tiers :global(svg), h2 :global(svg) { color: #7b94b3; }
	.tiers a:hover, .tiers a:hover :global(svg) { color: #8dbfff; }
	.counts { display: flex; gap: 2px 8px; flex-wrap: wrap; font-size: 12px; color: #a4b5cc; }
	@container market (max-width: 920px) {
		.freshness { grid-template-columns: minmax(0, 1fr); }
		.overview { border: 0; border-bottom: 1px solid #253146; }
	}
	@container market (max-width: 570px) {
		.overview, .tiers { padding: 12px; }
		.tiers a { grid-template-columns: 66px 1fr 18px; gap: 5px; }
		.tiers :global(svg) { grid-area: 1 / 3; }
		.bar, .counts { grid-column: 1 / -1; }
		.ring { padding: 7px; }
	}
</style>
