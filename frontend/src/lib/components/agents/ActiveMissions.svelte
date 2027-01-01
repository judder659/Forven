<script lang="ts">
	import { createEventDispatcher, onMount, tick } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
	import { listResearchMissions } from '$lib/api/researchMissions';
	import { createPoller } from '$lib/utils/polling';
	import { accessDenied, readError } from './missions/display';
	import { mainnetRows, missionRow, type MissionRow } from './activeMissions';
	import AgentIcon from './AgentIcon.svelte';
	import MissionSummary from './MissionSummary.svelte';

	export let mainnet: MainnetResearchStatus | null = null;
	export let now = Date.now();

	const dispatch = createEventDispatcher<{
		all: void; open: string; mainnet: void; count: number; capability: boolean;
	}>();

	let missions: MissionRow[] = [];
	let more = false;
	let loading = true;
	let problem = '';
	let selected: MissionRow | null = null;
	let request: Promise<void> | null = null;
	let mounted = false;
	let generation = 0;
	$: local = mainnetRows(mainnet, now);
	$: rows = [...missions.slice(0, 3 - local.length), ...local];
	$: total = missions.length + local.length;
	$: current = selected?.kind === 'mission' ? selected : local.find(item => item.kind === selected?.kind);

	function clearMissions(error: unknown) {
		missions = [];
		more = false;
		problem = readError(error);
		dispatch('count', 0);
		if (accessDenied(error) || (error instanceof ApiError && error.status === 404)) {
			generation++;
			dispatch('capability', false);
			selected = null;
		}
	}

	async function load(): Promise<void> {
		const started = generation;
		try {
			const page = await listResearchMissions('active');
			// A detail read can revoke access before this list read completes.
			if (!mounted || started !== generation) return;
			missions = page.items.filter(m => m.state === 'active').map(missionRow);
			more = !!page.next_cursor;
			problem = '';
			dispatch('capability', page.enabled);
			// Avoid presenting a partial page count as the Missions tab total.
			dispatch('count', more ? 0 : missions.length);
		} catch (error) {
			if (mounted && started === generation) clearMissions(error);
		} finally {
			loading = false;
		}
	}

	export function refresh(): Promise<void> {
		return request ??= load().finally(() => request = null);
	}

	onMount(() => {
		mounted = true;
		const poller = createPoller(refresh, 45_000, false);
		poller.start();
		void refresh();
		return () => { mounted = false; poller.stop(); };
	});

	async function openRecord() {
		const row = selected;
		selected = null;
		// A modal makes the destination inert until the summary has unmounted.
		await tick();
		if (!mounted || !row) return;
		if (row.kind === 'mission') dispatch('open', row.id);
		else dispatch('mainnet');
	}
</script>

<section class="work h-full min-w-0 rounded-[14px] border p-4" aria-label="Active missions">
	<header class="mb-3 flex items-center justify-between gap-2">
		<h2 class="m-0 flex items-center gap-2 text-base font-semibold tracking-[-.02em]">
			Active missions
			{#if !loading && !problem}
				<span class="rounded-md bg-[#839fc522] px-1.5 text-[11px] font-medium leading-[18px]">{total}{more ? '+' : ''}</span>
			{/if}
		</h2>
		<button class="inline-flex items-center gap-1.5 text-xs font-medium text-[#8dbfff] hover:underline" on:click={() => dispatch('all')}>
			View all
			<svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" fill="none"><path d="M4 12h16m-6-6 6 6-6 6" /></svg>
		</button>
	</header>
	{#each rows as row (row.kind + row.id)}
		<button class="mission w-full text-left" style:--tone={row.color} on:click={() => selected = row}>
			<span class="avatar">
				<svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"><path d={row.icon} /></svg>
			</span>
			<span class="min-w-0">
				<strong class="line-clamp-2 font-semibold" title={row.title}>{row.title}</strong>
				<small class="mt-0.5 block text-xs text-[#9bacc4]">{row.subtitle}</small>
			</span>
			<span class="note text-xs text-[#a4b5cd]">{row.note}</span>
			<span class="stage text-xs" class:study={row.kind === 'study'} class:discovery={row.kind === 'discovery'}>
				{row.stage}
				{#if row.progress}
					{@const progress = row.progress}
					<span class="mt-2 flex grow gap-[3px]" title={progress.done + ' of ' + progress.total + ' ' + progress.unit}>
						<span class="sr-only">{progress.done} of {progress.total} {progress.unit}</span>
						{#each Array(progress.total) as _, i}
							<span class="segment h-1 grow rounded-sm" class:done={i < progress.done}></span>
						{/each}
					</span>
				{/if}
			</span>
			<span class="chevron text-[#8d9bb1]"><AgentIcon name="chevron" size={15} /></span>
		</button>
	{/each}
	{#if problem || !rows.length}
		<p class="m-0 border-t border-[#253146] pt-4 text-[13px] text-[#9bacc4]">
			{problem || (loading ? 'Loading missions…' : 'No active missions. View all to see drafts and previous results.')}
		</p>
	{:else if rows.length === 1 && rows[0].kind === 'study' && mainnet?.investigating && mainnet.report?.study && !mainnet.hold}
		<p class="m-0 line-clamp-3 text-[13px] leading-relaxed text-[#a4b5cd]">{mainnet.report.study.conclusion}</p>
	{/if}
</section>

{#if selected}
	<MissionSummary row={current ?? selected} {mainnet} on:close={() => selected = null} on:open={openRecord}
		on:denied={event => clearMissions(event.detail)} />
{/if}

<style>
	.work {
		container-type: inline-size;
		color: #e9f1fe;
		border-color: #253146;
		background: linear-gradient(125deg, #111a28, #0e1521);
	}
	.mission {
		display: grid;
		grid-template-columns: auto minmax(0, 1fr) 28% minmax(100px, 20%) 15px;
		align-items: center;
		gap: 12px;
		border-top: 1px solid #253146;
		padding-block: 17px;
		font-size: 14px;
		line-height: 1.35;
		overflow-wrap: anywhere;
	}
	.mission:hover, .mission:focus-visible { background: #1a273b; }
	.avatar {
		display: grid;
		place-items: center;
		width: 38px;
		height: 38px;
		color: var(--tone);
		border: 1px solid color-mix(in srgb, var(--tone) 26%, #152032);
		background: linear-gradient(145deg, color-mix(in srgb, var(--tone) 19%, #111d30), #0f1c2e);
		border-radius: 10px;
	}
	.stage { color: #76ceff; }
	.stage.study { color: #ff9ab3; }
	.stage.discovery { color: #59dfc2; }
	.stage .segment { background: #2c384c; }
	.stage .done { background: currentColor; }
	@container (max-width: 580px) {
		.mission { grid-template-columns: auto minmax(0, 1fr) 27%; gap: 9px; font-size: 13px; }
		.avatar { width: 31px; height: 31px; }
		.note, .chevron { display: none; }
		small, .stage { font-size: 11px; }
	}
	@container (max-width: 355px) {
		.mission { grid-template-columns: auto minmax(0, 1fr); }
		.stage { grid-column: 2; display: flex; align-items: center; gap: 12px; }
		.stage > span { margin-top: 0; }
	}
</style>
