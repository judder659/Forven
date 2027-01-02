<script lang="ts">
	import type { SettingsReport } from '$lib/api/researchMissions';
	import { count, matchedStarts, measure, money, signed } from './display';

	export let result: SettingsReport;
	$: starts = matchedStarts(result);
</script>

{#if result.worker_policy?.mode === 'headless' && result.resources}
	<p class="text-sm text-sc-ink">
		One Strategy Developer ran one idea at a time on a host with {count(result.resources.host_slots)} slots.
		The limit counts queued and running ideas together. The scheduler checked for room every {count(result.resources.tick_minutes)} minutes.
	</p>
	<p class="text-xs text-sc-ink">
		All four queues were used during development. The confirmation workload checks repeatability on familiar queues.
		Independent confirmation requires new workloads.
	</p>
	{#if starts}
		<p class="text-sm text-sc-ink">
			With the higher limit, {count(starts.earlier)} {starts.earlier === 1 ? 'job' : 'jobs'} started earlier, {count(starts.same)} at the same time and {count(starts.later)} later.
			<span class="text-xs text-sc-ink3">Queue wait starts at admission. Admitting a job sooner can increase its recorded wait without delaying its start.</span>
		</p>
	{/if}
{:else}
	<p class="text-sm text-[#e7b24a]">
		Historical simulation. This version assumed every admitted idea could run in parallel.
		Its results do not measure the single-worker queue.
	</p>
{/if}
<p class="text-xs text-sc-ink3">
	Both settings ran once on each of four simulated queues. The order alternated.
	Each section combines two queues, and each queue must pass separately. A valid result can rule an idea out.
	Rates measure work per active hour until the queue emptied. The daily cap stayed the same.
</p>
{#each [result.primary, result.confirmation] as pair, index}
	<section class="grid min-w-0 gap-2 rounded-md border border-sc-line2 bg-sc-bg p-3" aria-label={index ? 'Confirmation workload' : 'Primary workload'}>
		<header class="flex flex-wrap items-baseline justify-between gap-1">
			<h5 class="text-sm font-medium text-sc-ink">{index ? 'Confirmation workload' : 'Primary workload'}</h5>
			<span>Change per hour · <strong class="font-plex-mono font-medium text-sc-ink">{signed(pair.gain_pct, '%')}</strong></span>
		</header>
		<div class="grid min-w-0 gap-2 sm:grid-cols-2">
			{#each [pair.baseline, pair.variant] as side, trial}
				<div class="min-w-0 border-t border-sc-line pt-2">
					<p class="text-xs text-sc-ink3">{trial ? 'Trial' : 'Control'} · Admission limit {count(side.effective_limit)}</p>
					<p><strong class="font-plex-mono text-lg font-medium text-sc-ink">{measure(side.valid_per_hour)}</strong> valid results / hour</p>
					<p class="text-xs">{count(side.valid)} distinct valid results{side.elapsed_min == null ? '' : ' in ' + count(side.elapsed_min) + ' minutes'}</p>
					{#if side.peak_running != null && side.peak_queued != null}
						<p class="text-xs">Peak after dispatch · {count(side.peak_running)} running · {count(side.peak_queued)} waiting</p>
					{/if}
				</div>
			{/each}
		</div>
		<details class="min-w-0 text-xs">
			<summary class="cursor-pointer py-1 text-sc-accent">Cost, scan delay and wasted work</summary>
			<p class="mb-2 text-sc-ink3">Costs and timing are modeled. Scan delay is the worst repeat’s 95th-percentile wait before a scan starts.</p>
			{#if pair.repeat_gains_pct?.length}
				<p class="mb-2">Change per repeat · {pair.repeat_gains_pct.map(gain => signed(gain, '%')).join(' · ')}</p>
			{/if}
			<div class="grid min-w-0 gap-2 sm:grid-cols-2">
				{#each [pair.baseline, pair.variant] as side, trial}
					<div class="min-w-0">
						<h6 class="font-medium text-sc-ink">{trial ? 'Trial' : 'Control'} · Admission limit {count(side.effective_limit)}</h6>
						<dl class="grid min-w-0 grid-cols-[minmax(0,1fr)_minmax(0,auto)] gap-x-2 gap-y-1">
							<dt>Cost per valid result</dt><dd>{side.cost_per_valid_microusd == null ? 'Unavailable' : money(side.cost_per_valid_microusd)}</dd>
							<dt>Scan delay</dt><dd>{measure(side.scan_p95_ms, ' ms')}</dd>
							{#if side.claims != null}
								<dt>Tasks claimed</dt><dd>{count(side.claims)}</dd>
								<dt>Longest queue wait</dt><dd>{measure(side.max_queue_wait_min, ' min')}</dd>
							{/if}
							<dt>Failures</dt><dd>{count(side.failures)}</dd>
							<dt>Duplicates</dt><dd>{count(side.duplicates)}</dd>
							{#if side.valid_rejections != null}
								<dt>Ideas ruled out</dt><dd>{count(side.valid_rejections)}</dd>
							{/if}
							<dt>Peak ideas in progress</dt><dd>{count(side.peak_in_flight)}</dd>
						</dl>
					</div>
				{/each}
			</div>
		</details>
	</section>
{/each}
<p class="text-xs">
	{#if result.rollback_verified}
		The control setting was restored in the test environment.
	{:else}
		<span class="text-[#e7b24a]">Restoring the control setting could not be verified.</span>
	{/if}
	Actual costs, timing and results on your profile could differ.
</p>
