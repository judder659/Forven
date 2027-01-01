<script lang="ts">
	import { goto } from '$app/navigation';
	import { page } from '$app/stores';
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import BrainOverviewTab from '$lib/components/brain/BrainOverviewTab.svelte';
	import BrainMemoryTab from '$lib/components/brain/BrainMemoryTab.svelte';
	import BrainDecisionsTab from '$lib/components/brain/BrainDecisionsTab.svelte';

	const tabs = [
		{ id: 'overview', label: 'Overview', icon: 'overview' },
		{ id: 'decisions', label: 'Decisions', icon: 'schedules' },
		{ id: 'memory', label: 'Working Notes', icon: 'brief' },
	] as const;

	$: activeTab = tabs.find(t => t.id === $page.url.searchParams.get('tab'))?.id ?? 'overview';

	function setTab(tab: typeof activeTab) {
		if (activeTab === tab) return;
		const url = new URL($page.url);
		url.searchParams.set('tab', tab);
		url.searchParams.delete('d_id');
		void goto(url.pathname + url.search, { keepFocus: true, noScroll: true });
	}

	function move(event: KeyboardEvent, index: number) {
		const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
			: event.key === 'ArrowRight' ? (index + 1) % tabs.length
			: event.key === 'ArrowLeft' ? (index + tabs.length - 1) % tabs.length : null;
		if (next === null) return;
		event.preventDefault();
		document.getElementById('brain-' + tabs[next].id)?.focus();
	}
</script>

<svelte:head><title>Brain · Forven</title></svelte:head>

<div class="brain-shell" data-testid="brain-page">
	<header>
		<h1>Brain</h1>
		<a href="/agents?tab=missions"><AgentIcon name="missions" />Missions</a>
		<a href="/agents?agent=brain" title="Open Brain profile" aria-label="Open Brain profile">
			<AgentIcon name="setup" /><span>Agent profile</span>
		</a>
	</header>
	<div class="tabs" role="tablist" aria-label="Brain sections">
		{#each tabs as tab, i}
			<button
				type="button" role="tab" aria-selected={activeTab === tab.id}
				id={'brain-' + tab.id} aria-controls="brain-content" tabindex={activeTab === tab.id ? 0 : -1}
				on:keydown={e => move(e, i)} on:click={() => setTab(tab.id)}
			>
				<span><AgentIcon name={tab.icon} /></span>{tab.label}
			</button>
		{/each}
	</div>
	<div role="tabpanel" id="brain-content" aria-labelledby={'brain-' + activeTab}>
		{#if activeTab === 'overview'}
			<BrainOverviewTab />
		{:else if activeTab === 'decisions'}
			<BrainDecisionsTab />
		{:else}
			<BrainMemoryTab />
		{/if}
	</div>
</div>

<style>
	.brain-shell {
		max-width: 1440px; margin: auto; padding: clamp(12px,1.65vw,26px) clamp(12px,1.65vw,26px) 40px;
		color: #e9f1fe; font-variant-numeric: tabular-nums; font-size: 14px; overflow-wrap: anywhere;
	}
	header, a, .tabs, button { display: flex; align-items: center; gap: 8px; }
	h1 { margin: 0 auto 0 0; font-weight: 600; font-size: 24px; letter-spacing: -.65px; }
	a { color: #b9cce4; font-size: 13px; border: 1px solid #29364a; padding: 7px 11px; background: #111a28; border-radius: 9px; }
	a:hover { background: #20314a; color: white; }
	.tabs { margin: 13px 0 18px; gap: clamp(14px, 2vw, 30px); border-bottom: 1px solid #253146; }
	button { font-weight: 500; color: #a4b5cc; border-bottom: 2px solid transparent; padding: 10px 0 12px; }
	button:hover { color: white; }
	button[aria-selected=true] { border-color: #8dbfff; color: #8dbfff; }
	@media (max-width: 480px) {
		span { display: none; }
		.tabs { justify-content: space-between; margin: 8px 0 12px; gap: 5px; font-size: 13px; }
		a { padding: 8px; }
	}
</style>
