<script lang="ts">
	import type { PaperObservation } from '$lib/api/researchPortfolio';
	import { label, timestamp } from '../missions/display';

	export let report: PaperObservation;
	$: metrics = report.metrics;
	const percent = (value: number | null) => value == null ? 'Unavailable' : (value * 100).toFixed(2) + '%';
	const points = (value: number) => (value * 100).toFixed(3) + ' pp';
	const route = { brain: 'Research question', risk: 'Risk Manager · check now', operator: 'Operator · data check' };
</script>

<section class="terminal-card grid min-w-0 gap-3 p-4" aria-label="Paper observations">
	<header class="grid gap-1">
		<h3 class="text-base font-semibold text-sc-ink">{report.start.slice(0, 10)} to {report.end.slice(0, 10)} · UTC</h3>
		<p class="text-xs text-sc-ink3">Ends before midnight on the second date · {report.metric_version}</p>
		<p>{report.summary}</p>
	</header>
	{#each report.issues as issue}
		<div class="grid gap-1 border-l-2 border-sc-line2 pl-3">
			<p class="text-xs text-sc-ink3">{route[issue.route]}</p>
			<h4 class="font-medium text-sc-ink">{issue.title}</h4>
			<p>{issue.evidence}</p>
			<p>{issue.test}</p>
		</div>
	{/each}
	{#if report.limitations.length}
		<ul class="grid gap-1 text-[#e7b24a]">{#each report.limitations as reason}<li>{reason}</li>{/each}</ul>
	{:else}
		<p>Complete paper inputs for the recorded week. Short samples can still move together by chance.</p>
	{/if}
	<details>
		<summary class="cursor-pointer py-2 font-medium text-sc-ink">Coverage and exposure</summary>
		<div class="grid gap-2">
			{#each Object.entries(metrics.coverage) as [id, item]}
				<p>{id} · {item.market} · {item.half_days}/14 half-days · {item.trades} closes · Last mark {timestamp(item.last_mark)}</p>
			{/each}
			<p>Gross share across {metrics.exposure.samples} exposed hours. {metrics.exposure.reason ?? ''}</p>
			{#each [metrics.exposure.markets, metrics.exposure.sides] as shares}
				{#if shares}<p>{Object.entries(shares).map(([name, v]) => name + ' ' + percent(v)).join(' · ')}</p>{/if}
			{/each}
			<p>{metrics.regimes.reason ?? 'Regimes recorded at the time of the signal'}</p>
			{#each Object.entries(metrics.regimes.opportunities) as [key, n]}
				<p>{label(key)} · {n} opportunities · {metrics.regimes.entries[key] ?? 0} entries</p>
			{/each}
		</div>
	</details>
	<details>
		<summary class="cursor-pointer py-2 font-medium text-sc-ink">Overlap and change from the preceding week</summary>
		<div class="grid gap-2">
			{#each metrics.pairs as pair}
				<p>{pair.members.join(' and ')} · {pair.samples} matched half-days across {pair.days} days.
					{#if pair.reason}{pair.reason}
					{:else}Correlation {pair.correlation?.toFixed(2)} · Same-side overlap {percent(pair.same_side_overlap)} ·
						{pair.shared_loss_days} shared loss days · {pair.common_drawdown_days} common drawdown days.
					{/if}
				</p>
			{/each}
			{#each Object.entries(metrics.expectations) as [id, item]}
				<p>{id} · {#if 'reason' in item}{item.reason}
					{:else}Prior net {percent(item.expected_net)} ({item.reference_trades} closes) · This week {percent(item.observed_net)} ({item.observed_trades} closes){/if}</p>
			{/each}
		</div>
	</details>
	{#each [
		{ title: 'Simulate portfolio changes', scenarios: metrics.scenarios },
		{ title: 'Compare new paper admissions', scenarios: metrics.admission_replay },
	] as { title, scenarios }}
		{#if scenarios}
			<details>
				<summary class="cursor-pointer py-2 font-medium text-sc-ink">{title}</summary>
				{#if scenarios.available}
					{#if scenarios.control && scenarios.admitted_at}
						<p>Control · {scenarios.control.join(', ')}. Compare each newly admitted strategy separately over the same seven days. The observed book stays unchanged.</p>
						{#each Object.entries(scenarios.admitted_at) as [id, at]}
							<p>{id} entered paper on {timestamp(at)}</p>
						{/each}
					{/if}
					<p>{scenarios.assumptions} {scenarios.review}</p>
					{#if scenarios.alternatives}<p>{scenarios.alternatives}</p>{/if}
					{#each Object.entries(scenarios.standalone) as [id, item]}
						<p>{id} alone · {percent(item.net)} net · {item.drawdown_days} drawdown days</p>
					{/each}
					<div class="mt-3 grid gap-2 sm:grid-cols-2">
						{#each scenarios.rows as row}
							<div class="grid min-w-0 gap-1 rounded border border-sc-line2 p-3">
								<h4 class="font-medium text-sc-ink">{row.remove.length ? 'Exclude ' + row.remove.join(' and ') : row.add ? '' : scenarios.control ? 'Keep control' : 'Keep all'}{row.add ? ' Add ' + row.add : ''}</h4>
								<p>Net {percent(row.net)} · Change {points(row.delta)} · Peak drawdown {percent(row.max_drawdown)}</p>
								{#if row.shared_loss_days != null}<p>Shared loss days · {row.shared_loss_days}</p>{/if}
								<p>Change when omitting one day · {row.leave_one_day_out_delta.map(points).join(' to ')}</p>
								<p>Lost coverage · {row.lost_coverage.join(', ') || 'None'}</p>
								{#if row.added_coverage.length}<p>Added coverage · {row.added_coverage.join(', ')}</p>{/if}
							</div>
						{/each}
					</div>
				{:else}
					<p>{scenarios.reason}</p>
				{/if}
			</details>
		{/if}
	{/each}
</section>
