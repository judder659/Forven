<script lang="ts">
	import type { AttentionItem } from '$lib/utils/liveDashboard';
	import AgentIcon from '../agents/AgentIcon.svelte';

	export let incomplete = false;
	export let items: AttentionItem[] = [];
	$: urgent = items.filter(item => item.severity === 'critical');
	$: routine = items.filter(item => item.severity !== 'critical');
	$: blocked = routine.filter(item => item.id.startsWith('blocked-')).length;
	$: approvals = routine.find(item => item.id === 'approvals');
	$: summary = [
		approvals?.title,
		blocked ? blocked + (blocked === 1 ? ' strategy has' : ' strategies have') + ' blocked entries' : '',
	].filter(Boolean).join(' · ') || routine[0]?.title;
</script>

{#snippet entries(list: AttentionItem[])}
	<ul>
		{#each list as item (item.id)}
			<li data-severity={item.severity}>
				<svelte:element this={item.href ? 'a' : 'div'} href={item.href} class="entry">
					<i aria-hidden="true"></i>
					<span>
						<strong>{item.title}</strong>
						{#if item.detail}<span class="detail">{item.detail}</span>{/if}
					</span>
					{#if item.href}<AgentIcon name="chevron" size={15} />{/if}
				</svelte:element>
			</li>
		{/each}
	</ul>
{/snippet}

{#if items.length || incomplete}
	<div class="attention" data-testid="attention-panel">
		{#if urgent.length}
			<section role="alert">
				<h2>Critical alerts ({urgent.length})</h2>
				{@render entries(urgent)}
			</section>
		{/if}
		{#if routine.length}
			<details>
				<summary>
					<strong>Needs attention ({routine.length})</strong>
					<span>{summary}</span>
					<AgentIcon name="chevron" size={15} />
				</summary>
				{@render entries(routine)}
			</details>
		{/if}
		{#if incomplete}<p>Some checks are unavailable.</p>{/if}
	</div>
{/if}

<style>
	.attention { display: grid; gap: 8px; font-size: 13px; color: #a4b5cc; grid-template-columns: minmax(0,1fr); }
	details, section { border-radius: 11px; border: 1px solid #253146; background: #101824; }
	section { border-color: #623541; background: #241923; }
	h2 { padding: 10px 14px; color: #ff9da5; font-size: 14px; font-weight: 600; }
	h2, strong { font-weight: 550; }
	summary, .attention :global(.entry) { padding: 10px 14px; display: grid; grid-template-columns: auto minmax(0,1fr) auto; gap: 12px; align-items: center; }
	summary { list-style: none; cursor: pointer; }
	summary::-webkit-details-marker { display: none; }
	summary strong { color: #e4edfc; }
	summary span { text-overflow: ellipsis; white-space: nowrap; overflow: hidden; }
	details[open] summary :global(svg) { transform: rotate(90deg); }
	ul { max-height: 300px; overflow-y: auto; }
	li { border-top: 1px solid #8faed625; }
	li strong { color: #e4edfc; }
	.detail { display: block; margin-top: 3px; }
	i { width: 7px; height: 7px; border-radius: 50%; background: #90b9f7; }
	[data-severity=critical] i { background: #ff9da5; }
	[data-severity=warning] i { background: #efbc77; }
	summary:hover strong, .attention :global(a:hover strong) { color: #8dbfff; }
	@container home (max-width: 550px) {
		summary { grid-template-columns: minmax(0,1fr) auto; gap: 3px; }
		summary span { grid-column: 1; }
		summary :global(svg) { grid-area: 1/2/3/3; }
	}
</style>
