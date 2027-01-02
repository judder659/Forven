<script lang="ts">
	import { onMount } from 'svelte';
	import { getDecisions, type DecisionPage } from '$lib/api/portfolio';
	import { label, receiptLink, stamp, usd, viewLink } from './display';

	export let strategyId: string;
	let results: DecisionPage | null = null;
	let unavailable = false;
	onMount(() => {
		let active = true;
		const fetchHistory = async () => {
			try {
				const data = await getDecisions({ strategy_id: strategyId, limit: 10 });
				if (active) results = data;
			} catch {
				if (active) unavailable = true;
			}
		};
		void fetchHistory();
		return () => { active = false; };
	});
	$: latest = results?.items[0];
</script>
{#if results || unavailable}
	<div class="my-2 grid min-w-0 gap-1 rounded border border-sc-line bg-sc-panel2 px-2.5 py-2 text-xs leading-5 text-sc-ink2" data-testid="strategy-allocation">
		<div class="flex flex-wrap items-center justify-between gap-2">
			<strong class="text-sc-ink">Position sizing</strong>
			<a class="text-sc-accent hover:underline" href={viewLink('decisions', { strategy_id: strategyId })}>Decision history →</a>
		</div>
		{#if latest && results}
			<a class="text-sc-accent hover:underline" href={receiptLink(latest.decision_id, {strategy_id: strategyId})}>
				{stamp(latest.as_of_ms)} · {label(latest.outcome)} {latest.reasons.map(label).join(' · ')} →
			</a>
			<p>Full {latest.full_units ?? 'Unknown'} · Allowed {latest.stage_units ?? 'Unknown'} · Minimum {latest.minimum_units ?? 'Unknown'} {latest.asset}</p>
			<p>Allowed risk {usd(latest.stage_risk_usd)} · Minimum risk {usd(latest.minimum_risk_usd)} · Filled {latest.filled_units ?? 'Unknown'}</p>
			<p>{results.counts.skipped ?? 0} skipped out of {results.total} observed decisions. A size skip does not count as a strategy failure.</p>
		{:else}<p>{unavailable ? 'Sizing history unavailable.' : 'No sizing decision recorded yet.'}</p>{/if}
	</div>
{/if}
