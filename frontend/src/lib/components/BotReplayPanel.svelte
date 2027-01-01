<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import {
		getBotReplay,
		listBotReplays,
		startBotReplay,
		type BotConfig,
		type BotReplay
	} from '$lib/api';
	import { watchReplay } from '$lib/api/botReplayWatch';
	import EquityChart from '$lib/components/EquityChart.svelte';

	export let bot: BotConfig;

	const DAY_CHOICES = [7, 14, 30, 90, 180, 365];
	const INPUT_LABELS: Record<string, string> = {
		funding: 'funding',
		open_interest: 'open interest',
		strategy_signals: 'strategy signals', higher_timeframe: 'higher timeframe', ai_approval: 'AI approval'
	};

	$: usesAi = !bot.bot_type || bot.bot_type === 'ai';
	// AI replays cost a call per candle, so they start shorter.
	let days = !bot.bot_type || bot.bot_type === 'ai' ? 14 : 90;
	let starting = false;
	let startError: string | null = null;
	let shiftedNote: string | null = null;
	let history: BotReplay[] = [];
	let current: BotReplay | null = null;
	let disposed = false;
	let historyRequest = 0;
	let historyError = '';
	let loading = true;
	let selected = '';
	let readError = '';
	let reading = false;
	$: active = current?.status === 'running' || history.some(h => h.status === 'running');
	$: blocked = starting || reading || loading || active || !!historyError || !!readError;
	const watch = watchReplay<BotReplay>(getBotReplay, item => {
		if (item.bot_id !== bot.id) throw new Error('This replay belongs to a different bot. Refresh the list.');
		current = item;
		reading = false;
		if (item.status !== 'running') {
			if (!history.some(h => h.id === item.id && h.status === item.status)) void loadHistory();
			return false;
		}
		return true;
	}, message => {
		readError = message;
		reading = false;
	});


	function fmtPct(v: number | null | undefined): string {
		if (v == null) return '—';
		return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;
	}
	function fmtUsd(v: number | null | undefined): string {
		if (v == null) return '—';
		return `${v < 0 ? '-' : ''}$${Math.abs(v).toFixed(2)}`;
	}
	function tone(v: number | null | undefined): string {
		if (v == null || v === 0) return 'text-sc-ink';
		return v > 0 ? 'text-emerald-400' : 'text-red-400';
	}
	function day(ts: string | null | undefined): string {
		return ts ? ts.slice(0, 10) : '—';
	}

	async function loadHistory(selectLatest = false) {
		const request = ++historyRequest;
		historyError = '';
		loading = true;
		try {
			const rows = await listBotReplays(bot.id, 10);
			if (disposed || request !== historyRequest) return;
			history = rows;
			const pending = rows.find(row => row.status === 'running');
			const next = pending ?? (selectLatest ? rows[0] : undefined);
			if (next && (selectLatest || next.id !== selected)) open(next.id);
		} catch (e) {
			if (request === historyRequest) historyError = e instanceof Error ? e.message : 'Could not load replays.';
		} finally {
			if (request === historyRequest) loading = false;
		}
	}

	function open(id: string) {
		if (disposed) return;
		if (selected !== id) shiftedNote = null;
		selected = id;
		startError = null;
		readError = '';
		current = null;
		reading = true;
		void watch.open(id);
	}

	async function run() {
		if (blocked) return;
		startError = null;
		shiftedNote = null;
		starting = true;
		try {
			const started = await startBotReplay(bot.id, { days });
			if (disposed) return;
			selected = started.id;
			if (started.shifted_for_holdout) {
				shiftedNote = `Your research holdout keeps recent candles back, so this replay runs ${day(started.window_start)} to ${day(started.window_end)}.`;
			}
			open(started.id);
		} catch (e) {
			if (disposed) return;
			// The POST may have succeeded before the connection dropped.
			// Inspect saved work before allowing another potentially paid run.
			await loadHistory(true);
			startError = e instanceof Error ? e.message : String(e);
		} finally {
			starting = false;
		}
	}

	onMount(() => { void loadHistory(true); });
	onDestroy(() => {
		disposed = true;
		historyRequest++;
		watch.stop();
	});
</script>

<div class="min-w-0 space-y-4 p-4 [overflow-wrap:anywhere]">
	<div class="rounded-md border border-sc-line bg-sc-raise/40 p-4">
		<div class="mb-1 text-sm font-semibold text-sc-ink">Replay this bot on past candles</div>
		<p class="mb-3 text-[12px] text-sc-ink3">
			The bot decides at each candle close and fills at the next open, with fees and slippage. Nothing is
			traded. Returns reflect the bot’s fixed daily funding rate and exclude AI provider charges. Replays stop where your research holdout begins, so they never see held-back data.
			{#if usesAi}Each candle can use one AI call, up to 1,000 per replay. Matching cached answers are reused.{:else if bot.bot_type === 'signal' && bot.rule_params?.ai_approval}
				This replay follows signals without AI approval. It cannot be ranked as a complete run.
			{:else}Rule replays use no AI calls.{/if}
		</p>
		<div class="flex flex-wrap items-end gap-3">
			<label class="text-[12px] text-sc-ink2">
				<span class="mb-1 block font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Window</span>
				<select bind:value={days} class="terminal-input w-auto text-[12px]">
					{#each DAY_CHOICES as d}
						<option value={d}>Last {d} days</option>
					{/each}
				</select>
			</label>
			<button
				class="rounded bg-sc-ink px-3 py-1.5 text-[12px] font-semibold text-sc-panel disabled:opacity-50"
				on:click={run}
				disabled={blocked}
			>
				{starting ? 'Starting…' : active ? 'Replaying…' : loading || reading ? 'Checking…' : 'Run replay'}
			</button>
		</div>
		{#if historyError}
			<p role="alert" class="mt-2 text-xs text-red-400">{historyError} <button class="underline" on:click={() => loadHistory(true)}>Retry history</button></p>
		{/if}
		{#if readError}
			<p role="alert" class="mt-2 text-xs text-red-400">{readError} <button class="underline" on:click={() => open(selected)}>Retry status</button></p>
		{/if}
		{#if startError}<p role="alert" class="mt-2 text-[12px] text-red-400">{startError} Check the run history before retrying.</p>{/if}
		{#if shiftedNote}<p class="mt-2 text-[12px] text-amber-400">{shiftedNote}</p>{/if}
	</div>

	{#if current}
		{#if current.status === 'running'}
			<div class="py-6 text-center text-sm text-sc-ink3">
				Replaying {day(current.window_start)} to {day(current.window_end)}…
			</div>
		{:else if current.status === 'failed'}
			<div class="rounded-md border border-red-500/30 bg-red-500/10 p-3 text-[12px] text-red-300">
				{current.error || 'The replay failed. Check inputs or choose a shorter window.'}
				<a href="/data" class="underline">Check data</a>
			</div>
		{:else if current.summary}
			{@const s = current.summary}
			{@const coin = s.benchmark_symbol?.split('/')[0] ?? 'Benchmark'}
			<div class="text-[12px] text-sc-ink3">
				{day(current.window_start)} to {day(current.window_end)} · {s.timeframe ?? bot.timeframe} candles ·
				{(s.pairs ?? []).join(', ')} · fees {s.fee_bps} bps, slippage {s.slippage_bps} bps a side
			</div>
			<p class="m-0 text-xs text-sc-ink2">
				{#if s.funding_usd != null && s.funding_rate_bps_per_day != null}
					Funding {fmtUsd(s.funding_usd)} at {s.funding_rate_bps_per_day} bps/day. Negative amounts are credits.
				{:else}
					This report has no verified funding figure. Replay the current settings to measure it.
				{/if}
				AI provider charges are excluded.
			</p>
			{#if s.coverage_warning || s.coverage_complete === false || s.missing_pairs?.length}
				<div class="rounded-md border border-amber-500/30 bg-amber-500/10 p-2 text-xs text-amber-400">
					{s.coverage_warning || 'Incomplete candle coverage. Choose a shorter window or load missing data.'}
					<a href="/data" class="underline">Check data</a>
				</div>
			{:else if s.coverage_complete == null}
				<p class="text-xs text-amber-400">Candle coverage was not recorded for this replay.</p>
			{/if}
			{#if s.ended_early}
				<div class="rounded-md border border-amber-500/30 bg-amber-500/10 p-2 text-[12px] text-amber-300">{s.ended_early}</div>
			{/if}
			{#if s.missing_pairs?.length}
				<div class="text-[12px] text-amber-400">No stored candles for {s.missing_pairs.join(', ')}, so they were left out.</div>
			{/if}
			{#if s.inputs_not_replayed?.length}
				<div class="text-[12px] text-sc-ink3">
					Incomplete replay. Missing inputs — {s.inputs_not_replayed.map((i) => INPUT_LABELS[i] ?? i).join(', ')}.
				</div>
			{/if}
			{#if s.note}<div class="text-[12px] text-sc-ink3">{s.note}</div>{/if}
			{@const showAiCalls = usesAi || s.ai_calls > 0 || s.ai_cached > 0}
			<div class="grid grid-cols-2 gap-px rounded-md border border-sc-line bg-sc-raise {showAiCalls ? 'sm:grid-cols-4 lg:grid-cols-7' : 'sm:grid-cols-3 lg:grid-cols-6'}">
				<div class="bg-sc-panel px-3 py-2">
					<div class="font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Return</div>
					<div class="text-base font-bold {tone(s.return_pct)}">{fmtPct(s.return_pct)}</div>
				</div>
				<div class="bg-sc-panel px-3 py-2">
					<div class="font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">vs {coin} hold</div>
					<div class="text-base font-bold {tone(s.excess_return_pct)}">{fmtPct(s.excess_return_pct)}</div>
					<div class="text-[11px] text-sc-ink3">{coin} {fmtPct(s.benchmark_return_pct)}</div>
				</div>
				<div class="bg-sc-panel px-3 py-2">
					<div class="font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Max drawdown</div>
					<div class="text-base font-bold text-sc-ink">{s.max_drawdown_pct == null ? '—' : s.max_drawdown_pct.toFixed(2) + '%'}</div>
				</div>
				<div class="bg-sc-panel px-3 py-2">
					<div class="font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Trades</div>
					<div class="text-base font-bold text-sc-ink">{s.closed_trades}</div>
					<div class="text-[11px] text-sc-ink3">{s.win_rate != null ? `${(s.win_rate * 100).toFixed(0)}% won` : 'none'}</div>
				</div>
				<div class="bg-sc-panel px-3 py-2">
					<div class="font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Profit factor</div>
					<div class="text-base font-bold text-sc-ink">{s.profit_factor != null ? s.profit_factor.toFixed(2) : '—'}</div>
				</div>
				<div class="bg-sc-panel px-3 py-2">
					<div class="font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">P&L</div>
					<div class="text-base font-bold {tone(s.pnl_usd)}">{fmtUsd(s.pnl_usd)}</div>
					<div class="text-[11px] text-sc-ink3">fees {fmtUsd(s.fees_usd)}</div>
				</div>
				{#if showAiCalls}
					<div class="bg-sc-panel px-3 py-2">
						<div class="font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">AI calls</div>
						<div class="text-base font-bold text-sc-ink">{s.ai_calls}</div>
						<div class="text-[11px] text-sc-ink3">{s.ai_cached ? `${s.ai_cached} reused` : 'all new'}</div>
					</div>
				{/if}
			</div>
			{#if (current.curve?.length ?? 0) >= 2}
				<EquityChart data={current.curve ?? []} benchmarkData={current.benchmark ?? null} benchmarkTitle="{coin} hold" height={240} />
			{/if}
			{#if current.trades?.length}
				<div class="overflow-x-auto">
					<table class="w-full text-[12px]">
						<thead class="text-left font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">
							<tr><th class="py-1 pr-3">Opened</th><th class="pr-3">Pair</th><th class="pr-3">Side</th><th class="pr-3">Entry</th><th class="pr-3">Exit</th><th class="pr-3">Why it closed</th><th class="text-right">P&L</th></tr>
						</thead>
						<tbody>
							{#each current.trades.slice(-50).reverse() as t}
								<tr class="border-t border-sc-line">
									<td class="py-1 pr-3 text-sc-ink3">{t.opened_at.slice(0, 16).replace('T', ' ')}</td>
									<td class="pr-3">{t.ticker}</td>
									<td class="pr-3">{t.direction}</td>
									<td class="pr-3">{t.entry_price.toPrecision(6)}</td>
									<td class="pr-3">{t.exit_price.toPrecision(6)}</td>
									<td class="pr-3 text-sc-ink3">{t.exit_reason}</td>
									<td class="text-right {tone(t.pnl_usd)}">{fmtUsd(t.pnl_usd)}</td>
								</tr>
							{/each}
						</tbody>
					</table>
					{#if current.trades.length > 50}<div class="mt-1 text-[11px] text-sc-ink3">Showing the last 50 of {current.trades.length} trades.</div>{/if}
				</div>
			{:else}
				<div class="text-[12px] text-sc-ink3">The bot made no trades in this window.</div>
			{/if}
		{/if}
	{/if}

	{#if history.length}
		<div>
			<div class="mb-1 font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Replay history</div>
			<div class="divide-y divide-sc-line rounded-md border border-sc-line">
				{#each history as h}
					<button class="flex w-full items-center justify-between px-3 py-2 text-left text-[12px] hover:bg-sc-raise/50 aria-pressed:bg-sc-raise" disabled={starting || (active && h.status !== 'running')} aria-pressed={selected === h.id} on:click={() => open(h.id)}>
						<span class="text-sc-ink2">{day(h.window_start)} to {day(h.window_end)}</span>
						<span class={h.status === 'done' ? tone(h.summary?.return_pct) : 'text-sc-ink3'}>
							{h.status === 'done' ? `${fmtPct(h.summary?.return_pct)} (${h.summary?.closed_trades ?? '—'} trades)` : h.status}
						</span>
					</button>
				{/each}
			</div>
		</div>
	{/if}
</div>
