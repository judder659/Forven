<script lang="ts">
	/** Realized net P&L per UTC day over the last 30 days (teal gains, orange losses). */
	import type { DeskFill } from '$lib/api/desk';
	import { measuredNet } from '$lib/utils/netMeasurement';
	import { fmtDay, fmtUsd, parseTs } from '$lib/utils/tradingDesk/format';
	import { closeCoverage } from '$lib/utils/tradingDesk/stats';

	export let fills: DeskFill[] = [];
	export let now = Date.now();
	export let days = 30;

	const W = 600;
	const H = 150;
	const TOP = 12;
	const BOTTOM = 22;
	const LEFT = 44;
	const DAY = 86_400_000;

	$: end = Math.floor(now / DAY) * DAY;
	$: buckets = (() => {
		const out = Array.from({ length: days }, (_, i) => ({ t: end - (days - 1 - i) * DAY, value: 0, n: 0, measured: 0 }));
		for (const fill of fills) {
			if (String(fill.status).toUpperCase() !== 'CLOSED') continue;
			const closed = parseTs(fill.closed_at);
			if (closed === null) continue;
			const index = Math.floor((Math.floor(closed / DAY) * DAY - out[0].t) / DAY);
			if (index >= 0 && index < days) {
				const net = measuredNet(fill);
				out[index].n += 1;
				if (net !== null) {
					out[index].value += net;
					out[index].measured += 1;
				}
			}
		}
		return out;
	})();
	$: maxAbs = Math.max(1, ...buckets.map((bucket) => bucket.n === bucket.measured ? Math.abs(bucket.value) : 0));
	$: mid = TOP + (H - TOP - BOTTOM) / 2;
	$: half = (H - TOP - BOTTOM) / 2;
	$: barWidth = (W - LEFT) / days;
	$: y = (value: number) => mid - (value / maxAbs) * half;
	$: count = buckets.reduce((sum, bucket) => sum + bucket.n, 0);
	$: coverage = closeCoverage(count, buckets.reduce((sum, bucket) => sum + bucket.measured, 0));
	$: total = coverage || !count ? null : buckets.reduce((sum, bucket) => sum + bucket.value, 0);
	$: summary = coverage || (total === null ? 'No closes' : `total ${fmtUsd(total, { signed: true })}`);
</script>

{#if coverage}
	<p class="text-[12px] text-amber-300">{coverage}. A ? marks days without a complete net result.</p>
{/if}
<svg class="block h-auto w-full overflow-visible" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`Realized P&L per day, last ${days} days, ${summary}`}>
	<line x1={LEFT} x2={W} y1={TOP} y2={TOP} stroke="#1c2026" stroke-width="1" shape-rendering="crispEdges" />
	<line x1={LEFT} x2={W} y1={H - BOTTOM} y2={H - BOTTOM} stroke="#1c2026" stroke-width="1" shape-rendering="crispEdges" />
	<line x1={LEFT} x2={W} y1={mid} y2={mid} stroke="#2a2f38" stroke-width="1" shape-rendering="crispEdges" />
	{#each [maxAbs, 0, -maxAbs] as tick}
		<text x={LEFT - 6} y={y(tick) + 3.5} text-anchor="end" class="fill-sc-ink3 font-plex-mono text-[10.5px]">{fmtUsd(tick, { digits: 0 })}</text>
	{/each}
	{#each buckets as bucket, index}
		{#if bucket.measured < bucket.n}
			<text x={LEFT + (index + 0.5) * barWidth} y={mid - 4} text-anchor="middle" fill="#e7b24a" class="font-plex-mono text-[15px]">
				<title>{fmtDay(bucket.t)} · {closeCoverage(bucket.n, bucket.measured)}</title>?
			</text>
		{:else if bucket.n}
			{@const height = Math.max(1.5, Math.abs(y(bucket.value) - mid))}
			<rect x={LEFT + index * barWidth + 1} y={bucket.value > 0 ? mid - height : bucket.value === 0 ? mid - height / 2 : mid} width={Math.max(1, barWidth - 2)} {height} rx="1.5" fill={bucket.value > 0 ? '#139a9f' : bucket.value === 0 ? '#a7b0bf' : '#e0663f'}>
				<title>{fmtDay(bucket.t)}: {fmtUsd(bucket.value, { signed: true })} over {bucket.n} trade{bucket.n === 1 ? '' : 's'}</title>
			</rect>
		{/if}
	{/each}
	{#each [0, Math.floor(days / 3), Math.floor((2 * days) / 3), days - 1] as index}
		<text x={LEFT + index * barWidth + barWidth / 2} y={H - 6} text-anchor="middle" class="fill-sc-ink3 font-plex-mono text-[10.5px]">{fmtDay(buckets[index]?.t)}</text>
	{/each}
</svg>
