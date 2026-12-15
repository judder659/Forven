<script lang="ts">
	export let incomplete = false;
	/** Things the operator can act on, most severe first. */
	import type { AttentionItem } from '$lib/utils/liveDashboard';

	export let items: AttentionItem[] = [];

	$: urgent = items.filter(item => item.severity === 'critical');
	$: routine = items.filter(item => item.severity !== 'critical');
	$: blocked = routine.filter(item => item.id.startsWith('blocked-')).length;
	const ICON: Record<AttentionItem['severity'], string> = { critical: '■', warning: '▲', info: '●' };
	const TONE: Record<AttentionItem['severity'], string> = {
		critical: 'text-red-400',
		warning: 'text-amber-300',
		info: 'text-sc-ink2',
	};
</script>

{#snippet entries(list: AttentionItem[])}
	<ul class="max-h-60 divide-y divide-sc-line overflow-y-auto">
		{#each list as item (item.id)}
			<li>
				<svelte:element
					this={item.href ? 'a' : 'div'}
					href={item.href}
					class="flex gap-2 px-3 py-2 text-[13px] {item.href ? 'hover:bg-sc-panel2' : ''}"
				>
					<span class="mt-px shrink-0 {TONE[item.severity]}" aria-label={item.severity}>{ICON[item.severity]}</span>
					<span class="min-w-0">
						<span class="text-sc-ink">{item.title}</span>
						{#if item.detail}
							<span class="block break-words text-xs text-sc-ink3" title={item.detail}>{item.detail}</span>
						{/if}
					</span>
				</svelte:element>
			</li>
		{/each}
	</ul>
{/snippet}

<div data-testid="attention-panel">
	{#if urgent.length}
		<div role="alert" class="mb-3 rounded-lg border border-red-900 bg-red-500/5">
			<h2 class="px-3 pt-2 text-sm font-semibold text-red-300">Critical alerts ({urgent.length})</h2>
			{@render entries(urgent)}
		</div>
	{/if}
	{#if routine.length}
		<details class="rounded-lg border border-sc-line bg-sc-panel">
			<summary class="cursor-pointer px-4 py-3 text-sm font-medium text-sc-ink">
				<span class="ml-1 text-amber-200">Needs attention ({routine.length})</span>
				{#if blocked}
					<span class="ml-2 font-normal text-sc-ink2">{blocked} {blocked === 1 ? 'strategy has' : 'strategies have'} blocked entries</span>
				{/if}
			</summary>
			{@render entries(routine)}
		</details>
	{/if}
	{#if incomplete}<p class="text-sm text-sc-ink2">Some checks are unavailable.</p>{/if}
</div>
