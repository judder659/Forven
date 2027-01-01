<script lang="ts">
	// The Data Manager shell: one-line data status from the SLA census, market
	// search, Get data / Import file, the jobs indicator that opens the Jobs
	// drawer, and the tab bar. Tabs are routes.
	import { onDestroy, onMount, tick } from 'svelte';
	import { get } from 'svelte/store';
	import { page } from '$app/stores';
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import GlobalSearch from '$lib/components/data-manager/GlobalSearch.svelte';
	import JobsDrawer from '$lib/components/data-manager/JobsDrawer.svelte';
	import { formatCount, formatRelative, formatUtc } from '$lib/components/data-manager/format';
	import { healthVerdict, type Tone } from '$lib/components/data-manager/health';
	import { DM } from '$lib/components/data-manager/links';
	import { clock, jobsLanded, jobsSummary, loadSlaCensus, pageSearch, slaCensus, startJobsPolling } from '$lib/stores/dataManager';

	import { resumeBacktestHref } from '$lib/utils/manualSession';

	let resumeTest: string | null = null;
	onMount(() => {
		resumeTest = resumeBacktestHref();
	});
	const TABS = [
		{ href: DM, label: 'Health' },
		{ href: `${DM}/catalog`, label: 'Catalog' },
		{ href: `${DM}/coverage`, label: 'Coverage' },
		{ href: `${DM}/jobs`, label: 'Jobs' },
		{ href: `${DM}/storage`, label: 'Storage' },
		{ href: `${DM}/log`, label: 'Log' },
	];
	const icons = ['tasks', 'discoveries', 'overview', 'schedules', 'setup', 'missions'] as const;
	const TONE_TEXT: Record<Tone, string> = { ok: 'text-emerald-400', warn: 'text-amber-400', bad: 'text-red-400', neutral: 'text-sc-ink2' };
	const TONE_DOT: Record<Tone, string> = { ok: 'bg-emerald-400', warn: 'bg-amber-400', bad: 'bg-red-500', neutral: 'bg-sc-ink3' };

	$: path = $page.url.pathname.replace(/\/$/, '') || '/';
	const isActive = (href: string, current: string) => (href === DM ? current === DM : current === href || current.startsWith(`${href}/`));

	let jobsOpen = false;
	let jobsButton: HTMLButtonElement | undefined;
	let headerSearch: HTMLInputElement | undefined;
	let stopJobs: (() => void) | undefined;
	let censusTimer: ReturnType<typeof setInterval> | undefined;

	onMount(() => {
		stopJobs = startJobsPolling();
		void loadSlaCensus();
		censusTimer = setInterval(() => void loadSlaCensus({ maxAgeMs: 25_000 }), 30_000);
	});
	onDestroy(() => {
		stopJobs?.();
		clearInterval(censusTimer);
	});
	// Work landed: the census (this header and Health's attention list) follows at once.
	let landedSeen = $jobsLanded;
	$: if ($jobsLanded !== landedSeen) {
		landedSeen = $jobsLanded;
		void loadSlaCensus({ force: true });
	}

	$: census = $slaCensus.data;
	// Counts only: the Health hero names the strategy when it has the rows at hand.
	$: verdict = census ? healthVerdict(census) : null;
	$: summary = $jobsSummary.data;
	$: jobsState =
		$jobsSummary.status === 'unavailable'
			? { text: 'Jobs', tone: 'text-sc-ink3', dot: '', title: 'Jobs are not available on this backend yet' }
			: $jobsSummary.status === 'error' || !summary
				? { text: 'Jobs', tone: 'text-sc-ink2', dot: '', title: 'Open the Jobs drawer' }
			: summary.running > 0
				? { text: `${summary.running} running${summary.queued ? ` · ${summary.queued} queued` : ''}`, tone: 'text-sky-300', dot: 'bg-sky-400 animate-pulse', title: 'Open the Jobs drawer' }
				: summary && summary.queued > 0
					? { text: `${summary.queued} queued`, tone: 'text-sc-ink', dot: 'bg-sc-ink3', title: 'Open the Jobs drawer' }
					: summary && summary.failed_24h > 0
						? { text: `${summary.failed_24h} failed`, tone: 'text-red-400', dot: 'bg-red-500', title: 'Jobs failed in the last 24 hours' }
						: { text: 'Jobs', tone: 'text-sc-ink2', dot: '', title: 'Nothing running. Open the Jobs drawer' };

	function closeJobs() {
		jobsOpen = false;
		void tick().then(() => jobsButton?.focus());
	}

	function typing(target: EventTarget | null): boolean {
		const el = target as HTMLElement | null;
		return !!el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable);
	}

	function onKeydown(event: KeyboardEvent) {
		if (event.key === '/' && !event.ctrlKey && !event.metaKey && !event.altKey && !typing(event.target)) {
			const target = get(pageSearch) ?? headerSearch;
			if (!target) return;
			event.preventDefault();
			target.focus();
			target.select();
		}
	}
</script>

<svelte:window on:keydown={onKeydown} />


<div class="market" data-testid="data-manager">
	<header class="toolbar">
		<div class="heading">
			<a href={DM} class="title">Market data</a>
			{#if path === DM && census}
				<span class="updated" title={formatUtc(census.generated_at, { seconds: true })}>Checked {formatRelative(census.generated_at, $clock)}</span>
			{:else if path !== DM}
				<a href={DM} data-testid="dm-status-line" class="health"
					title={census ? `Checked ${formatRelative(census.generated_at, $clock)} · ${formatCount(census.total)} series · ${verdict?.headline}` : undefined}>
					{#if verdict && census}
						<i class={TONE_DOT[verdict.tone]}></i>
						<span class={TONE_TEXT[verdict.tone]}>{verdict.headline}</span>
					{:else if $slaCensus.status === 'unavailable' || $slaCensus.status === 'error'}
						Freshness unavailable
					{:else}
						Checking data…
					{/if}
				</a>
			{/if}
		</div>
		<div class="lookup"><GlobalSearch bind:input={headerSearch} /></div>
		<div class="actions">
			{#if resumeTest}<a href={resumeTest}>Return to backtest →</a>{/if}
			<a href="{DM}/setup" aria-current={path === DM + '/setup' ? 'page' : undefined}>Presets</a>
			<a href="{DM}/import" aria-current={path === DM + '/import' ? 'page' : undefined}>Import file</a>
			<a href="{DM}/get" class="primary" aria-current={path === DM + '/get' ? 'page' : undefined}><AgentIcon name="plus" size={15} />Get data</a>
		</div>
	</header>
	<div class="sections">
		<nav aria-label="Data Manager sections">
			{#each TABS as tab, index (tab.href)}
				<a href={tab.href} aria-current={isActive(tab.href, path) ? 'page' : undefined}>
					<AgentIcon name={icons[index]} />{tab.label}
				</a>
			{/each}
		</nav>
		<button bind:this={jobsButton} type="button" on:click={() => (jobsOpen ? closeJobs() : (jobsOpen = true))}
			aria-expanded={jobsOpen} aria-haspopup="dialog" title={jobsState.title} data-testid="dm-jobs-indicator"
			class="drawer {jobsState.tone}">
			{#if jobsState.dot}<i class={jobsState.dot}></i>{:else}<AgentIcon name="schedules" size={14} />{/if}
			{jobsState.text === 'Jobs' ? 'Job queue' : jobsState.text}
		</button>
	</div>
	<div class="data-stage">
		<slot />
	</div>
</div>

{#if jobsOpen}
	<JobsDrawer on:close={closeJobs} />
{/if}

<style>
	.market {
		height: 100%; max-width: 1440px; margin: auto; padding: clamp(12px,1.65vw,26px) clamp(12px,1.65vw,26px) 0;
		container: market / inline-size; display: flex; flex-direction: column; gap: 15px;
		color: #e9f1fe; font-size: 14px; font-variant-numeric: tabular-nums;
	}
	.toolbar, .actions, .actions a, .sections, nav, nav a, .drawer, .health, .heading { display: flex; gap: 8px; align-items: center; }
	.toolbar, .sections { flex-wrap: wrap; flex: none; gap: 12px; }
	.heading { flex: 1 1 230px; min-width: 0; flex-wrap: wrap; gap: 3px 10px; }
	.title { font-size: 24px; font-weight: 600; line-height: 1.3; letter-spacing: -.65px; }
	.updated, .health { color: #a4b5cc; font-size: 12px; }
	.health { min-width: 0; }
	.health span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	i { width: 7px; height: 7px; border-radius: 50%; flex: none; }
	.lookup { width: min(26%, 300px); }
	.actions { flex-wrap: wrap; }
	.actions a, .drawer { border-radius: 8px; padding: 6px 11px; background: #111a28; border: 1px solid #2b3b52; font-weight: 500; font-size: 13px; min-height: 35px; }
	.actions a { color: #c1d3ec; }
	.actions a:hover, .drawer:hover, .actions a[aria-current] { background: #20314a; color: white; }
	.actions .primary { color: #07182c; background: #92c5ff; border-color: #acd2ff; font-weight: 600; gap: 5px; }
	.actions .primary:hover { background: #b4d8ff; color: #07182c; }
	.sections { justify-content: space-between; border-bottom: 1px solid #253146; }
	nav { gap: clamp(14px,2vw,30px); }
	nav a { padding: 9px 0 12px; font-weight: 500; color: #a4b5cc; border-bottom: 2px solid transparent; }
	nav a:hover { color: white; }
	nav a[aria-current] { border-color: currentColor; color: #8dbfff; }
	.drawer { margin-bottom: 6px; min-height: 30px; font-size: 12px; }
	.data-stage { min-height: 0; flex: 1; overflow: auto; }
	.data-stage > :global(div) { padding: 0 0 36px; }
	.data-stage > :global(.data-grid) { padding-bottom: 12px; min-height: 440px; }
	.data-stage :global([role="grid"]) { min-height: 210px; }
	.data-stage :global(section.bg-sc-panel), .data-stage :global([role="grid"]), .data-stage :global(.data-filters) {
		background: #101824; border-color: #253146; border-radius: 13px;
	}
	.data-stage :global(.data-filters) { border: 1px solid #253146; padding: 12px; }
	.data-stage :global(section > header) { border-radius: 13px 13px 0 0; padding: 11px 15px; flex-wrap: wrap; }
	.data-stage :global(.terminal-button-primary), .data-stage :global(.terminal-button) { font-size: 13px; border-radius: 8px; }
	.data-stage :global(.terminal-button-primary) { color: #07182c; background: #92c5ff; border-color: #acd2ff; }
	.data-stage :global(.terminal-button-primary:hover:enabled) { background: #b4d8ff; }
	.data-stage :global(.data-filters button), .data-stage :global(.data-filters select), .data-stage :global(.data-filters input:not([type=checkbox])) {
		min-height: 32px; font-size: 13px; max-width: 100%; border-radius: 7px;
	}
	.data-stage :global(.data-filters button[aria-pressed=true]) { background: #203955; color: #a7cfff; border-color: #325579; }
	.data-stage :global(.data-filters .font-plex-cond) { text-transform: none; letter-spacing: 0; font-family: inherit; font-size: 13px; }
	.data-stage :global(.data-flow) { overflow-wrap: anywhere; }
	.data-stage :global(.data-flow .font-plex-cond) { text-transform: none; letter-spacing: normal; font: inherit; }
	.data-stage :global(.data-flow :is(.text-\[11px\],.text-\[10px\])) { font-size: 12px; }
	.data-stage :global(.data-flow :is(input:not([type=checkbox],[type=radio],[type=file]),select)) {
		min-width: 0; max-width: 100%; min-height: 34px; border-radius: 7px; font-size: 13px;
	}
	.data-stage :global(.data-flow :is(ol,nav)) { flex-wrap: wrap; }
	.data-stage :global(.data-flow [aria-labelledby="dm-series-title"]),
	.data-stage :global(.file-target), .data-stage :global(.acquisition > *) {
		border-radius: 14px; padding: 20px; background: linear-gradient(115deg, #142137, #101824 70%);
	}
	.data-stage :global(.file-target) { min-height: 220px; }
	.data-stage :global(.file-target:focus-within), .data-stage :global(.file-target:hover),
	.data-stage :global(.acquisition > *:hover) { border-color: #8dbfff; }
	.data-stage :global(.acquisition > *) { display: flex; flex-direction: column; align-items: flex-start; }
	.data-stage :global(.acquisition > * p) { font-size: 13px; color: #a4b5cc; }
	.data-stage :global(.source-icon) { color: #91c5ff; padding: 9px; background: #213652; border-radius: 10px; margin-bottom: 14px; }
	@container market (max-width: 905px) {
		.lookup { flex: 1 1 200px; max-width: 300px; }
		.actions { gap: 6px; }
		.actions a { padding-inline: 8px; }
		nav a :global(svg) { display: none; }
	}
	@container market (max-width: 750px) {
		.heading { flex-basis: 100%; }
		.lookup { max-width: none; }
		.toolbar { gap: 9px; }
	}
	@container market (max-width: 570px) {
		.title { font-size: 21px; }
		.lookup { flex-basis: 100%; }
		.actions { padding-right: 0; }
		.sections { gap: 6px; }
		nav { order: 2; width: 100%; gap: 8px; justify-content: space-between; }
		nav a { font-size: 13px; padding: 7px 0; }
		.drawer { margin-bottom: 0; }
		.data-stage > :global(.data-grid) { height: auto; }
		.data-stage :global([role="grid"]) { flex: none; height: 55dvh; }
	}
	@container market (max-width: 370px) {
		nav { display: grid; grid-template-columns: repeat(3,1fr); gap: 0 8px; }
		nav a { justify-content: center; }
	}
	@media (max-width: 650px), (max-height: 620px) {
		.market { height: auto; gap: 9px; }
		.data-stage { flex: none; overflow: visible; }
		.data-stage :global([role="grid"]) { flex: none; height: 55dvh; }
	}
</style>
