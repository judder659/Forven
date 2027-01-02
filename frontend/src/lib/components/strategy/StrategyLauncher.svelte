<script lang="ts">
	// One place to start from: a blank canvas, a template, a saved strategy
	// (with its library actions), or a strategy already in the system.
	import { createEventDispatcher, onMount, tick } from 'svelte';
	import type { LibraryStrategy, Strategy } from '$lib/api';
	import type { StrategyTemplate } from './templates';

	export let library: LibraryStrategy[] = [];
	export let libraryLoading = false;
	export let templates: StrategyTemplate[] = [];
	export let prebuilt: Strategy[] = [];
	export let appStrategies: Strategy[] = [];
	export let includeAppGenerated = false;
	export let appLoading = false;
	export let currentLibraryId: string | null = null;
	export let forging = false;

	type Tab = 'library' | 'templates' | 'prebuilt' | 'app';
	export let tab: Tab = 'library';

	const dispatch = createEventDispatcher<{
		close: void;
		blank: void;
		template: string;
		openEntry: LibraryStrategy;
		duplicate: { entry: LibraryStrategy; event: Event };
		remove: { entry: LibraryStrategy; event: Event };
		forge: { entry: LibraryStrategy; event: Event };
		system: { source: 'pre' | 'app'; id: string };
		toggleApp: void;
		import: void;
	}>();

	let search = '';
	let searchInput: HTMLInputElement | undefined;
	onMount(async () => {
		await tick();
		searchInput?.focus();
	});

	$: q = search.trim().toLowerCase();
	const hit = (query: string, ...parts: Array<string | null | undefined>) => !query || parts.some((part) => (part ?? '').toLowerCase().includes(query));
	$: libraryShown = library.filter((entry) => hit(q, entry.name, entry.description, entry.symbol, entry.status, entry.kind));
	$: templatesShown = templates.filter((t) => hit(q, t.name, t.category, t.description, t.symbol));
	$: prebuiltShown = prebuilt.filter((s) => hit(q, s.name, s.description, s.api_name));
	$: appShown = appStrategies.filter((s) => hit(q, s.name, s.description, s.api_name));

	$: tabs = [
		{ key: 'library' as Tab, label: `My Strategies (${library.length})` },
		{ key: 'templates' as Tab, label: `Templates (${templates.length})` },
		{ key: 'prebuilt' as Tab, label: `Prebuilt (${prebuilt.length})` },
		{ key: 'app' as Tab, label: 'App-generated' },
	];

	function onKey(event: KeyboardEvent) {
		if (event.key === 'Escape') dispatch('close');
	}
</script>

<svelte:window on:keydown={onKey} />

<div class="fixed inset-0 z-50 flex items-start justify-center bg-sc-bg/70 px-4 pt-[8vh]" role="presentation"
	on:pointerdown={(e) => { if (e.target === e.currentTarget) dispatch('close'); }}>
	<div role="dialog" aria-modal="true" aria-label="Open a strategy"
		class="launcher shadow-2xl shadow-black">
		<div class="toolbar">
			<input type="search" bind:this={searchInput} bind:value={search} placeholder="Search strategies, templates, markets…" aria-label="search strategies"
				class="rounded-md min-w-0 flex-1 border border-sc-line2 bg-sc-bg px-2 py-1.5 text-[14px] text-sc-ink outline-none focus:border-sc-ink" />
			<button type="button" on:click={() => dispatch('blank')} class="terminal-button text-[13px]">✦ Blank canvas</button>
			<button type="button" data-testid="creator-import-strategy" on:click={() => dispatch('import')}
				title="Import a strategy export as a new quick_screen container" class="terminal-button text-[13px]">Import…</button>
			<button type="button" on:click={() => dispatch('close')} aria-label="Close" class="px-2 text-sc-ink3 hover:text-sc-ink">✕</button>
		</div>
		<div class="body">
			<nav aria-label="sources">
				{#each tabs as t}
					<button type="button" on:click={() => (tab = t.key)} aria-pressed={tab === t.key}
						class="source">{t.label}</button>
				{/each}
			</nav>
			<div class="min-h-0 min-w-0 flex-1 overflow-y-auto p-4">
				{#if tab === 'library'}
					{#if libraryLoading && !library.length}
						<div class="font-plex-cond text-[12px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Loading…</div>
					{:else if !libraryShown.length}
						<div class="border border-dashed border-sc-line2 p-6 text-center text-[13px] text-sc-ink3">
							{library.length ? `Nothing matches “${search}”.` : 'No saved strategies yet. Build one and save it to your library.'}
						</div>
					{:else}
						<div class="space-y-2">
							{#each libraryShown as entry (entry.id)}
								<div class="rounded-xl border bg-[#141f2e] p-3.5 transition-colors hover:border-sc-line2 {currentLibraryId === entry.id ? 'border-sc-ink' : 'border-sc-line'}">
									<button type="button" on:click={() => dispatch('openEntry', entry)} class="block w-full text-left">
										<div class="flex items-center justify-between gap-2">
											<span class="truncate text-[14px] text-sc-ink">{entry.name}</span>
											<span class="shrink-0 border border-sc-line2 px-1.5 py-0.5 font-plex-cond text-[12px] font-medium uppercase tracking-[0.08em] text-sc-ink2">{entry.status}</span>
										</div>
										<div class="mt-0.5 truncate text-[12px] text-sc-ink3">
											{entry.kind === 'code' ? 'python' : 'rules'} · {entry.symbol} {entry.timeframe} · v{entry.version}{entry.description ? ` · ${entry.description}` : ''}
										</div>
									</button>
									<div class="mt-2 flex flex-wrap items-center gap-3 text-[12px]">
										<button type="button" class="text-sc-ink" data-testid={`library-open-${entry.id}`} on:click={() => dispatch('openEntry', entry)}>Open</button>
										<button type="button" class="text-sc-ink3 hover:text-sc-ink" on:click={(event) => dispatch('duplicate', { entry, event })}>Duplicate</button>
										{#if entry.forge_strategy_id}
											<a class="text-emerald-400 hover:text-sc-ink" href={`/lab/strategy/${encodeURIComponent(entry.forge_strategy_id)}`}>In Forge →</a>
										{:else}
											<button type="button" class="text-sc-ink2 hover:text-sc-ink disabled:opacity-40" disabled={forging}
												on:click={(event) => dispatch('forge', { entry, event })}>→ Forge</button>
										{/if}
										<button type="button" class="ml-auto text-sc-ink3 hover:text-red-400" on:click={(event) => dispatch('remove', { entry, event })}>Delete</button>
									</div>
								</div>
							{/each}
						</div>
					{/if}
				{:else if tab === 'templates'}
					<div class="grid gap-2 sm:grid-cols-2">
						{#each templatesShown as t (t.id)}
							<button type="button" on:click={() => dispatch('template', t.id)}
								class="rounded-xl border border-sc-line bg-[#141f2e] p-3.5 text-left transition-colors hover:border-sc-ink">
								<div class="flex flex-wrap items-baseline justify-between gap-2">
									<span class="text-[14px] text-sc-ink">{t.name}</span>
									<span class="shrink-0 font-plex-cond text-[12px] font-medium uppercase tracking-[0.08em] text-sc-ink3">{t.category}</span>
								</div>
								<div class="mt-1 text-[12px] leading-4 text-sc-ink3">{t.description}</div>
								<div class="mt-1.5 text-[12px] text-sc-ink3">{t.symbol} · {t.timeframe} · {t.trade_mode.replace('_', ' ')}</div>
							</button>
						{:else}
							<p role="status" class="col-span-full py-6 text-center text-[13px] text-sc-ink3">No templates match “{search}”.</p>
						{/each}
					</div>
				{:else if tab === 'prebuilt'}
					<p class="mb-2 text-[12px] text-sc-ink3">Strategies shipped with Forven. Rule-based ones open as an editable copy.</p>
					<div class="divide-y divide-sc-line border border-sc-line">
						{#each prebuiltShown as s (s.api_name || s.name)}
							<button type="button" on:click={() => dispatch('system', { source: 'pre', id: s.api_name || s.name })}
								class="block w-full px-2.5 py-1.5 text-left hover:bg-sc-panel2">
								<div class="text-[13px] text-sc-ink">{s.name}</div>
								{#if s.description}<div class="truncate text-[12px] text-sc-ink3">{s.description}</div>{/if}
							</button>
						{/each}
						{#if !prebuiltShown.length}<div class="px-2.5 py-4 text-center text-[13px] text-sc-ink3">No prebuilt strategies{q ? ' match' : ''}.</div>{/if}
					</div>
				{:else}
					<label class="mb-2 inline-flex items-center gap-1.5 text-[12px] text-sc-ink2">
						<input type="checkbox" checked={includeAppGenerated} on:change={() => dispatch('toggleApp')} class="accent-white" />
						Show strategies the app generated{#if appLoading}…{/if}
					</label>
					{#if includeAppGenerated}
						<div class="divide-y divide-sc-line border border-sc-line">
							{#each appShown as s (s.api_name || s.name)}
								<button type="button" on:click={() => dispatch('system', { source: 'app', id: s.api_name || s.name })}
									class="block w-full px-2.5 py-1.5 text-left hover:bg-sc-panel2">
									<div class="text-[13px] text-sc-ink">{s.name}</div>
									{#if s.description}<div class="truncate text-[12px] text-sc-ink3">{s.description}</div>{/if}
								</button>
							{/each}
							{#if !appShown.length && !appLoading}<div class="px-2.5 py-4 text-center text-[13px] text-sc-ink3">No app-generated strategies{q ? ' match' : ''}.</div>{/if}
						</div>
					{/if}
				{/if}
			</div>
		</div>
	</div>
</div>

<style>
	.launcher {
		display: flex; flex-direction: column; width: min(100%, 920px); height: 80dvh; min-width: 0;
		border-radius: 14px; border: 1px solid #2c3b51; background: #101824; overflow-wrap: anywhere;
	}
	.toolbar { display: flex; align-items: center; gap: 10px; padding: 16px; border-bottom: 1px solid #253146; }
	.body { display: flex; min-height: 0; flex: 1; }
	nav { flex-shrink: 0; width: 190px; border-right: 1px solid #253146; padding: 14px 10px; }
	.source { text-align: left; width: 100%; font-size: 13px; font-weight: 500; padding: 9px 10px; border-radius: 7px; color: #a4b5cc; }
	.source:hover { color: white; }
	.source[aria-pressed=true] { background: #21344d; color: #b3d8ff; }
	@media (max-width: 670px) {
		.toolbar { flex-wrap: wrap; padding: 12px; gap: 6px; }
		.toolbar input { flex-basis: 100%; }
		.toolbar button:last-child { margin-left: auto; }
		.body { flex-direction: column; }
		nav { display: grid; width: 100%; grid-template-columns: repeat(2, minmax(0, 1fr)); border-right: 0; border-bottom: 1px solid #253146; padding: 8px; }
		.source { padding: 6px; font-size: 12px; }
	}
</style>
