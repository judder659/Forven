<script lang="ts">
	import type { DashboardFunnelStage, PaperSummary, TaskHealth } from '$lib/api/dashboard';
	import { formatUsd } from '$lib/utils/liveDashboard';
	import { coverageNote } from '$lib/utils/netMeasurement';
	import AgentIcon from '../agents/AgentIcon.svelte';

	export let paper: PaperSummary | null = null;
	export let hasFunnel = true;
	export let funnel: DashboardFunnelStage[] = [];
	export let health: TaskHealth | null = null;
	export let healthUnreachable = false;

	// These are current stage counts, not conversion rates or live permissions.
	const buckets = [
		{ label: 'research', color: '#8dbfff', states: ['generated', 'quick_screen', 'researching', 'developing'] },
		{ label: 'gauntlet', color: '#b8a5ff', states: ['backtesting', 'gauntlet'] },
		{ label: 'paper', color: '#62d1ea', states: ['paper', 'paper_trading'] },
		{ label: 'live', color: '#59dabc', states: ['deployed', 'live_graduated'] },
	];

	$: stages = buckets.map(bucket => ({
		...bucket,
		count: funnel.reduce((sum, stage) => sum + (bucket.states.includes(stage.state) ? stage.count : 0), 0),
	}));
	$: totals = paper?.totals;
	$: gap = coverageNote(totals);
	$: net = gap ? null : totals?.realized_pnl_usd;
	$: healthy = !healthUnreachable && health?.status === 'ok';
</script>

<div class="ops" data-testid="ops-footer">
	<section aria-label="Paper trading">
		<header>
			<h2>Paper trading</h2>
			<a href="/paper-trades">Paper trades <AgentIcon name="chevron" size={14} /></a>
		</header>
		{#if totals}
			<p>{totals.session_count} {totals.session_count === 1 ? 'strategy' : 'strategies'} · {totals.open_count} open · {totals.closed_count} closed</p>
			<dl>
				<div>
					<dt>Realized P&amp;L</dt>
					<dd class:gap={!!gap} class:positive={net != null && net > 0} class:negative={net != null && net < 0}>
						{gap || (totals.closed_count === 0 ? 'No closes' : formatUsd(net, true))}
					</dd>
				</div>
				{#if !gap && totals.closed_count > 0 && totals.win_rate_pct != null}
					<div><dt>Win rate</dt><dd>{totals.win_rate_pct.toFixed(1)}%</dd></div>
				{/if}
			</dl>
		{:else}
			<p>Paper summary unavailable.</p>
		{/if}
	</section>

	<section aria-label="Pipeline">
		<header>
			<h2>Pipeline</h2>
			<a href="/lab">The Forge <AgentIcon name="chevron" size={14} /></a>
		</header>
		{#if hasFunnel}
			<div class="track" aria-hidden="true">
				{#each stages as stage}
					{#if stage.count > 0}<i style:flex-grow={stage.count} style:background={stage.color}></i>{/if}
				{/each}
			</div>
			<ul>
				{#each stages as stage}
					<li><i style:background={stage.color}></i>{stage.label} <strong>{stage.count}</strong></li>
				{/each}
			</ul>
		{:else}
			<p>Awaiting pipeline data</p>
		{/if}
	</section>

	<section aria-label="System health">
		<header>
			<h2>System</h2>
			<a href="/diagnostics">Diagnostics <AgentIcon name="chevron" size={14} /></a>
		</header>
		<p class="status" class:healthy class:unavailable={healthUnreachable || (!!health && !healthy)}>
			<i></i>{healthUnreachable ? 'Backend unreachable' : !health ? 'Checking…' : healthy ? 'Healthy' : 'Degraded'}
		</p>
		{#if !healthUnreachable && health}
			{#if health.issues.length}
				<details>
					<summary>{health.issues.length} {health.issues.length === 1 ? 'issue' : 'issues'}</summary>
					{#each health.issues as issue}<p>{issue}</p>{/each}
				</details>
			{/if}
			<a class="schedule" href="/agents?tab=schedules">
				<span>Scheduled jobs</span>
				{#if health.overdue_due_scheduler_jobs != null && health.long_running_scheduler_jobs != null}
					<span>{health.overdue_due_scheduler_jobs} overdue · {health.long_running_scheduler_jobs} long running</span>
				{/if}
			</a>
		{/if}
	</section>
</div>

<style>
	.ops {
		display: grid;
		grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr));
		gap: 16px;
		color: #a4b5cc;
		font-size: 13px;
		line-height: 1.5;
		font-variant-numeric: tabular-nums;
		overflow-wrap: anywhere;
	}
	section { padding: clamp(14px, 1.6vw, 20px); border: 1px solid #253146; border-radius: 14px; background: #101824; min-width: 0; }
	header, dl, li, a, .track, .status { display: flex; align-items: center; }
	header { justify-content: space-between; flex-wrap: wrap; gap: 6px 14px; margin-bottom: 14px; }
	h2 { font-size: 16px; font-weight: 600; color: #e9f1fe; }
	a, summary { color: #8dbfff; cursor: pointer; gap: 4px; }
	a:hover, summary:hover { color: #c7e2ff; }
	dl { gap: 8px 24px; flex-wrap: wrap; margin-top: 12px; }
	dt { font-size: 12px; }
	dd { color: #e9f1fe; font-weight: 550; font-size: 18px; }
	.positive, .healthy { color: #59dabc; }
	.negative { color: #ff99a6; }
	.gap { font-size: 14px; color: #c6d4e7; }
	.track { height: 8px; background: #24324a; gap: 3px; border-radius: 5px; overflow: hidden; margin: 19px 0 13px; }
	.track i { height: 100%; }
	ul { display: grid; grid-template-columns: 1fr 1fr; gap: 5px 22px; }
	li { gap: 7px; text-transform: capitalize; }
	li i, .status i { flex: none; width: 7px; height: 7px; border-radius: 50%; }
	li strong { margin-left: auto; color: #e9f1fe; font-size: 14px; font-weight: 550; }
	.status { gap: 8px; font-weight: 500; font-size: 14px; }
	.status i { background: currentColor; }
	.unavailable { color: #efbc77; }
	details { margin-top: 6px; }
	details p { margin-top: 5px; }
	.schedule { margin-top: 12px; padding-top: 10px; border-top: 1px solid #253146; justify-content: space-between; flex-wrap: wrap; }
	.schedule span:last-child { color: #a4b5cc; font-size: 12px; }
</style>
