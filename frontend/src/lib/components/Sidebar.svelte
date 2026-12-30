<script lang="ts">
	import { onMount } from 'svelte';
	import { page } from '$app/stores';
	import { exposure } from '$lib/stores/exposure';
	import { pilot } from '$lib/stores/pilot';
	import { paperMonitoring } from '$lib/utils/monitoringScope';
	import { markNavSeen, navBadges, navIndicators } from '$lib/stores/navMetrics';
	import NavBadge from '$lib/components/NavBadge.svelte';

	export let onNavigate: (() => void) | undefined = undefined;
	export let connectionStatus = 'checking';

	interface Destination {
		label: string;
		href: string;
		hint: string;
		icon?: string;
	}

	const settings: Destination = { label: 'Settings', href: '/settings', hint: 'Configure the workspace, accounts and notifications', icon: 'M4 6h7m4 0h5M4 12h2m4 0h10M4 18h10m4 0h2M15 6a2 2 0 1 1-4 0 2 2 0 0 1 4 0M10 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0M18 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0' };
	const sections: {title: string; links: Destination[]}[] = [
		{ title: '', links: [
			{ label: 'Dashboard', href: '/', hint: 'Overview of positions, performance and alerts', icon: 'M3 3h7v9H3zM14 3h7v5h-7zM3 16h7v5H3zM14 12h7v9h-7z' },
		]},
		{ title: 'Research', links: [
			{ label: 'Data', href: '/data', hint: 'Check market data health and freshness', icon: 'M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0' },
			{ label: 'Strategy Creator', href: '/strategy-creator', hint: 'Build rules or write Python', icon: 'm8 6-6 6 6 6m8-12 6 6-6 6M14 3l-4 18' },
			{ label: 'Manual Backtest', href: '/backtest/new', hint: 'Test a strategy on historical data', icon: 'M4 4v16h17M8 15l4-5 3 2 6-8' },
			{ label: 'Backtest history', href: '/lab/backtests', hint: 'Find previous runs and results', icon: 'M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v5l3 2' },
			{ label: 'The Forge', href: '/lab', hint: 'Track strategies through the research pipeline', icon: 'M3 5h18v4l-6 4v3l3 3v1H6v-1l3-3v-3L3 9zM3 9h18' },
		]},
		{ title: 'Trading', links: [
			{ label: 'Paper Trades', href: '/paper-trades', hint: 'Monitor simulated positions', icon: 'M5 3h10l4 4v14H5zM14 3v5h5M9 12h6M9 16h4' },
			{ label: 'Live Trades', href: '/live-trades', hint: 'Review exchange positions and orders', icon: 'M2 12h5l3-9 4 18 3-9h5' },
			{ label: 'All Trades', href: '/all-trades', hint: 'Search trade history across accounts', icon: 'M3 4h18v16H3zM3 9h18M3 14h18M9 9v11' },
			{ label: 'PnL Calendar', href: '/pnl-calendar', hint: 'See realized daily P&L on a monthly calendar', icon: 'M3 6h18v15H3zM3 11h18M8 3v6M16 3v6' },
			{ label: 'Risk', href: '/risk', hint: 'Check limits, exposure and the kill switch', icon: 'm12 2 8 3v6q0 7-8 11-8-4-8-11V5zM8 12l3 3 5-6' },
			{ label: 'Propr', href: '/propr', hint: 'Manage linked accounts', icon: 'M3 7h18v13H3zM8 7V4h8v3M3 12h18' },
		]},
		{ title: 'Automation', links: [
			{ label: 'Bot Factory', href: '/bot-factory', hint: 'Build and monitor trading bots', icon: 'M5 7h14q2 0 2 2v9q0 2-2 2H5q-2 0-2-2V9q0-2 2-2M12 7V3m-2 0h4M8 12v3m8-3v3' },
			{ label: 'Agents', href: '/agents', hint: 'Manage AI workers, tasks and approvals', icon: 'M12 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M2 20v-1a6 5 0 0 1 12 0v1m2-16a4 4 0 0 1 0 8m1 3q5 0 5 5' },
			{ label: 'Brain', href: '/brain', hint: 'Understand autonomous decisions and memory', icon: 'M12 5C10 1 5 3 5 7 1 9 2 15 5 16c0 6 7 6 7 2V5c2-4 7-2 7 2 4 2 3 8 0 9 0 6-7 6-7 2M5 7q4 0 4 4m10 5q-4 0-4-4' },
		]},
		{ title: 'System', links: [
			{ label: 'Operations', href: '/pipeline?tab=pipeline', hint: 'Inspect background processes and code review', icon: 'M3 4h6v6H3zM15 14h6v6h-6zM9 7h9v7M6 10v7h9' },
			{ label: 'Diagnostics', href: '/diagnostics', hint: 'Check system health and recover interrupted runs', icon: 'M3 18a10 10 0 1 1 18 0zM12 14l5-6M6 11l1 1m5-6v2' },
			{ label: 'Integrations', href: '/integrations', hint: 'Connect AI clients and MCP servers', icon: 'M8 3v5m8-5v5M5 8h14v3a7 7 0 0 1-14 0zM12 18v4' },
		]},
		{ title: '', links: [settings] },
	];
	// Secondary destinations stay searchable without permanent sidebar rows.
	const shortcuts: Destination[] = [
		{ label: 'Try an example', href: '/backtest/new?example=1', hint: 'Start a simulated backtest' },
		{ label: 'Data presets', href: '/data/setup', hint: 'Choose markets for initial setup' },
		{ label: 'Storage', href: '/data/storage', hint: 'Review disk usage and retention' },
		{ label: 'Data log', href: '/data/log', hint: 'Inspect collection events' },
		{ label: 'Agent toolsets', href: '/agents/toolsets', hint: 'See what tools agents can use' },
		{ label: 'Working notes', href: '/brain?tab=memory', hint: 'Read short-term memory' },
		{ label: 'Decision history', href: '/brain?tab=decisions', hint: 'Review past Brain actions' },
		{ label: 'New bot', href: '/bot-factory/editor', hint: 'Create a trading bot' },
		{ label: 'Bot Arena', href: '/bot-factory/arena', hint: 'Compare replays' },
		{ label: 'Get data', href: '/data/get', hint: 'Download market history' },
		{ label: 'Import file', href: '/data/import', hint: 'Add local data from a CSV' },
		{ label: 'Data catalog', href: '/data/catalog', hint: 'Browse saved markets and timeframes' },
		{ label: 'Data coverage', href: '/data/coverage', hint: 'Find gaps in historical data' },
		{ label: 'Data jobs', href: '/data/jobs', hint: 'Track downloads and imports' },
		{ label: 'Approvals', href: '/agents#decisions', hint: 'Review pending decisions' },
		{ label: 'Agent runs', href: '/agents?tab=tasks', hint: 'Find tasks and failures' },
		{ label: 'Research missions', href: '/agents?tab=missions', hint: 'Compare a rule with a control on paper' },
		{ label: 'Discoveries', href: '/agents?tab=discoveries', hint: 'Search saved research comparisons and evidence' },
		{ label: 'Schedules', href: '/agents?tab=schedules', hint: 'Review scheduled jobs' },
		{ label: 'AI providers', href: '/agents?tab=providers', hint: 'Manage model connections' },
		{ label: 'Code Review', href: '/pipeline?tab=code-review', hint: 'Read agent suggestions' },
		{ label: 'MCP servers', href: '/integrations/mcp', hint: 'Manage external tools' },
	];

	let comfortable = false;
	let proprEnabled = false;
	let query = '';
	let search: HTMLInputElement;
	let navigation: HTMLElement;
	function setDensity(enabled: boolean) {
		comfortable = enabled;
		document.documentElement.classList.toggle('comfortable', enabled);
		try { localStorage.setItem('forven.density', enabled ? 'comfortable' : 'compact'); } catch { /* optional */ }
	}
	onMount(async () => {
		try { setDensity(localStorage.getItem('forven.density') === 'comfortable'); } catch { /* optional */ }
		try {
			const { getProprEnabled } = await import('$lib/api/propr');
			proprEnabled = await getProprEnabled();
		} catch {
			proprEnabled = false;
		}
	});

	$: paper = paperMonitoring($page.url, $exposure.paperOnly && ($pilot.mode === 'slots' || $pilot.mode === 'compare'));
	$: groups = sections.map(group => ({
		...group, links: group.links.filter(link => proprEnabled || link.href !== '/propr'),
	}));
	$: destinations = groups.flatMap(group => group.links);
	$: active = destinations.filter(({ href }) => {
		const path = href.split('?')[0];
		const current = $page.url.pathname;
		return current === path || current.startsWith(path + '/') || (path === '/agents' && current.startsWith('/tasks/'));
	}).sort((a, b) => b.href.length - a.href.length)[0];
	$: if (active && $navIndicators) markNavSeen(active.href);
	$: term = query.trim().toLowerCase();
	$: matches = [...destinations, ...shortcuts].filter(link =>
		(link.label + ' ' + link.hint).toLowerCase().includes(term)
	).sort((a, b) => Number(b.label.toLowerCase().startsWith(term)) - Number(a.label.toLowerCase().startsWith(term)));
	$: visible = term ? [{ title: 'Results', links: matches }] : groups;

	function onSearchKey(event: KeyboardEvent) {
		if (event.key === 'Escape' && query) {
			event.preventDefault();
			query = '';
		} else if (event.key === 'Enter' && term && !event.isComposing) {
			navigation.querySelector('a')?.click();
		}
	}
</script>

{#snippet navLinks(links: Destination[])}
	{#each links as link (link.href)}
		{@const current = active?.href === link.href}
		{@const scoped = paper && (link.href === '/risk' || link.href === '/pnl-calendar')}
		<a href={scoped ? link.href + '?scope=paper' : link.href} on:click={() => { markNavSeen(link.href); query = ''; onNavigate?.(); }}
			data-sveltekit-preload-data="hover" aria-label={link.label} aria-current={current ? 'page' : undefined}
			title={link.hint} class="flex min-h-[42px] lg:min-h-[37px] items-center gap-2.5 rounded-md px-3 py-1 text-sm font-medium transition-colors {current ? 'bg-sc-accent/15 text-sc-accent' : 'text-sc-ink2 hover:bg-sc-raise hover:text-sc-ink'}">
			{#if !term && link.icon}
				<svg class="h-4 w-4 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true"><path d={link.icon}/></svg>
			{/if}
			<span class="min-w-0 flex-1">{link.label}
				{#if term}<span class="block text-xs font-normal text-sc-ink3">{link.hint}</span>{/if}
			</span>
			<NavBadge badge={$navBadges[link.href]} />
		</a>
	{/each}
{/snippet}

<aside class="flex h-full min-h-0 w-[218px] shrink-0 flex-col border-r border-sc-line bg-sc-panel">
	<div class="flex items-center gap-2.5 px-5 py-5">
		<svg class="h-6 w-6 text-sc-accent" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
			<path d="M2 2h21l-3 5H2zm0 8h15l-3 5H2zm0 8h9l-3 5H2z"/>
		</svg>
		<span class="text-xl font-semibold tracking-tight">Forven</span>
		<span class="ml-auto h-2 w-2 rounded-full {connectionStatus === 'connected' ? 'bg-emerald-400' : connectionStatus === 'checking' ? 'bg-amber-400' : 'bg-red-400'}" title={`Backend ${connectionStatus}`}></span>
	</div>
	<div class="relative mx-3 mb-4">
		<svg class="absolute left-2.5 top-2.5 h-4 w-4 text-sc-ink3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>
		<input type="search" aria-label="Find a page or task" placeholder="Find a page or task" bind:this={search} bind:value={query}
			on:keydown={onSearchKey} class="terminal-input pl-8" />
	</div>
	<nav bind:this={navigation} aria-label="Primary navigation" class="min-h-0 flex-1 overflow-y-auto px-2 pb-2">
		{#each visible as group}
			{#if group.title === 'Automation' || group.title === 'System'}
				<details class="group mt-1" open={group.links.includes(active)}>
					<summary class="flex cursor-pointer list-none items-center gap-2.5 rounded-md px-3 py-2.5 text-sm font-medium text-sc-ink2 hover:bg-sc-raise">
						<svg class="h-4 w-4 transition-transform group-open:rotate-90" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>
						<span class="flex-1">{group.title}</span>
						{#if group.title === 'Automation'}
							<span class="group-open:hidden"><NavBadge badge={$navBadges['/agents']} /></span>
						{/if}
					</summary>
					<div class="ml-3 border-l border-sc-line pl-1">{@render navLinks(group.links)}</div>
				</details>
			{:else}
				{#if group.title}
					<div class="px-3 pb-1 pt-5 text-xs font-medium text-sc-ink3">{group.title}</div>
				{/if}
				{@render navLinks(group.links)}
				{#if group.title === 'Trading'}<hr class="mx-3 mb-2 mt-4 border-sc-line" />{/if}
			{/if}
		{/each}
		{#if term && !matches.length}
			<p role="status" class="px-3 text-sm text-sc-ink2">No pages found.</p>
			<button type="button" class="px-3 py-2 text-sc-accent" on:click={() => { query = ''; search.focus(); }}>Clear search</button>
		{/if}
	</nav>
	<div class="flex items-center justify-between gap-1 border-t border-sc-line px-3 py-2.5 text-xs text-sc-ink2">
		<label class="flex items-center gap-2" title="Increase text size and table spacing">
			<input type="checkbox" class="accent-sc-accent" checked={comfortable} on:change={(e) => setDensity(e.currentTarget.checked)} />
			Comfortable spacing
		</label>
		<a href="https://github.com/judder659/Forven" target="_blank" rel="noopener noreferrer"
			class="text-sc-ink3 hover:text-sc-ink" title="Forven source code (AGPL-3.0)">Source ↗</a>
	</div>
</aside>
