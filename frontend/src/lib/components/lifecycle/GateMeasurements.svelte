<script lang="ts">
	import type { PipelineComparison } from '$lib/api/lifecycle';

	export let comparisons: PipelineComparison[] = [];
	const operators = { gte: '≥', gt: '>', lte: '≤', lt: '<' };

	function value(n: number | null, unit: string): string {
		if (n == null || !Number.isFinite(n)) return 'Unmeasured';
		const suffix = unit && unit !== '%' && unit !== '×' ? ` ${unit}` : unit;
		return Number(n.toPrecision(7)).toLocaleString('en-US', { maximumSignificantDigits: 7 }) + suffix;
	}
</script>

{#if comparisons.length}
	<div class="grid min-w-0 gap-1.5 text-[11px]" data-testid="gate-measurements">
		<div class="font-medium text-sc-ink2">Measured against the gate</div>
		{#each comparisons as item}
			<div class="flex min-w-0 flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5 border-t border-sc-line pt-1.5">
				<span class="text-sc-ink2">{item.label}</span>
				<span class="tabular-nums text-sc-ink" title={item.current == null ? undefined : String(item.current)}>
					{item.approximate ? '≈ ' : ''}{item.unbounded ? '∞' : value(item.current, item.unit)}
					<span class="text-sc-ink3"> / {operators[item.direction]} {value(item.threshold, item.unit)}</span>
				</span>
				{#if item.advisory}
					<span class="text-sc-ink3">Advisory</span>
				{:else if item.passed != null}
					<span class={item.passed ? 'text-emerald-400' : 'font-medium text-amber-400'}>
						{item.passed ? 'Met' : 'Unmet'}
					</span>
				{/if}
			</div>
		{/each}
	</div>
{/if}
