<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { watchReplay } from '$lib/api/botReplayWatch';
	import {
		getBotArena,
		listBotArenas,
		listBots,
		startBotArena,
		type BotArena,
		type BotArenaListItem,
		type BotConfig
	} from '$lib/api';

	const DAY_CHOICES = [7, 14, 30, 90, 180];
	const TYPE_LABELS: Record<string, string> = { ai: 'AI', grid: 'Grid', dca: 'DCA', signal: 'Signal' };

	let bots: BotConfig[] = [];
	let picked: Record<string, boolean> = {};
	let days = 30;
	let starting = false;
	let error: string | null = null;
	let shiftedNote: string | null = null;
	let arenas: BotArenaListItem[] = [];
	let arena: BotArena | null = null;
	let disposed = false;
	let loading = true;
	let reading = false;
	let loadError = '';
	let readError = '';
	let selected = '';
	let revision = 0;
	const watch = watchReplay<BotArena>(getBotArena, result => {
		arena = result;
		reading = false;
		if (result.running > 0) return true;
		if (!arenas.some(a => a.id === result.id)) void load(false);
		return false;
	}, message => {
		reading = false;
		readError = message;
	});

	$: chosen = bots.filter((b) => picked[b.id]);
	$: paid = chosen.filter(b => b.bot_type === 'ai' || !b.bot_type).length;
	$: signalBots = chosen.filter(b => b.bot_type === 'signal');
	$: unapproved = signalBots.some(b => b.signal_ai_approval ?? b.rule_params?.ai_approval);
	$: unknownApproval = signalBots.some(b => b.signal_ai_approval == null && !b.rule_params);
	$: blocked = loading || starting || reading || !!arena?.running || !!readError || !!loadError
		|| chosen.length < 2 || chosen.length > 12;

	function fmtPct(v: number | null | undefined): string {
		if (v == null) return '—';
		return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;
	}
	function tone(v: number | null | undefined): string {
		if (v == null || v === 0) return 'text-sc-ink';
		return v > 0 ? 'text-emerald-400' : 'text-red-400';
	}
	function day(ts: string | null | undefined): string {
		return ts ? ts.slice(0, 10) : '—';
	}

	function open(id: string) {
		if (disposed) return;
		if (selected !== id) shiftedNote = null;
		selected = id;
		reading = true;
		error = null;
		readError = '';
		arena = null;
		void watch.open(id);
	}

	async function run() {
		if (blocked) return;
		error = null;
		shiftedNote = null;
		starting = true;
		try {
			const started = await startBotArena({ bot_ids: chosen.map((b) => b.id), days });
			if (disposed) return;
			selected = started.id;
			if (started.shifted_for_holdout) {
				shiftedNote = `Your research holdout keeps recent candles back, so every bot runs ${day(started.window_start)} to ${day(started.window_end)}.`;
			}
			open(started.id);
		} catch (e) {
			if (disposed) return;
			// The POST may have succeeded before the connection dropped.
			// Inspect saved work before allowing another potentially paid run.
			await load();
			error = e instanceof Error ? e.message : String(e);
		} finally {
			starting = false;
		}
	}

	async function load(selectLatest = true) {
		const request = ++revision;
		loadError = '';
		loading = true;
		try {
			const [fleet, history] = await Promise.all([listBots(), listBotArenas()]);
			if (disposed || request !== revision) return;
			bots = fleet;
			arenas = history;
			if (arenas.length && selectLatest) open(arenas[0].id);
		} catch (e) {
			if (request === revision) loadError = e instanceof Error ? e.message : 'Could not load bots.';
		} finally {
			if (request === revision) loading = false;
		}
	}
	onMount(() => { void load(); });
	onDestroy(() => {
		disposed = true;
		revision++;
		watch.stop();
	});
</script>

<svelte:head>
	<title>Bot Arena | Forven</title>
</svelte:head>

<div class="mx-auto min-w-0 max-w-7xl space-y-5 px-4 py-6 [overflow-wrap:anywhere]">
	<div class="border-b border-sc-line pb-4">
		<a href="/bot-factory" class="text-[12px] text-sc-ink3 hover:text-sc-ink">&larr; Bot Factory</a>
		<h1 class="mt-1 text-[22px] font-semibold tracking-[-0.01em] text-sc-ink">Arena</h1>
		<p class="mt-1 text-xs text-sc-ink3">
			Replays the bots you pick over the same dates, each on its own coins, and ranks them by return. Nothing is traded. Replays stop where your research holdout begins.
		</p>
	</div>

	<div class="rounded-md border border-sc-line bg-sc-panel p-4">
		<div class="mb-2 font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Bots</div>
		{#if loading}
			<p role="status" class="text-xs text-sc-ink3">Loading bots and comparisons…</p>
		{:else if loadError}
			<p role="alert" class="text-xs text-red-400">{loadError} <button class="underline" on:click={() => load()}>Retry</button></p>
		{:else}
			<p class="mb-2 text-xs text-sc-ink2">
				Choose 2 to 12 bots. Each uses its saved costs and daily funding rate. AI provider charges are excluded.
				{#if bots.length < 2}<a class="underline" href="/bot-factory/editor">Create a bot</a>{/if}
			</p>
			<div class="grid grid-cols-1 gap-1 sm:grid-cols-2 lg:grid-cols-3">
				{#each bots as b}
					<label class="flex items-center gap-2 rounded px-2 py-1 text-[12px] text-sc-ink2 hover:bg-sc-raise/50">
						<input type="checkbox" disabled={starting || (!picked[b.id] && chosen.length >= 12)} bind:checked={picked[b.id]} />
						<span class="min-w-0 text-sc-ink">{b.name}</span>
						<span class="text-sc-ink3">{TYPE_LABELS[b.bot_type || 'ai'] ?? b.bot_type} · {b.timeframe}</span>
					</label>
				{/each}
			</div>
		{/if}
		<div class="mt-3 flex flex-wrap items-end gap-3">
			<label class="text-[12px] text-sc-ink2">
				<span class="mb-1 block font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Window</span>
				<select bind:value={days} class="terminal-input w-auto text-[12px]">
					{#each DAY_CHOICES as d}<option value={d}>Last {d} days</option>{/each}
				</select>
			</label>
			<button
				class="rounded bg-sc-ink px-3 py-1.5 text-[12px] font-semibold text-sc-panel disabled:opacity-50"
				on:click={run}
				disabled={blocked}
			>
				{starting ? 'Starting…' : `Run arena (${chosen.length} bot${chosen.length === 1 ? "" : "s"})`}
			</button>
		</div>
		{#if paid}
			<p class="mt-2 text-xs text-amber-400">{paid} AI bot{paid === 1 ? '' : 's'} selected. Each may make up to 1,000 paid calls per replay.</p>
		{/if}
		{#if unapproved}
			<p class="mt-2 text-xs text-amber-400">Signal replays omit AI approval. Bots that require it will be unranked.</p>
		{:else if unknownApproval}
			<p class="mt-2 text-xs text-amber-400">Check the saved signal rules. If a bot requires AI approval, its replay cannot be ranked.</p>
		{/if}
		{#if readError}
			<p role="alert" class="mt-2 text-xs text-red-400">{readError} <button class="underline" on:click={() => open(selected)}>Retry status</button></p>
		{/if}
		{#if error}<p role="alert" class="mt-2 text-[12px] text-red-400">{error} Check the run history before retrying.</p>{/if}
		{#if shiftedNote}<p class="mt-2 text-[12px] text-amber-400">{shiftedNote}</p>{/if}
	</div>

	{#if arena}
		<div class="rounded-md border border-sc-line bg-sc-panel">
			<div class="flex flex-wrap items-center justify-between gap-2 border-b border-sc-line px-4 py-2 text-[12px] text-sc-ink3">
				<span>{day(arena.window_start)} to {day(arena.window_end)}</span>
				{#if arena.running}<span>{arena.running} still replaying…</span>{/if}
			</div>
			<div class="overflow-x-auto">
				<table class="w-full text-left text-[12px] max-md:block md:min-w-[760px]">
					<thead class="max-md:sr-only font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">
						<tr>
							<th class="px-4 py-2">#</th><th>Bot</th><th>Return</th><th>vs BTC hold</th><th>BTC hold</th>
							<th>Max drawdown</th><th>Trades</th><th>Coins</th>
						</tr>
					</thead>
					<tbody class="max-md:block">
						{#each arena.rows as r}
							<tr class="border-t border-sc-line align-top max-md:grid max-md:grid-cols-2 max-md:gap-2 max-md:p-3">
								<td class="text-sc-ink3 max-md:col-span-2 md:px-4 md:py-2" data-label={r.rank == null ? undefined : 'Rank'}>{r.status === 'done' ? r.rank ?? 'Unranked' : r.status === 'failed' ? 'Failed' : 'Running'}</td>
								<td class="max-md:col-span-2 md:py-2">
									{#if r.bot_id}<a class="text-sc-ink hover:underline" href="/bot-factory/{encodeURIComponent(r.bot_id)}">{r.name || 'View bot'}</a>{:else}{r.name || 'Deleted bot'}{/if}
									{#if r.status === 'failed'}<div class="text-[11px] text-red-400">{r.error}</div>{/if}
									{#if r.unranked_reason || r.ended_early}
										<div class="text-xs text-amber-400 md:max-w-60">{r.unranked_reason ?? r.ended_early}</div>
									{:else if r.status === 'done' && r.rank == null}
										<div class="text-xs text-amber-400 md:max-w-60">No comparable result. Review this bot’s replay and inputs.</div>
									{/if}
								</td>
								{#if r.status === 'running'}
									<td colspan="6" class="text-sc-ink3 max-md:col-span-2">Replaying…</td>
								{:else}
									<td data-label="Return" class="font-bold {tone(r.return_pct)}">{fmtPct(r.return_pct)}</td>
									<td data-label="vs BTC hold" class={tone(r.excess_return_pct)}>{fmtPct(r.excess_return_pct)}</td>
									<td data-label="BTC hold" class="text-sc-ink3">{fmtPct(r.benchmark_return_pct)}</td>
									<td data-label="Max drawdown">{r.max_drawdown_pct != null ? `${r.max_drawdown_pct.toFixed(2)}%` : '—'}</td>
									<td data-label="Trades">{r.closed_trades ?? '—'}{r.win_rate != null ? ` · ${(r.win_rate * 100).toFixed(0)}% won` : ''}</td>
									<td data-label="Coins" class="text-sc-ink3">{(r.pairs ?? []).map((p) => p.split('/')[0]).join(', ')}</td>
								{/if}
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		</div>
	{/if}

	{#if arenas.length > 1}
		<div>
			<div class="mb-1 font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Arena history</div>
			<div class="divide-y divide-sc-line rounded-md border border-sc-line">
				{#each arenas as a}
					<button class="flex w-full flex-wrap justify-between gap-x-3 px-3 py-2 text-left text-[12px] hover:bg-sc-raise/50 aria-pressed:bg-sc-raise" disabled={starting || !!arena?.running} aria-pressed={selected === a.id} on:click={() => open(a.id)}>
						<span class="text-sc-ink2">{day(a.window_start)} to {day(a.window_end)}</span>
						<span class="text-sc-ink3">{a.bots} bots · {day(a.created_at)} {a.created_at?.slice(11, 16)} UTC</span>
					</button>
				{/each}
			</div>
		</div>
	{/if}
</div>

<style>
	/* Keep the column headers for assistive technology. Repeat them visually
	   when each result stacks on a small screen. */
	@media (max-width: 767px) {
		td[data-label]::before {
			display: block;
			content: attr(data-label);
			color: var(--text-secondary);
			font-weight: 400;
			font-size: 11px;
		}
	}
</style>
