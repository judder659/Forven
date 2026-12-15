<script lang="ts">
	import type { DeflatedSharpePolicy } from '$lib/api/lifecycle';
	import { backtestConfidence } from '$lib/utils/strategyContainer/confidence';
	import { isNum } from '$lib/utils/strategyContainer/format';

	export let dsr: number | null = null;
	export let trials: number | null = null;
	export let policy: DeflatedSharpePolicy | null | undefined = undefined;
	export let frozen = false;

	$: confidence = backtestConfidence(dsr, policy);
	$: tone = confidence.below ? 'bg-[#e7b24a]' : confidence.verdict === 'PASS' ? 'bg-[#3cc48f]' : 'bg-sc-ink2';
</script>

<div class="grid gap-3" data-testid="deflated-sharpe-card">
	<div class="grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-2.5">
		<span class="text-[12px] text-sc-ink2">{frozen ? 'Backtest score at promotion' : 'Backtest score'}</span>
		<span class="text-[20px] font-medium font-plex-mono tabular-nums text-sc-ink">{confidence.display}</span>
		<div class="relative col-span-2 mt-1.5 h-2 rounded-full bg-sc-line2">
			<i class={`absolute inset-y-0 left-0 rounded-full ${tone}`} style={`width:${isNum(dsr) ? Math.max(0, Math.min(1, dsr)) * 100 : 0}%`}></i>
			{#if confidence.minimum != null}
				<b class="absolute -inset-y-1 w-0.5 bg-sc-ink" style={`left:calc(${confidence.minimum * 100}% - 1px)`}></b>
			{/if}
		</div>
		<span class="col-span-2 mt-2 text-xs text-sc-ink2">{confidence.rule}</span>
	</div>
	<p class="m-0 text-[12px] leading-relaxed text-sc-ink3">
		{#if !isNum(dsr)}
			No verified backtest score is available.
		{:else if isNum(trials)}
			The calculation accounts for {trials.toLocaleString('en-US')} trials.
		{/if}
		{#if policy?.probation}Probation checks the score again using the confirmation backtest and matched paper trades.{/if}
	</p>
</div>
