<script lang="ts">
	import type { Comparison, ResearchArm } from '$lib/api/portfolio';
	import { count, usd, viewLink } from './display';

	export let report: Comparison;
	export let selected: string;
	export let names: Record<string, string>;
	let higher = false;
	let index = -1;

	const toDate = (day: number) => new Date(day * 86400000).toISOString().slice(0, 10);
	const clean = (path: ResearchArm) => count(path.gaps) === 0 && !!path.cumulative_usd;
	$: comparison = report.comparison;
	$: other = selected === comparison.benchmark ? comparison.primary : comparison.benchmark;
	$: paths = higher ? report.adverse : report.arms;
	$: left = paths.find(p => p.arm === selected);
	$: right = paths.find(p => p.arm === other);
	$: first = Math.floor(Number(report.standards?.evaluation_ms ?? report.from_ms) / 86400000);
	$: days = Array.from({ length: comparison.days }, (_, n) => first + n);
	$: series = left && right && clean(left) && clean(right) && comparison.daily_gain_usd != null
		? [left, right].map(p => ({ ...p, points: days.map(d => p.cumulative_usd?.[d]) })) : [];
	$: available = days.length && series.length === 2 && series.every(s => s.points.every(v => v != null && Number.isFinite(Number(v))));
	$: values = series.flatMap(s => s.points.map(Number));
	$: high = Math.max(0, ...values);
	$: low = Math.min(0, ...values);
	$: current = index < 0 || index >= days.length ? days.length - 1 : index;
	$: day = days[current];
	$: x = (n: number) => days.length === 1 ? 400 : 800 * n / (days.length - 1);
	$: y = (amount: number) => high === low ? 72 : 10 + 124 * (high - amount) / (high - low);
</script>

<section aria-label="Cumulative replay results" class="min-w-0 rounded-md border border-sc-line p-3">
	<header class="flex flex-wrap items-center justify-between gap-2">
		<div>
			<h4 class="text-sm font-semibold text-sc-ink">Cumulative simulated P&amp;L</h4>
			<p>After fees and funding, excluding transfers and operating costs. Each point is the last observation that day.</p>
		</div>
		<div class="flex rounded border border-sc-line2 p-0.5">
			{#each [false, true] as expensive}
				<button aria-pressed={higher === expensive} on:click={() => higher = expensive}
					class="min-h-9 rounded px-3 {higher === expensive ? 'bg-sc-raise text-sc-ink' : 'hover:bg-sc-hover'}">
					{expensive ? 'Higher fees' : 'Base fees'} · {expensive ? report.adverse_fee_bps : report.fee_bps} bps
				</button>
			{/each}
		</div>
	</header>
	{#if available}
		<div class="mt-4 grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(16rem,0.42fr)]">
			<div class="min-w-0">
				<div class="grid grid-cols-[auto_minmax(0,1fr)] gap-x-2 text-xs tabular-nums">
					<div class="flex h-36 flex-col justify-between py-px" aria-hidden="true">
						{#if high !== low}
							<span>{usd(high)}</span><span>{usd(low)}</span>
						{:else}
							<span class="my-auto">{usd(0)}</span>
						{/if}
					</div>
					<div class="min-w-0">
						<div class="relative mx-2 h-36">
							<svg class="h-full w-full overflow-visible" viewBox="0 0 800 144" preserveAspectRatio="none" aria-hidden="true">
								{#each [10, 72, 134] as level}
									<line x1="0" x2="800" y1={level} y2={level} stroke="#253246" vector-effect="non-scaling-stroke" />
								{/each}
								<line x1="0" x2="800" y1={y(0)} y2={y(0)} stroke="#8292ab" stroke-dasharray="2 4" vector-effect="non-scaling-stroke" />
								{#each series as item, n}
									<polyline fill="none" stroke={n === 0 ? '#85b6ff' : '#fbbf24'} stroke-width="2" vector-effect="non-scaling-stroke"
										stroke-dasharray={n === 0 ? undefined : '6 4'} points={item.points.map((v, i) => x(i)+','+y(Number(v))).join(' ')} />
								{/each}
							</svg>
							<div aria-hidden="true" class="pointer-events-none absolute inset-y-0 border-l border-sc-ink3" style:left={x(current)/8+'%'}></div>
							{#each series as item, n}
								<span aria-hidden="true" class="pointer-events-none absolute h-2.5 w-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-sc-panel {n === 0 ? 'bg-sc-accent' : 'bg-amber-400'}"
									style:left={x(current)/8+'%'} style:top={y(Number(item.points[current]))+'px'}></span>
							{/each}
						</div>
						{#if days.length > 1}
							<input class="block h-8 w-full cursor-pointer accent-sc-accent" type="range" min="0" max={days.length-1}
								value={current} aria-label="Inspect UTC day" aria-valuetext={toDate(day)}
								on:input={event => index = event.currentTarget.valueAsNumber} />
							<div class="flex flex-wrap justify-between"><span>{toDate(first)}</span><span>{toDate(days[days.length - 1])}</span></div>
						{/if}
					</div>
				</div>
			</div>
			<div class="grid content-start gap-2">
				<div aria-live="polite" class="grid gap-2 tabular-nums">
					<p class="font-semibold text-sc-ink">{toDate(day)} UTC</p>
					{#each series as item, n}
						<div class="border-t border-sc-line pt-2">
							<div class="flex flex-wrap justify-between gap-x-2">
								<span class="flex items-center gap-1.5">
									<span aria-hidden="true" class="block w-5 border-t-2 {n === 0 ? 'border-sc-accent' : 'border-dashed border-amber-400'}"></span>
									{names[item.arm]}
								</span>
								<b class="text-sc-ink">{usd(item.points[current])}</b>
							</div>
							<p class="mt-0.5 text-xs">Day change {usd(item.daily_usd[day])}</p>
						</div>
					{/each}
				</div>
				{#if left?.run_id}
					<a class="inline-flex min-h-9 items-center text-sc-accent hover:underline"
						href={viewLink('decisions', {mode: report.mode, run_id: left.run_id, day: toDate(day)})}>Inspect this day’s decisions →</a>
				{/if}
			</div>
		</div>
	{:else}
		<p class="mt-3 border-l-2 border-amber-400 pl-3">The selected methods need a complete daily record to draw this comparison.</p>
	{/if}
</section>
