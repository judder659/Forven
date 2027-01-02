<script lang="ts">
	import { stamp } from '$lib/components/portfolio/display';
	import { riskLink, type Scope, type RiskEvent } from './overview';
	import RiskIcon from './RiskIcon.svelte';

	export let events: RiskEvent[];
	export let scope: Scope;
	export let compact: boolean;
	export let stale: boolean;
</script>

<section class="min-w-0 rounded-xl border border-sc-line bg-sc-panel p-[var(--space)]" aria-label="Guardrail activity">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<h2 class="text-[15px] font-semibold tracking-tight text-sc-ink">
			{compact ? 'Recent guardrail activity' : scope === 'paper' ? 'Paper guardrail activity' : 'Live guardrail activity'}
		</h2>
		{#if compact}
			<a href={riskLink(scope, 'safeguards')} class="inline-flex min-h-8 items-center gap-1.5 text-xs font-medium text-sc-accent hover:underline">
				Rules &amp; filters <RiskIcon name="arrow" size={14} />
			</a>
		{/if}
	</div>
	{#if stale}
		<p class="mt-3 text-sm text-amber-300">Current activity is unavailable.</p>
	{:else if events.length}
		<div class="mt-2 divide-y divide-sc-line">
			{#each compact ? events.slice(0, 4) : events as event}
				{@const url = event.target ? riskLink(scope, 'safeguards') + '#' + event.target : compact ? riskLink(scope, 'activity') : undefined}
				<svelte:element this={url ? 'a' : 'div'} href={url} class="flex min-w-0 items-start gap-3 py-2.5 last:pb-0 transition-colors {url ? 'rounded-md px-1.5 -mx-1.5 hover:bg-sc-hover' : ''}">
					<span class="mt-0.5 grid size-7 shrink-0 place-items-center rounded-lg {event.kind === 'check' ? 'bg-emerald-400/10 text-emerald-300' : event.kind === 'halt' ? 'bg-red-400/15 text-red-300' : event.kind === 'warning' ? 'bg-amber-400/12 text-amber-300' : event.kind === 'eye' ? 'bg-sc-accent/12 text-sc-accent' : 'bg-sc-accent/10 text-sc-accent'}">
						<RiskIcon name={event.kind} size={15} />
					</span>
					<div class="min-w-0 flex-1 [overflow-wrap:anywhere]">
						<p class="text-[13px] font-medium text-sc-ink">{event.name}</p>
						<p class="mt-0.5 text-xs text-sc-ink3">{event.description}</p>
					</div>
					<time class="max-w-28 shrink-0 text-right text-[11px] text-sc-ink3">{stamp(event.time)}</time>
					{#if url}<span class="mt-0.5 hidden shrink-0 text-sc-ink3 sm:block"><RiskIcon name="right" size={13} /></span>{/if}
				</svelte:element>
			{/each}
		</div>
	{:else}
		<p class="mt-3 text-xs text-sc-ink3">No recent guardrail checks or blocks reported for this view.</p>
	{/if}
</section>
