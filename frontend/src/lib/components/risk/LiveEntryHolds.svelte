<script lang="ts">
	import type { NettingStatus } from '$lib/api/liveNetting';

	let { report }: { report: NettingStatus['entry_holds'] } = $props();
	const held = $derived(report?.strategies ?? []);
	const changed = $derived(held.filter((item) => item.engine_changed).length);
	const stamp = $derived(report?.scanned_at.slice(0, 16).replace('T', ' '));
</script>

{#if report && held.length}
	<div class="rounded border border-amber-800 px-3 py-2 text-[12px] leading-relaxed text-sc-ink2" data-testid="live-entry-holds">
		<p class="font-medium text-amber-300">
			{held.length} of {report.cohort_size} strategies restricted to managing existing positions
		</p>
		<p>
			{#if report.stale}This scan is over 20 minutes old. {/if}Scanner record from {stamp} UTC.
			{#if changed}{changed} {changed === 1 ? 'needs' : 'need'} revalidation after an engine change.{/if}
			Free slots cannot clear these restrictions.
		</p>
		<details>
			<summary class="cursor-pointer text-sc-ink">Review affected strategies</summary>
			<p>Check open positions first. On each strategy page, review Execution check below Probation.</p>
			<ul class="mt-1 grid max-h-48 gap-0.5 overflow-y-auto">
				{#each held as item (item.strategy_id)}
					<li>
						<a class="break-all underline hover:text-sc-ink" href={`/lab/strategy/${encodeURIComponent(item.strategy_id)}#probation`}>{item.strategy_id}</a>
						{item.has_position ? ' · Open position' : ''} · {item.engine_changed ? 'Engine change' : 'Review entry restriction'}
					</li>
				{/each}
			</ul>
		</details>
	</div>
{/if}
