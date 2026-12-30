<script lang="ts">
	import type { ExitReport, StrictOrder } from '$lib/api/portfolio';
	import { label, price, units, utcStamp } from './display';
	import QuoteTimeline from './QuoteTimeline.svelte';

	export let proof: Pick<StrictOrder, 'stop_ack_ms' | 'protection_verified_ms' | 'protection_kind'> | null | undefined;
	export let exits: ExitReport[];
	export let compact = false;
</script>

<div class="mt-2 border-t border-sc-line pt-2 text-xs leading-5 text-sc-ink2">
	{#if proof}
		<p>Bracket stop acknowledged · {utcStamp(proof.stop_ack_ms)}</p>
		<p>First verified resting stop · {utcStamp(proof.protection_verified_ms)}
			{#if proof.protection_kind} · {label(proof.protection_kind)}{/if}
		</p>
		{#if proof.protection_verified_ms}
			<p>Historical observation. Check Exposure for current protection.</p>
		{/if}
	{/if}
	{#if exits.length}
		<h5 class="mt-2 font-semibold text-sc-ink">{compact ? 'Latest exit attempt' : 'Exit attempts'}</h5>
		{#each exits as attempt}
			<div class="my-1 border-l-2 border-sc-line2 pl-2">
				<b class="text-sc-ink">{label(attempt.outcome)}</b> · {units(attempt.requested_units)} units requested
				<p>Exit requested {utcStamp(attempt.exit_requested_ms)}</p>
				<p>Submitted {utcStamp(attempt.submitted_ms)} · Reply {utcStamp(attempt.ack_ms)}</p>
				{#if attempt.outcome === 'carry_or_estimate'}
					<p>Shared carry or estimated price. No individual fill attributed.</p>
				{:else}
					<p>Reported fill {units(attempt.filled_units)} at {price(attempt.fill_price)}</p>
				{/if}
				{#if attempt.quotes}<QuoteTimeline data={attempt.quotes} observed exit />{/if}
			</div>
		{/each}
	{/if}
</div>
