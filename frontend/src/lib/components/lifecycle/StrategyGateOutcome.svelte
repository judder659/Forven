<script lang="ts">
	import type { PipelineExplainStrategy } from '$lib/api/lifecycle';
	import GateMeasurements from './GateMeasurements.svelte';

	export let gate: PipelineExplainStrategy;
	export let refresh: () => void;
	export let navigate: (tab: string, anchor?: string) => void;
	export let refreshing = false;

	const labels: Record<string, string> = {
		queued: 'Queued', in_flight: 'Running', collecting: 'Awaiting result collection', waiting_evidence: 'Waiting for evidence',
		blocked_merit: 'Failed gate', awaiting_operator: 'Needs review', slot_contention: 'Waiting for a slot',
		ready: 'Checks passed', untestable: 'Unable to test', archived: 'Archived', rejected: 'Rejected',
		probation: 'Live probation', live: 'Live stage', reference: 'Reference strategy',
	};
	const tabs: Record<string, [string, string, string?]> = {
		run_optimization: ['Open optimization', 'parameters'], apply_best_params: ['Review parameters', 'parameters'],
		run_backtest: ['Open backtests', 'runs'], run_confirmation_backtest: ['Open backtests', 'runs'],
		run_validation_suite: ['Review validation tests', 'robustness', 'rb-run'],
		re_run_validation_suite: ['Review validation tests', 'robustness', 'rb-run'],
		run_timeframe_sweep: ['Review timeframes', 'parameters'], review_strategy: ['Review history', 'activity'],
	};
	$: action = gate.next_action;
	$: tab = action ? tabs[action.key] : null;
	$: data = gate.evidence?.data_readiness;
	$: affected = gate.blockers.flatMap((blocker) => blocker.validation_steps ?? []);
</script>

<div class="grid min-w-0 gap-2 text-[12px] leading-relaxed text-sc-ink2 [overflow-wrap:anywhere]" data-testid="strategy-gate-outcome">
	<div class="flex flex-wrap items-baseline justify-between gap-2">
		<strong class="font-medium text-sc-ink">{labels[gate.status] ?? 'Check status'}</strong>
		<button type="button" class="text-[11px] underline underline-offset-2" disabled={refreshing} on:click={refresh}>{refreshing ? 'Checking…' : 'Refresh checks'}</button>
	</div>
	{#if gate.gate_reason}<p>{gate.gate_reason}</p>{/if}
	{#if action && action.key !== 'promote'}
		<p class="font-medium text-sc-ink">{action.label}</p>
	{/if}
	{#if affected.length}
		<p>Affected tests · {[...new Set(affected)].map((step) => step.replaceAll('_', ' ')).join(', ')}</p>
	{/if}
	{#if data && data.verdict !== 'ready'}
		<div class="grid gap-1 rounded-md border border-sc-line bg-sc-panel2 px-3 py-2" data-testid="gate-data-readiness">
			<div class="font-medium text-sc-ink">{data.summary}</div>
			{#each data.requirements as item}
				<p>{item.stream || item.key} · {item.detail || item.status}{item.fix?.label ? ` · ${item.fix.label}` : ''}</p>
			{/each}
		</div>
	{/if}
	<div class="flex flex-wrap gap-x-3 gap-y-1 underline underline-offset-2 empty:hidden">
		{#if gate.pending_approval}
			<a href="/agents?decision={gate.pending_approval.id}#decisions">Review approval #{gate.pending_approval.id}</a>
		{:else if action?.key === 'fix_data'}
			<a href="/data">Check market data</a>
		{:else if action?.key === 'new_candidate'}
			<a href="/strategy-creator">Create a strategy</a>
		{:else if action?.key === 'retry'}
			<a href="/diagnostics">Open Diagnostics</a>
		{:else if action?.key === 'review_slot'}
			<a href="/pipeline">Review the queue</a>
		{:else if action?.key === 'reconcile_trades'}
			<a href={gate.stage === 'paper' ? '/paper-trades' : '/live-trades'}>Review trades</a>
		{:else if tab}
			<button type="button" on:click={() => navigate(tab[1], tab[2])}>{tab[0]}</button>
		{/if}
	</div>
	<GateMeasurements comparisons={gate.comparisons ?? []} />
	{#if gate.blockers.length > 1}
		<details>
			<summary class="cursor-pointer text-sc-ink2">{gate.blockers.length} recorded checks</summary>
			<ul class="mt-1 grid list-disc gap-1 pl-4">
				{#each gate.blockers as item}
					<li>{item.reason}{item.action?.label ? ` · ${item.action.label}` : ''}</li>
				{/each}
			</ul>
		</details>
	{/if}
</div>
