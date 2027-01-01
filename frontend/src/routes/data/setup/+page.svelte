<script lang="ts">
	// Setup: start from a preset. Each shows what it includes and the server's
	// estimate (only bars not already stored count), and one click queues it.
	import { onMount } from 'svelte';
	import { estimateDownloads, startDownloads } from '$lib/api/dataManager';
	import type { DataStream, DownloadEstimateResponse, DownloadRequestItem } from '$lib/api/dataManagerTypes';
	import SectionState from '$lib/components/data-manager/SectionState.svelte';
	import { runAction } from '$lib/components/data-manager/actions';
	import { formatBytes, formatCount, formatDuration, plural, streamLabel } from '$lib/components/data-manager/format';
	import { DM } from '$lib/components/data-manager/links';
	import { loading, settle, slaCensus, type Loadable } from '$lib/stores/dataManager';

	/** Binance USD-M perps in rough order of typical liquidity. */
	const TOP = [
		'BTC', 'ETH', 'SOL', 'XRP', 'DOGE', 'BNB', 'ADA', 'AVAX', 'LINK', 'SUI', 'TRX', 'LTC', 'BCH', 'DOT', 'NEAR', 'HYPE', 'UNI', 'AAVE', 'APT', 'ARB',
		'OP', 'ENA', 'WLD', '1000PEPE', 'INJ', 'TIA', 'SEI', 'FIL', 'ATOM', 'ETC', 'XLM', 'HBAR', 'ONDO', 'TAO', 'RUNE', 'STX', 'ICP', 'JUP', 'WIF', 'FET',
		'RENDER', 'POL', 'ALGO', '1000BONK', 'ORDI', 'PENDLE', 'CRV', 'LDO', 'TON', 'GALA',
	].map((base) => `${base}-USDT`);

	interface Preset {
		id: string;
		name: string;
		summary: string;
		lines: string[];
		items: DownloadRequestItem[];
	}

	function items(symbols: string[], timeframes: string[], streams: DataStream[] = []): DownloadRequestItem[] {
		return symbols.flatMap((symbol) =>
			timeframes.map((timeframe) => ({
				symbol,
				timeframe,
				venue: 'canonical',
				history: { mode: 'all' as const },
				...(streams.length && timeframe === '1h' ? { streams } : {}),
			})),
		);
	}

	const PRESETS: Preset[] = [
		{
			id: 'starter', name: 'Starter',
			summary: 'Enough to build and backtest your first strategies.',
			lines: ['BTC, ETH, SOL perps', '1h · 4h · 1d candles, all history', 'Funding and open interest'],
			items: items(TOP.slice(0, 3), ['1h', '4h', '1d'], ['funding', 'oi']),
		},
		{
			id: 'research', name: 'Research',
			summary: 'A research universe for scanning ideas across markets.',
			lines: ['Top 25 perps · 1h · 4h · 1d, all history', 'Top 10 also 15m and 5m', 'Funding and open interest'],
			items: [...items(TOP.slice(0, 25), ['1h', '4h', '1d'], ['funding', 'oi']), ...items(TOP.slice(0, 10), ['15m', '5m'])],
		},
		{
			id: 'pro', name: 'Pro',
			summary: 'Intraday depth for fast strategies. Large: check the disk estimate.',
			lines: ['Top 50 perps · 1h · 4h · 1d, all history', 'Top 20 also 15m and 5m, top 10 also 1m', 'Funding, open interest and basis'],
			items: [
				...items(TOP.slice(0, 50), ['1h', '4h', '1d'], ['funding', 'oi', 'basis']),
				...items(TOP.slice(0, 20), ['15m', '5m']),
				...items(TOP.slice(0, 10), ['1m']),
			],
		},
	];

	let estimates: Record<string, Loadable<DownloadEstimateResponse>> = Object.fromEntries(PRESETS.map((p) => [p.id, loading<DownloadEstimateResponse>()]));
	let starting = '';
	let started: Record<string, number> = {};

	async function estimate(preset: Preset) {
		estimates = { ...estimates, [preset.id]: loading() };
		const next = await settle(estimateDownloads(preset.items));
		estimates = { ...estimates, [preset.id]: next };
	}
	onMount(() => void Promise.all(PRESETS.map(estimate)));

	function runnableItems(estimate: DownloadEstimateResponse): DownloadRequestItem[] {
		return estimate.estimates.filter(row => !row.blocked && (
			row.new_bars_estimate > 0 || (row.destination === 'canonical' && row.item.streams?.length)
		)).map(row => row.item);
	}

	async function start(preset: Preset) {
		const e = estimates[preset.id]?.data;
		if (starting || !e) return;
		const runnable = runnableItems(e);
		if (!runnable.length) return;
		starting = preset.id;
		const result = await runAction(`Setting up ${preset.name}`, () => startDownloads(runnable), {
			success: (r) => `Queued ${plural(r.jobs.length, 'download')} for ${preset.name}. Progress is in Jobs; you can leave this page.`,
		});
		starting = '';
		if (result) started = { ...started, [preset.id]: result.jobs.length };
	}

	$: stored = $slaCensus.data?.total ?? 0;
	const streamsOf = (preset: Preset) => [...new Set(preset.items.flatMap((i) => i.streams ?? []))];
</script>

<svelte:head><title>Data · Setup | Forven</title></svelte:head>

<div class="data-flow space-y-4" data-testid="data-setup">
	<div>
		<h1 class="text-[22px] font-semibold tracking-[-0.01em] text-sc-ink">Set up data</h1>
		<p class="mt-1 max-w-2xl text-[12px] leading-relaxed text-sc-ink2">
			Choose a preset for backtests, validation and paper trading. Downloads run in the background and the collector keeps the data current. {#if stored}You already have {formatCount(stored)} series. Estimates count only bars that are not stored yet.{/if}
		</p>
	</div>

	<div class="grid gap-4 lg:grid-cols-3">
		{#each PRESETS as preset (preset.id)}
			{@const est = estimates[preset.id]}
			<section class="rounded-md flex flex-col border border-sc-line bg-sc-panel" aria-labelledby="dm-preset-{preset.id}" data-testid="preset-{preset.id}">
				<header class="border-b border-sc-line px-3 py-2">
					<h2 id="dm-preset-{preset.id}" class="text-[16px] font-semibold text-sc-ink">{preset.name}</h2>
					<p class="text-[11px] text-sc-ink2">{preset.summary}</p>
				</header>
				<ul class="space-y-0.5 px-3 py-2 text-[11px] text-sc-ink">
					{#each preset.lines as line}<li>· {line}</li>{/each}
				</ul>
				<p class="px-3 text-[10px] text-sc-ink3">{plural(preset.items.length, 'series', 'series')} of candles{#if streamsOf(preset).length}, plus {streamsOf(preset).map((s) => streamLabel(s).toLowerCase()).join(', ')}{/if}</p>
				<div class="mt-auto border-t border-sc-line px-3 py-2">
					{#if est.status === 'ready' && est.data}
						{@const e = est.data}
						{@const blocked = e.estimates.filter((x) => x.blocked).length}
						{@const nothing = runnableItems(e).length === 0}
						<div class="flex items-baseline justify-between text-[11px]">
							<span class="text-sc-ink3">Download</span>
							<span class="font-mono tabular-nums text-sc-ink">{formatBytes(e.total_bytes)} · about {formatDuration(e.total_seconds)}</span>
						</div>
						<div class="flex items-baseline justify-between text-[10px]">
							<span class="text-sc-ink3">Disk free</span>
							<span class="font-mono tabular-nums {e.total_bytes > e.disk_free_bytes * 0.5 ? 'text-amber-400' : 'text-sc-ink2'}">{formatBytes(e.disk_free_bytes)}</span>
						</div>
						{#if blocked}<p class="mt-1 text-[10px] text-sc-ink2">{plural(blocked, 'series', 'series')} cannot be downloaded (not listed) and will be skipped.</p>{/if}
						{@const warnings = [...new Set([...e.warnings, ...e.estimates.flatMap((x) => x.warnings)])]}
						{#each warnings.slice(0, 3) as warning}<p class="mt-1 text-[10px] text-amber-400">{warning}</p>{/each}
						{#if warnings.length > 3}<p class="mt-1 text-[10px] text-amber-400/70">and {plural(warnings.length - 3, 'more warning')}</p>{/if}
						{#if started[preset.id] != null}
							<p class="mt-2 text-[11px] text-emerald-400">Queued {plural(started[preset.id], 'download')}. <a href="{DM}/jobs" class="underline">See progress</a></p>
						{:else if nothing}
							{#if blocked}
								<p class="mt-2 text-[11px] text-amber-300">No downloads can start for this preset. See the warnings above.</p>
								<button type="button" class="terminal-button mt-2 text-[12px]" on:click={() => estimate(preset)}>Retry estimate</button>
							{:else}
								<p class="mt-2 text-[11px] text-emerald-400">Everything in this preset is already stored.</p>
							{/if}
						{:else}
							<button type="button" class="{preset.id === 'starter' ? 'terminal-button-primary' : 'terminal-button'} mt-2 w-full text-[12px]" disabled={!!starting} on:click={() => start(preset)}>
								{starting === preset.id ? 'Queueing…' : `Set up ${preset.name}`}</button>
						{/if}
					{:else if est.status === 'loading'}
						<p class="text-[11px] text-sc-ink3" aria-busy="true">Estimating size and time…</p>
					{:else}
						<SectionState state={est} what="The estimate" endpoint="POST /api/data/acquire/estimate" rows={1} on:retry={() => estimate(preset)} />
					{/if}
				</div>
			</section>
		{/each}
	</div>

	<p class="text-[11px] text-sc-ink3">Want something specific? <a href="{DM}/get" class="text-sc-ink underline">Get exactly the markets you need</a>, or <a href="{DM}/import" class="text-sc-ink underline">import a file</a>.</p>
</div>
