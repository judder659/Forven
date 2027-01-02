<script lang="ts">
	import { onMount } from 'svelte';
	import { listResearchMissions, MISSION_STATES, type MissionPage, type MissionState, type ResearchMission } from '$lib/api/researchMissions';
	import { createPoller } from '$lib/utils/polling';
	import MissionWorkspace from './MissionWorkspace.svelte';
	import ResearchCoordination from './ResearchCoordination.svelte';
	import ShadowCoordination from './ShadowCoordination.svelte';
	import { accessDenied, label, missionHref, readError, stateStyle, subjectLabel } from './display';

	export let missionId: string | null;

	let workspace: MissionWorkspace | undefined;
	let shadow: ShadowCoordination | undefined;
	let pilot: ResearchCoordination | undefined;
	let page: MissionPage | null = null;
	let state: MissionState | '' = '';
	let cursors: (string | null)[] = [null];
	let loading = false;
	let issue = '';
	let denied = false;
	let revision = 0;
	let refocusing = false;

	function reviewRuns(item?: ResearchMission) {
		return item?.experiments.flatMap(experiment =>
			experiment.schema_version === 2 && experiment.review_summary
				? [{ id: experiment.id, ...experiment.review_summary }] : []
		) ?? [];
	}

	function reviewMarker(item: ResearchMission) {
		const runs = reviewRuns(item);
		const latest = runs.at(-1);
		if (!latest) return null;
		// An older unresolved objection still matters after a later revision.
		const held = runs.some(run => run.usage_held);
		const open = runs.reduce((total, run) => total + run.open_objections, 0);
		const issues = [
			held ? 'Usage held' : '',
			open ? open + (open === 1 ? ' open objection' : ' open objections') : '',
		].filter(Boolean);
		return {
			attention: issues.length > 0 || latest.status === 'blocked' || latest.status === 'paused',
			text: issues.length ? 'Review · ' + issues.join(' · ') : 'Review run · ' + label(latest.status),
		};
	}

	function refocus() {
		if (document.hidden || denied || !page || hasChanges()) return;
		refocusing = true;
		if (!loading) void load();
	}

	function rejectAccess() {
		revision++;
		loading = false;
		refocusing = false;
		page = null;
		denied = true;
		issue = 'Operator access is required to read missions.';
	}

	async function load(next = cursors, filter = state, watchReviews = false) {
		const request = ++revision;
		loading = true;
		try {
			const data = await listResearchMissions(filter || undefined, next.at(-1));
			if (request !== revision) return;
			// The normal history read already carries a small review summary.
			// Re-read the selected review only on a change or a deliberate return.
			const changed = watchReviews && missionId &&
				JSON.stringify(reviewRuns(page?.items.find(item => item.id === missionId))) !==
				JSON.stringify(reviewRuns(data.items.find(item => item.id === missionId)));
			cursors = next;
			state = filter;
			page = data;
			denied = false;
			issue = '';
			if (refocusing || changed) workspace?.refreshReviews(!refocusing);
		} catch (error) {
			if (request !== revision) return;
			if (accessDenied(error)) rejectAccess();
			else issue = readError(error);
		} finally {
			if (request === revision) {
				loading = false;
				refocusing = false;
			}
		}
	}

	export async function refresh() {
		await Promise.all([load(), workspace?.refresh(), shadow?.refresh(), pilot?.refresh()]);
	}

	export function hasChanges() {
		return !!workspace?.hasChanges() || !!pilot?.hasChanges();
	}

	onMount(() => {
		void load();
		const poller = createPoller(async () => {
			if (!loading && !denied) await load(cursors, state, true);
		}, 30_000, false);
		poller.start();
		return () => {
			revision++;
			poller.stop();
		};
	});
</script>

<svelte:window on:focus={refocus} />
<svelte:document on:visibilitychange={refocus} />

<section class="grid min-w-0 gap-3 text-[13px] leading-relaxed text-sc-ink2 [overflow-wrap:anywhere]" aria-label="Research missions" data-testid="research-missions">
	{#if missionId === null}
		<slot canCreate={!!page?.enabled && !issue} hasHistory={!!page?.items.length || !!state || cursors.length > 1} />
	{:else}
		<a class="w-fit text-[13px] text-[#8dbfff] hover:underline" href={missionHref()}>← Mission control</a>
	{/if}
	{#if issue}
		<div class="flex flex-wrap items-baseline gap-2 rounded-md border border-[#e7b24a]/40 px-4 py-3 text-[#e7b24a]" role="alert">
			<p>{issue}{page ? ' Showing the last saved view.' : ''}</p>
			<button class="underline" type="button" on:click={() => void refresh()} disabled={loading}>Retry read</button>
		</div>
	{/if}
	{#if page}
		{@const historyOnly = !page.enabled && missionId === null}
		{#if page.enabled && page.capability.coordination_policy === true && !issue}
			<ResearchCoordination bind:this={pilot} onDenied={rejectAccess} onChanged={() => void load()} />
		{/if}
		{#if page.enabled && page.capability.coordination_shadow === true && !issue}
			<ShadowCoordination bind:this={shadow} onDenied={rejectAccess} />
		{/if}
		<div id="paper-workspace" tabindex="-1" class="grid min-w-0 scroll-mt-24 items-start gap-4 focus:outline-none"
			class:split={!historyOnly}>
			{#if !historyOnly || page.items.length || state || cursors.length > 1}
				<aside class="terminal-card min-w-0 {missionId !== null ? 'hidden lg:block' : ''}" aria-label="Mission history">
					<header class="grid gap-3 p-3">
						<div class="flex flex-wrap items-center justify-between gap-2">
							<h2 class="text-[15px] font-semibold text-sc-ink">{historyOnly ? 'Saved paper missions' : 'Paper missions'}</h2>
							{#if page.enabled && missionId !== null}<a class="terminal-button" href={missionHref() + '#mission-form-title'}>New mission</a>{/if}
						</div>
						<select class="terminal-select" aria-label="Filter missions by state" disabled={loading} value={state}
							on:change={event => {
								const next = event.currentTarget.value as MissionState | '';
								event.currentTarget.value = state;
								void load([null], next);
							}}>
							<option value="">All states</option>
							{#each MISSION_STATES as item}<option value={item}>{label(item)}</option>{/each}
						</select>
					</header>
					<nav class="max-h-52 overflow-y-auto border-y border-sc-line lg:max-h-[65vh]" aria-label="Saved missions" aria-busy={loading}>
						{#each page.items as item (item.id)}
							{@const marker = reviewMarker(item)}
							<a class="grid gap-1.5 border-b border-sc-line p-3 last:border-b-0 hover:bg-sc-hover focus-visible:-outline-offset-2 {item.id === missionId ? 'bg-sc-raise' : ''}"
								href={missionHref(item.id)} aria-current={item.id === missionId ? 'page' : undefined}>
								<span class="line-clamp-2 font-medium text-sc-ink">{item.objective}</span>
								<span class="flex flex-wrap items-center gap-1.5 text-xs text-sc-ink3">
									<span class="rounded-full border px-2 py-px {stateStyle(item.state)}">{label(item.state)}</span>
									{subjectLabel(item)} · v{item.version}{#if item.initiator} · {label(item.initiator)}{/if}
								</span>
								{#if marker}
									<span class="min-w-0 text-xs {marker.attention ? 'text-[#e7b24a]' : 'text-sc-ink3'}">{marker.text}</span>
								{/if}
								<span class="font-plex-mono text-[11px] text-sc-ink3">{item.id}</span>
							</a>
						{:else}
							<p class="px-3 py-4">{state ? 'No missions in this state.' : 'No saved missions yet.'}</p>
						{/each}
					</nav>
					{#if cursors.length > 1 || page.next_cursor}
						<div class="flex flex-wrap items-center justify-between gap-2 p-3">
							<button class="terminal-button" type="button" disabled={loading || cursors.length < 2} on:click={() => void load(cursors.slice(0, -1))}>Previous</button>
							<button class="terminal-button" type="button" disabled={loading || !page.next_cursor} on:click={() => page?.next_cursor && void load([...cursors, page.next_cursor])}>Next</button>
						</div>
					{/if}
				</aside>
			{/if}
			<div class="grid min-w-0 gap-3 empty:hidden">
				{#key missionId}
					<MissionWorkspace bind:this={workspace} {missionId} enabled={page.enabled} capability={page.capability}
						stale={!!issue} onDenied={rejectAccess} onChanged={() => void load()} />
				{/key}
			</div>
		</div>
	{:else if loading}
		<p role="status">Reading missions…</p>
	{/if}
</section>

<style>
	@media (min-width: 1024px) {
		.split { grid-template-columns: minmax(15rem,28%) minmax(0,1fr); }
	}
</style>
