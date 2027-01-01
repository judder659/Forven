<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import type { AgentFleet, AgentYield } from '$lib/api/agentsHub';
	import { candidateSeries, runSeries, sparkPath } from '$lib/utils/agentsHub/output';

	export let fleet: AgentFleet;
	export let produced: AgentYield | null;
	export let error: string | null = null;
	export let loading = false;

	const dispatch = createEventDispatcher<{ runs: void; yield: void }>();
	const metrics = [
		{ label: 'Agent runs', color: '#7cb6ff', icon: 'M2 12h5l3.5-9 4 18 3-9H22', hint: 'Finished runs for roster agents, including Brain cycles.' },
		{ label: 'Candidates', color: '#b397ff', icon: 'M9 3h6m-5 0v7l-6 9q-.8 2 2 2h12q2.8 0 2-2l-6-9V3M7.5 14.5Q10 13 12 14.5t4.5 0', hint: 'Strategies created by agents in this window.' },
		{ label: 'To gauntlet', color: '#58dfc1', icon: 'M4 5a2 2 0 0 1 2-2h14v15H6a2 2 0 0 0 0 4h14M4 5v15M9 8h6M9 12h4', hint: 'Candidates that reached the gauntlet or beyond, by creation time.' },
		{ label: 'To paper', color: '#ffb876', icon: 'm12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5m-9 5v10', hint: 'Candidates that reached paper or beyond, by creation time.' }
	];
	// Fleet and yield arrive independently, especially after switching windows.
	$: days = fleet.window === '7d' ? 7 : 1;
	$: bucketSeconds = fleet.bucket_seconds;
	$: cohorts = produced && produced.days === days ? candidateSeries(produced, bucketSeconds) : [];
	$: series = [runSeries(fleet), ...cohorts];
</script>

<article data-testid="research-output" aria-busy={loading}>
	<header>
		<h2>Research output</h2>
		<span>{days === 7 ? 'Last 7 days' : 'Last 24 hours'}</span>
	</header>
	<div class="metrics">
		{#each metrics as metric, i (metric.label)}
			{@const data = series[i]}
			{@const path = data && sparkPath(data.points)}
			<button
				type="button"
				style:--tone={metric.color}
				on:click={() => i === 0 ? dispatch('runs') : dispatch('yield')}
				title={metric.hint}
				aria-label={`${metric.label} · ${data?.total ?? 'Unavailable'}. ${metric.hint}`}
			>
				<span class="label">
					<svg aria-hidden="true" width="15" height="15" viewBox="0 0 24 24" stroke="var(--tone)" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
						<path d={metric.icon} />
					</svg>
					{metric.label}
					<span class="period">{fleet.window}</span>
				</span>
				<span class="value">
					<strong>{data?.total.toLocaleString('en-US') ?? '—'}</strong>
					{#if path}
						<svg class="spark" aria-hidden="true" viewBox="0 0 100 34" preserveAspectRatio="none">
							<defs>
								<linearGradient id={'research-output-' + i} x1="0" y1="0" x2="0" y2="1">
									<stop stop-color="var(--tone)" stop-opacity=".28" />
									<stop offset="1" stop-color="var(--tone)" stop-opacity="0" />
								</linearGradient>
							</defs>
							<path d={path + 'L100 34H0Z'} fill={`url(#research-output-${i})`} />
							<path d={path} stroke="var(--tone)" fill="none" stroke-linejoin="round" stroke-linecap="round" stroke-width="1.65" vector-effect="non-scaling-stroke" />
						</svg>
					{/if}
				</span>
			</button>
		{/each}
	</div>
	{#if error}
		<p role="status">{cohorts.length ? 'Showing earlier strategy data. ' : ''}{error}</p>
	{/if}
</article>

<style>
	article {
		display: flex;
		flex-direction: column;
		height: 100%;
		min-width: 0;
		padding: 16px 8px 8px;
		border: 1px solid #253146;
		border-radius: 14px;
		background: linear-gradient(125deg, #111a28, #0e1521);
		color: #e9f1fe;
		font-variant-numeric: tabular-nums;
	}
	header {
		display: flex;
		justify-content: space-between;
		align-items: center;
		gap: 8px;
		border-bottom: 1px solid #253146;
		margin: 0 8px;
		padding-bottom: 13px;
	}
	h2 { font-size: 16px; font-weight: 600; letter-spacing: -.32px; line-height: 1.3; }
	header span, p { font-size: 12px; color: #9cadc6; }
	p { margin: 8px; overflow-wrap: anywhere; }
	.metrics { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); flex: 1; align-items: center; }
	button { padding: 10px 8px; text-align: left; border-radius: 8px; }
	button:hover { background: #1a273b; }
	button:hover .label { color: white; }
	.label, .value { display: flex; align-items: center; gap: 6px; }
	.label { font-size: 13px; color: #adbed4; }
	.period { display: none; margin-left: auto; font-size: 11px; color: #91a6c3; }
	.value { justify-content: space-between; margin-top: 8px; }
	strong { font-weight: 500; letter-spacing: -1px; font-size: 26px; line-height: 1.2; }
	.spark { width: 55%; height: 32px; max-width: 125px; min-width: 0; overflow: visible; }
	@container dashboard (681px <= width < 1050px) {
		article { padding: 16px 0; }
		header { display: none; }
		.metrics { grid-template-columns: repeat(4, minmax(0, 1fr)); }
		button { padding: 0 12px; border-radius: 0; }
		button + button { border-left: 1px solid #253146; }
		.period { display: inline; }
		.label { font-size: 12px; }
		strong { font-size: 24px; }
	}
	@container dashboard (width < 360px) {
		.label { font-size: 12px; }
		strong { font-size: 22px; }
	}
</style>
