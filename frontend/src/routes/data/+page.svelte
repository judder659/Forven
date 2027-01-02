<script lang="ts">
	// Health: is my data OK, what needs attention and why, and how do I fix it.
	// Every state, lag and allowance shown here comes from the server.
	import { onDestroy, onMount } from 'svelte';
	import {
		getCatalog,
		getCollectorStatus,
		getDataLog,
		getStorage,
		getUniversePlanDiff,
		getVenues,
		refreshSeries,
		seedUniverse,
	} from '$lib/api/dataManager';
	import type {
		CollectorStatus,
		DataLogEntry,
		SlaSeriesRow,
		StorageInventory,
		UniversePlanDiff,
		VenueHealth,
	} from '$lib/api/dataManagerTypes';
	import SectionState from '$lib/components/data-manager/SectionState.svelte';
	import FreshnessSummary from '$lib/components/data-manager/FreshnessSummary.svelte';
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import StateChip from '$lib/components/data-manager/StateChip.svelte';
	import { keyOf, runAction } from '$lib/components/data-manager/actions';
	import {
		errorText,
		formatBytes,
		formatCount,
		formatDuration,
		formatRelative,
		formatUtc,
		plural,
		streamLabel,
		TIER_HELP,
		TIER_LABEL,
	} from '$lib/components/data-manager/format';
	import { groupAttention, healthVerdict, tierProblems, whyText } from '$lib/components/data-manager/health';
	import { catalogHref, DM, seriesHref } from '$lib/components/data-manager/links';
	import {
		clock,
		createRequestGuard,
		jobsLanded,
		loadSlaCensus,
		loading,
		settle,
		slaCensus,
		type Loadable,
	} from '$lib/stores/dataManager';
	import { setPageContext } from '$lib/stores/pageContext';

	const VENUE_STATUS: Record<VenueHealth['status'], { label: string; text: string; dot: string }> = {
		healthy: { label: 'Healthy', text: 'text-emerald-400', dot: 'bg-emerald-400' },
		degraded: { label: 'Degraded', text: 'text-amber-400', dot: 'bg-amber-400' },
		down: { label: 'Down', text: 'text-red-400', dot: 'bg-red-500' },
		unknown: { label: 'Unknown', text: 'text-sc-ink2', dot: 'bg-sc-line2' },
	};
	const PER_GROUP: Record<string, number> = { live: 8, paper: 8, pipeline: 8, universe: 4, idle: 3 };

	let attention: Loadable<SlaSeriesRow[]> = loading();
	let collector: Loadable<CollectorStatus> = loading();
	let venues: Loadable<VenueHealth[]> = loading();
	let storage: Loadable<StorageInventory> = loading();
	let incidents: Loadable<DataLogEntry[]> = loading();
	let plan: Loadable<UniversePlanDiff> = loading();
	const attentionGuard = createRequestGuard();

	$: if (attention.status === 'ready' && attention.data) {
		const rows = attention.data;
		const count = rows.length;
		setPageContext({
			summary: count > 0 ? `Data Manager (${count} series need attention)` : 'Data Manager (all tracked series healthy)',
			data: {
				attention_count: count,
				sample_issues: rows.slice(0, 5).map((r) => `${r.symbol} ${r.timeframe} (${r.sla.state})`),
			},
		});
	}

	/** Live, paper and pipeline problems come from the catalog so none is missed:
	 * the census `worst` list ranks every tier together. */
	async function loadAttention() {
		const { signal, current } = attentionGuard.next();
		const next = await settle(
			getCatalog({ tier: ['live', 'paper', 'pipeline'], state: ['late', 'breach', 'missing'], sort: 'priority', order: 'desc', limit: 60 }, signal).then((r) => r.rows as SlaSeriesRow[]),
			attention,
		);
		if (current()) attention = next;
	}
	const loadCollector = async () => (collector = await settle(getCollectorStatus(), collector));
	const loadVenues = async () => (venues = await settle(getVenues().then((r) => r.venues), venues));
	const loadStorage = async () => (storage = await settle(getStorage(), storage));
	const loadPlan = async () => (plan = await settle(getUniversePlanDiff(), plan));
	const loadIncidents = async () =>
		(incidents = await settle(
			getDataLog({ category: ['incident'], since: new Date(Date.now() - 86_400_000).toISOString().replace(/\.\d{3}Z$/, 'Z'), limit: 6 }).then((r) => r.entries),
			incidents,
		));

	let timer: ReturnType<typeof setInterval> | undefined;
	onMount(() => {
		void loadSlaCensus({ force: true });
		void Promise.all([loadCollector(), loadVenues(), loadStorage(), loadPlan(), loadIncidents()]);
		timer = setInterval(() => {
			void loadCollector();
			void loadVenues();
			void loadIncidents();
		}, 30_000);
	});
	onDestroy(() => {
		clearInterval(timer);
		attentionGuard.cancel();
	});
	// Work landed: the collector card and incidents follow (the layout reloads the
	// census), and "Queued" marks give way to the rows' new state.
	let landedSeen = $jobsLanded;
	$: if ($jobsLanded !== landedSeen) {
		landedSeen = $jobsLanded;
		pending = {};
		void Promise.all([loadCollector(), loadIncidents()]);
	}

	// The attention list follows the census: reload it whenever a new census lands.
	let censusAt = -1;
	$: if ($slaCensus.at !== censusAt && $slaCensus.status !== 'loading') {
		censusAt = $slaCensus.at;
		void loadAttention();
	}

	$: census = $slaCensus.data;
	$: rows = [...(attention.data ?? []), ...(census?.worst ?? [])];
	$: verdict = census ? healthVerdict(census, rows) : null;

	$: groups = census ? groupAttention(rows, census, 99).map((g) => ({ ...g, rows: g.rows.slice(0, PER_GROUP[g.tier]), hidden: g.total - Math.min(g.rows.length, PER_GROUP[g.tier]) })) : [];
	$: liveOrPaperLate = census ? tierProblems(census, 'live').total + tierProblems(census, 'paper').total : 0;
	// "Fix all" only when a refresh can help one of them (a live feed's series can't be re-fetched).
	$: fixable = rows.some((r) => (r.sla.tier === 'live' || r.sla.tier === 'paper') && ['late', 'breach', 'missing'].includes(r.sla.state) && !r.frozen && r.refreshable !== false);
	$: reclaimable = storage.data?.reclaimable.reduce((sum, g) => sum + g.bytes, 0) ?? 0;
	$: capacityShort = collector.data ? collector.data.demand_per_hour > collector.data.capacity_per_hour : false;

	const idOf = (row: SlaSeriesRow) => `${row.stream}:${row.venue}:${row.symbol}:${row.timeframe}`;
	let pending: Record<string, 'sending' | 'queued'> = {};
	let fixingAll = false;

	async function refreshRow(row: SlaSeriesRow) {
		const id = idOf(row);
		pending = { ...pending, [id]: 'sending' };
		const job = await runAction('Refreshing', () => refreshSeries({ series: [keyOf(row)], mode: 'refresh' }), {
			success: () => `${row.sla.state === 'missing' ? 'Downloading' : 'Refreshing'} ${row.symbol} ${row.timeframe}. Progress is in Jobs.`,
		});
		const { [id]: _drop, ...rest } = pending;
		pending = job ? { ...rest, [id]: 'queued' } : rest;
	}

	async function fixAll() {
		fixingAll = true;
		await runAction('Refreshing late live and paper series', () => refreshSeries({ scope: 'late_live_paper', mode: 'refresh' }), {
			success: () => 'Refreshing every late live and paper series. Progress is in Jobs.',
		});
		fixingAll = false;
	}

	let seeding = false;
	async function resumeSeed() {
		seeding = true;
		const result = await runAction('Starting the universe seed', () => seedUniverse(), {
			success: (r) => (r.status === 'already_running' ? 'The universe seed is already running.' : 'Started the universe seed. It resumes where it stopped.'),
		});
		seeding = false;
		if (result) void loadPlan();
	}

	let focusTier = '';
	$: if (focusTier && !groups.some(group => group.tier === focusTier)) focusTier = '';
	$: visibleGroups = groups.filter(group => !focusTier || group.tier === focusTier);
	$: issues = groups.reduce((total, group) => total + group.total, 0);
	let checking = false;
	async function recheck() {
		checking = true;
		try {
			await Promise.all([loadSlaCensus({ force: true }), loadCollector(), loadVenues(), loadStorage(), loadPlan(), loadIncidents()]);
		} finally {
			checking = false;
		}
	}
</script>

<svelte:head><title>Data · Health | Forven</title></svelte:head>

<div class="health">
	<section class="verdict" aria-label="Data health" data-testid="dm-verdict">
		{#if $slaCensus.status === 'loading' && !census}
			<div class="h-6 w-full animate-pulse rounded-md bg-sc-raise" aria-label="Checking data"></div>
		{:else if $slaCensus.status === 'unavailable'}
			<div>
				<h1>Data freshness can’t be checked on this backend yet</h1>
				<p>The freshness report is unavailable. Check the backend version and try again.</p>
			</div>
		{:else if $slaCensus.status === 'error' && !census}
			<div><h1>Could not check data freshness</h1><p>{$slaCensus.error}</p></div>
		{:else if verdict && census}
			<span class="pulse" data-tone={verdict.tone}><AgentIcon name="tasks" size={22} /></span>
			<div class="headline">
				<h1 aria-live="polite">{verdict.headline}</h1>
				<p>{formatCount(census.total)} series{#each verdict.details as detail} · {detail}{/each}</p>
				{#if $slaCensus.error}<p class="text-amber-300">Refresh failed. Showing the previous report.</p>{/if}
			</div>
		{/if}
		<div class="checks">
			<button type="button" title="Refresh data health" aria-label="Refresh data health" on:click={recheck} disabled={checking}>
				<AgentIcon name="refresh" />
			</button>
			{#if liveOrPaperLate && fixable}
				<button type="button" on:click={fixAll} disabled={fixingAll} class="repair"
					title="Bring every late live and paper series current now">{fixingAll ? 'Starting…' : 'Fix all late live & paper'}</button>
			{/if}
		</div>
	</section>

	{#if census && (census.total === 0 || storage.data?.lake.series === 0)}
		<section class="welcome">
			<h2>Set up your first market</h2>
			<p>Choose a preset to download market history in the background. You can review the size and time estimate first.</p>
			<a href="{DM}/setup" class="terminal-button-primary inline-flex">Set up data →</a>
		</section>
	{:else if census}
		<FreshnessSummary {census} />
	{/if}

	<div class="diagnostics" class:clear={!issues}>
		<section class="attention panel" aria-labelledby="dm-attention">
			<header>
				<h2 id="dm-attention">Needs attention{#if issues} <span>{formatCount(issues)}</span>{/if}</h2>
				{#if groups.length > 1}
					<select bind:value={focusTier} aria-label="Filter problems by tier">
						<option value="">All tiers</option>
						{#each groups as group}<option value={group.tier}>{TIER_LABEL[group.tier]} ({formatCount(group.total)})</option>{/each}
					</select>
				{/if}
				<a href={catalogHref({ state: ['late', 'breach', 'missing'] })} class="ml-auto">All problems →</a>
			</header>
			<SectionState state={$slaCensus} what="The attention list" endpoint="GET /api/data/sla" rows={6} on:retry={() => loadSlaCensus({ force: true })}>
				{#if !groups.length}
					<p class="px-4 py-4 text-sc-ink2">{census?.total ? 'No late or missing series in the freshness report.' : 'No series to check yet.'}</p>
				{:else}
					{#each visibleGroups as group (group.tier)}
						<div class="border-b border-sc-line last:border-b-0" data-testid="attention-{group.tier}">
							<div class="group-label">
								<span class="text-sc-ink2" title={TIER_HELP[group.tier]}>{TIER_LABEL[group.tier]}</span>
								<span class="text-sc-ink3">{plural(group.total, 'series', 'series')}</span>
								{#if group.hidden > 0}
									<a href={catalogHref({ tier: group.tier, state: ['late', 'breach', 'missing'] })} class="ml-auto font-normal normal-case tracking-normal text-sc-ink3 hover:text-sc-ink">
										+{formatCount(group.hidden)} more in the catalog →</a>
								{/if}
							</div>
							{#if group.tier === 'idle' && !group.rows.length}
								<p class="px-3 py-2 text-[13px] text-sc-ink3">The collector refreshes unused series when capacity is available.</p>
							{/if}
							{#each group.rows as row (idOf(row))}
								{@const id = idOf(row)}
								<div class="issue">
									<StateChip state={row.sla.state} sla={row.sla} />
									<div class="identity">
										<div class="flex min-w-0 flex-wrap items-baseline gap-x-2 [overflow-wrap:anywhere]">
											<a href={seriesHref(row)} class="text-[14px] font-semibold text-sc-ink hover:underline">{row.display_symbol}</a>
											<span class="font-mono text-[13px] text-sc-ink2">{row.timeframe}</span>
											<span class="text-[12px] text-sc-ink3">{streamLabel(row.stream).toLowerCase()}{row.venue !== 'canonical' ? ` · ${row.venue}` : ''}</span>
										</div>
										<div class="col-span-full text-[13px] text-sc-ink2 [overflow-wrap:anywhere]">{whyText(row)}</div>
									</div>
									<div class="remedies">
										{#if row.refreshable === false}
											<span class="max-w-full text-[12px] leading-tight text-sc-ink3 [overflow-wrap:anywhere] sm:max-w-[280px] sm:text-right">{row.refresh_note ?? 'A refresh can’t fetch this series'}</span>
										{:else if pending[id] === 'queued'}
											<span class="font-medium text-[12px] text-sky-300">Queued ✓</span>
										{:else}
											<button type="button" on:click={() => refreshRow(row)} disabled={pending[id] === 'sending'}
												class="retry">
												{pending[id] === 'sending' ? 'Sending…' : row.sla.state === 'missing' ? 'Download now' : 'Refresh now'}</button>
										{/if}
										<a href={seriesHref(row)} class="details">Details →</a>
									</div>
								</div>
							{/each}
						</div>
					{/each}
				{/if}
			</SectionState>
			{#if attention.status === 'unavailable' && census}
				<p class="border-t border-sc-line px-3 py-1.5 text-[12px] text-sc-ink3">Catalog unavailable. Only the most overdue series in the freshness report are shown.</p>
			{:else if attention.error && census}
				<p role="status" class="px-4 py-2 text-amber-300">The latest catalog details are unavailable. <button type="button" class="underline" on:click={loadAttention}>Retry</button></p>
			{/if}
		</section>

		<div class="support">
			<!-- Sources -->
			<section class="panel" aria-labelledby="dm-sources">
				<header>
					<h2 id="dm-sources" class="text-[14px] font-semibold text-sc-ink">Sources</h2>
				</header>
				<SectionState state={venues} what="Source health" endpoint="GET /api/data/venues" on:retry={loadVenues}>
					{#each venues.data ?? [] as venue (venue.venue)}
						{@const status = VENUE_STATUS[venue.status] ?? VENUE_STATUS.unknown}
						<div class="border-b border-sc-line px-3 py-2 last:border-b-0" title={`Affects: ${venue.affects}`}>
							<div class="flex flex-wrap items-center gap-2">
								<span class="h-1.5 w-1.5 shrink-0 {status.dot}" aria-hidden="true"></span>
								<span class="text-[12px] text-sc-ink">{venue.label}</span>
								<span class="font-medium text-[12px] {status.text}">{status.label}</span>
								<span class="ml-auto text-[12px] text-sc-ink3" title={formatUtc(venue.last_success_at)}>
									{venue.last_success_at ? `ok ${formatRelative(venue.last_success_at, $clock)}` : 'never succeeded'}</span>
							</div>
							<div class="pl-3.5 text-[12px] text-sc-ink3">{venue.role}</div>
							{#if venue.status !== 'healthy'}
								{#if venue.last_error}<div class="pl-3.5 text-[12px] {status.text}">{venue.last_error}{venue.consecutive_failures > 1 ? ` · ${venue.consecutive_failures} failures in a row` : ''}</div>{/if}
								<div class="pl-3.5 text-[12px] text-sc-ink2">Affects: {venue.affects}</div>
							{/if}
						</div>
					{:else}
						<p class="px-3 py-3 text-[13px] text-sc-ink3">No sources reported.</p>
					{/each}
				</SectionState>
			</section>

			<!-- Collection -->
			<section class="panel" aria-labelledby="dm-collector">
				<header>
					<h2 id="dm-collector" class="text-[14px] font-semibold text-sc-ink">Collection</h2>
					{#if collector.data}
						<span class="ml-auto font-medium text-[12px] {collector.data.enabled ? 'text-emerald-400' : 'text-amber-400'}">{collector.data.enabled ? 'On' : 'Off'}</span>
					{/if}
				</header>
				<SectionState state={collector} what="Collector status" endpoint="GET /api/data/collector" on:retry={loadCollector}>
					{#if collector.data}
						{@const c = collector.data}
						<div class="space-y-3 px-4 py-3 text-[13px] text-sc-ink2">
							{#if c.last_tick}
								<div>
									<span class="text-sc-ink3">Last run</span>
									<span title={formatUtc(c.last_tick.finished_at, { seconds: true })}>{formatRelative(c.last_tick.finished_at, $clock)}</span>:
									<span class="font-mono tabular-nums">refreshed {formatCount(c.last_tick.refreshed)} · +{formatCount(c.last_tick.bars_added)} bars{#if c.last_tick.failed} · <span class="text-amber-400">{c.last_tick.failed} failed</span>{/if}{#if c.last_tick.deferred} · {formatCount(c.last_tick.deferred)} left for the next run{/if}</span>
								</div>
							{:else}
								<div class="text-sc-ink3">Has not run yet.</div>
							{/if}
							<div>
								<span class="text-sc-ink3">Next run</span>
								{c.next_tick_at ? formatRelative(c.next_tick_at, $clock, { upcoming: true }) : '—'} · every {formatDuration(c.tick_seconds)} · {formatCount(c.queue_depth)} waiting
							</div>
							<div><span class="text-sc-ink3">Refreshed in the last hour</span> <span class="font-mono tabular-nums">{formatCount(c.refreshed_last_hour)}</span></div>
							<div title="Refreshes per hour needed to keep every non-frozen series inside its allowance, against what the request budget allows">
								<div class="flex flex-wrap items-baseline gap-2">
									<span class="text-sc-ink3">Demand</span>
									<span class="font-mono tabular-nums {capacityShort ? 'text-amber-400' : ''}">needs ~{formatCount(c.demand_per_hour)}/h · can do {formatCount(c.capacity_per_hour)}/h</span>
								</div>
								<div class="mt-2 h-1.5 overflow-hidden rounded bg-sc-raise">
									<div class="h-full {capacityShort ? 'bg-amber-400/80' : 'bg-blue-300'}" style="width: {Math.min(100, (c.demand_per_hour / Math.max(1, c.capacity_per_hour)) * 100)}%"></div>
								</div>
								{#if capacityShort}<div class="mt-1 text-[12px] text-amber-400">Refresh demand exceeds capacity. Review the request budget in Settings → Data.</div>{/if}
							</div>
							{#if c.budget.length}
								<details>
									<summary>Request usage by source</summary>
									<div class="grid grid-cols-[auto_1fr_auto] items-center gap-x-2 gap-y-1.5 pt-2 text-[12px]">
										{#each c.budget as b (b.venue)}
											<span class="text-sc-ink3">{b.venue}</span>
											<div class="h-1.5 overflow-hidden rounded bg-sc-raise"><div class="h-full bg-sky-300" style="width: {Math.min(100, (b.used_last_minute / Math.max(1, b.limit_per_minute)) * 100)}%"></div></div>
											<span class="font-mono tabular-nums text-sc-ink2">{b.used_last_minute}/{b.limit_per_minute} per min</span>
										{/each}
									</div>
								</details>
							{/if}
						</div>
					{/if}
				</SectionState>
				{#if plan.data}
					{@const p = plan.data}
					<div class="border-t border-sc-line px-3 py-2 text-[13px] text-sc-ink2" data-testid="dm-plan-line">
						<span class="text-sc-ink3">Research universe</span>
						{formatCount(p.present_series)} of {formatCount(p.planned_series)} planned series stored{#if p.planned_series > p.present_series} · <span class="text-amber-400">{formatCount(p.planned_series - p.present_series)} missing</span>{/if}
						{#if p.seed_job && (p.seed_job.status === 'failed' || p.seed_job.status === 'interrupted')}
							<div class="mt-1 text-[12px] text-amber-400">
								The last seed stopped {formatRelative(p.seed_job.finished_at ?? p.seed_job.updated_at, $clock)}: {errorText(p.seed_job.error?.code)}.
								<button type="button" on:click={resumeSeed} disabled={seeding} class="ml-1 text-sc-ink underline disabled:opacity-50">{seeding ? 'Starting…' : 'Resume the seed'}</button>
							</div>
						{:else if p.planned_series > p.present_series}
							<a href="{DM}/coverage" class="ml-1 text-sc-ink2 hover:text-sc-ink">See them →</a>
						{/if}
					</div>
				{/if}
			</section>

			<!-- Storage glance -->
			<section class="panel" aria-labelledby="dm-storage">
				<header>
					<h2 id="dm-storage" class="text-[14px] font-semibold text-sc-ink">Storage</h2>
					<a href="{DM}/storage" class="ml-auto text-[12px] text-sc-ink2 hover:text-sc-ink">Open →</a>
				</header>
				<SectionState state={storage} what="The storage inventory" endpoint="GET /api/data/storage" rows={2} on:retry={loadStorage}>
					{#if storage.data}
						{@const s = storage.data}
						<div class="grid grid-cols-2 gap-x-3 gap-y-1.5 px-3 py-2 text-[13px]">
							<div><div class="font-medium text-[12px] text-sc-ink3">Lake</div><div class="font-mono tabular-nums text-sc-ink">{formatBytes(s.lake.bytes)}</div><div class="text-[12px] text-sc-ink3">{formatCount(s.lake.series)} series</div></div>
							<div><div class="font-medium text-[12px] text-sc-ink3">Disk free</div>
								<div class="font-mono tabular-nums {s.disk.free_bytes < s.disk.min_free_gb * 1024 ** 3 ? 'text-red-400' : 'text-sc-ink'}">{formatBytes(s.disk.free_bytes)}</div>
								<div class="text-[12px] text-sc-ink3">of {formatBytes(s.disk.total_bytes)}</div></div>
							<div class="col-span-2 text-[13px] text-sc-ink2">
								{#if reclaimable > 0}
									<a href="{DM}/storage" class="hover:text-sc-ink"><span class="font-mono tabular-nums text-sc-ink">{formatBytes(reclaimable)}</span> can be reclaimed (backups, legacy files, old revisions) →</a>
								{:else}
									Nothing to reclaim.
								{/if}
							</div>
						</div>
					{/if}
				</SectionState>
			</section>

			<!-- Incidents -->
			<section class="panel" aria-labelledby="dm-incidents">
				<header>
					<h2 id="dm-incidents" class="text-[14px] font-semibold text-sc-ink">Incidents · 24 h</h2>
					<a href="{DM}/log" class="ml-auto text-[12px] text-sc-ink2 hover:text-sc-ink">Log →</a>
				</header>
				<SectionState state={incidents} what="Recent incidents" endpoint="GET /api/data/log" rows={2} on:retry={loadIncidents}>
					{#each incidents.data ?? [] as entry (entry.id)}
						<div class="event">
							<span class="text-[12px] text-sc-ink3" title={formatUtc(entry.ts, { seconds: true })}>{formatRelative(entry.ts, $clock)}</span>
							<span class="shrink-0 font-medium text-[12px] {entry.level === 'error' ? 'text-red-400' : entry.level === 'warning' ? 'text-amber-400' : 'text-sc-ink2'}">{entry.level === 'warning' ? 'warn' : entry.level}</span>
							<span class="min-w-0 text-sc-ink2">{entry.message}</span>
						</div>
					{:else}
						<p class="px-3 py-3 text-[13px] text-sc-ink3">No incidents in the last 24 hours.</p>
					{/each}
				</SectionState>
			</section>
		</div>
	</div>
</div>

<style>
	.health, .support, .diagnostics { display: grid; gap: 15px; grid-template-columns: minmax(0,1fr); align-items: start; overflow-wrap: anywhere; }
	.verdict, .welcome, .panel { background: #101824; border: 1px solid #253146; border-radius: 14px; }
	.verdict, .welcome { background: linear-gradient(112deg, #16283e, #101824 68%); padding: 16px 18px; }
	.verdict, .checks, .panel header, .group-label, .remedies { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
	.verdict { gap: 14px; }
	.pulse { display: grid; place-items: center; width: 42px; height: 42px; flex: none; border-radius: 12px; color: #8dbfff; background: color-mix(in srgb, currentColor 10%, transparent); }
	[data-tone=ok] { color: #59dabc; }
	[data-tone=warn] { color: #efbc77; }
	[data-tone=bad] { color: #ff95a5; }
	.headline { flex: 1 1 290px; min-width: 0; }
	h1, .welcome h2 { color: #e9f1fe; font-size: 19px; line-height: 1.35; letter-spacing: -.3px; font-weight: 550; }
	.verdict p, .welcome p { margin-top: 4px; font-size: 13px; }
	.verdict p:not([class]), .welcome p { color: #a4b5cc; }
	.welcome { padding: clamp(16px, 3vw, 36px); }
	.welcome h2 { font-size: 24px; }
	.welcome p { margin: 8px 0 20px; font-size: 14px; }
	.checks { margin-left: auto; }
	.checks button, .retry, select { color: #c1d3ec; background: #141f2f; border: 1px solid #30425b; border-radius: 8px; padding: 7px 10px; font-size: 13px; }
	.checks button:first-child { padding: 9px; }
	.checks .repair { color: #a7cfff; background: #203955; border-color: #325579; font-weight: 550; }
	.retry { padding: 5px 8px; }
	.checks button:hover, .retry:hover, select:hover { background: #20314a; color: white; border-color: #47658a; }
	button:disabled { opacity: .55; }
	.diagnostics:not(.clear) { grid-template-columns: minmax(0,1fr) minmax(335px,34%); }
	.clear .support { grid-template-columns: repeat(2,minmax(0,1fr)); }
	.panel { font-size: 13px; }
	.panel header { border-bottom: 1px solid #253146; padding: 12px 16px; }
	.panel h2 { color: #e9f1fe; font-weight: 600; font-size: 16px; }
	h2 span { display: inline-block; padding: 1px 6px; background: #1d2b40; border-radius: 5px; font-size: 12px; color: #b9ceed; }
	.panel header a, .details, summary, .group-label a { color: #8dbfff; cursor: pointer; font-size: 13px; }
	.group-label { background: #152030; font-size: 13px; padding: 8px 16px; }
	.group-label span:first-child { color: #e9f1fe; font-weight: 550; }
	.issue { display: flex; align-items: center; gap: 14px; padding: 12px 16px; }
	.issue + .issue { border-top: 1px solid #1f2b3c; }
	.issue:hover { background: #162235; border-radius: 8px; }
	.remedies { max-width: 43%; justify-content: end; }
	.identity { min-width: 0; flex: 1; }
	.event { display: grid; gap: 4px 10px; grid-template-columns: auto 1fr; padding: 10px 14px; }
	.event + .event { border-top: 1px solid #253146; }
	.event span:last-child { grid-column: 1 / -1; }
	@container market (max-width: 1000px) {
		.diagnostics:not(.clear) { grid-template-columns: minmax(0,1fr); }
		.support { grid-template-columns: repeat(2,minmax(0,1fr)); }
	}
	@container market (max-width: 700px) {
		.support, .clear .support { grid-template-columns: minmax(0,1fr); }
		.verdict { padding: 13px; gap: 10px; }
		.headline { flex-basis: 75%; }
		.checks { margin-left: 0; }
		h1 { font-size: 17px; }
		.issue { display: grid; grid-template-columns: auto minmax(0,1fr); gap: 8px; }
		.identity { display: contents; }
		.remedies { grid-column: 1 / -1; max-width: none; justify-content: start; }
	}
	@container market (max-width: 390px) {
		.pulse { width: 32px; height: 32px; }
		.checks { gap: 5px; }
		.checks .repair { font-size: 12px; padding-inline: 6px; }
	}
</style>
