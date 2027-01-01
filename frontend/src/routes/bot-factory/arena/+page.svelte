<script lang="ts">
	import BotWorkspace from '$lib/components/BotWorkspace.svelte';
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
		const listed = arenas.find(a => a.id === result.id);
		if (!listed || listed.running > 0) void load(false);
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
	$: active = !!arena?.running || arenas.some(a => a.running > 0);
	$: historyLocked = starting || reading || active;
	$: blocked = loading || starting || reading || active || !!readError || !!loadError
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
			const pending = arenas.find(a => a.running > 0);
			const next = pending ?? (selectLatest ? arenas[0] : undefined);
			if (next && (selectLatest || next.id !== selected)) open(next.id);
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

<BotWorkspace page="bot-arena">
	<header class="factory-heading">
		<div>
			<a href="/bot-factory" class="return-link">&larr; Bot Factory</a>
			<div class="flex items-center gap-3"><h1>Arena</h1><span class="mode">Replay only</span></div>
			<p class="mt-1 text-xs text-sc-ink3">
				Replays the bots you pick over the same dates, each on its own coins, and ranks them by return. Nothing is traded. Replays stop where your research holdout begins.
			</p>
		</div>
	</header>

	<div class="terminal-card setup">
		<div class="picker">
			<div class="flex flex-wrap items-center gap-3 mb-2">
				<h2>Choose bots</h2>
				{#if !loading && !loadError}<span class="count" role="status">{chosen.length} / 12 selected</span>{/if}
			</div>
			{#if loading}
				<p role="status" class="text-xs text-sc-ink3">Loading bots and comparisons…</p>
			{:else if loadError}
				<p role="alert" class="text-xs text-red-400">{loadError} <button class="underline" on:click={() => load()}>Retry</button></p>
			{:else}
				<p class="mb-2 text-xs text-sc-ink2">
					Choose 2 to 12 bots. Each uses its saved costs and daily funding rate. AI provider charges are excluded.
					{#if bots.length < 2}<a class="underline" href="/bot-factory/editor">Create a bot</a>{/if}
				</p>
				<div class="choices">
					{#each bots as b}
						<label class:chosen={picked[b.id]}>
							<input type="checkbox" disabled={starting || (!picked[b.id] && chosen.length >= 12)} bind:checked={picked[b.id]} />
							<span>{b.name}<small>{TYPE_LABELS[b.bot_type || 'ai'] ?? b.bot_type} · {b.timeframe ?? '—'}</small></span>
						</label>
					{/each}
				</div>
			{/if}
		</div>
		<div class="run">
			<h2>Replay window</h2>
			<div class="flex flex-wrap items-end gap-3">
				<label class="grow">
					<select bind:value={days} class="terminal-select" aria-label="Window">
						{#each DAY_CHOICES as d}<option value={d}>Last {d} days</option>{/each}
					</select>
				</label>
				<button
					class="terminal-button-primary grow"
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
	</div>

	{#if arena}
		{@const scale = Math.max(0, ...arena.rows.map(row => Math.abs(row.return_pct ?? 0)))}
		<div class="terminal-card results">
			<div class="flex flex-wrap items-center gap-3 border-b border-sc-line px-4 py-3 text-[13px] text-sc-ink3">
				<h2 class="text-sc-ink">Results</h2>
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
									<td data-label="Return" class="font-bold {tone(r.return_pct)}">
										{fmtPct(r.return_pct)}
										{#if r.return_pct != null && scale > 0}
											<div class="meter" aria-hidden="true"><i class:loss={r.return_pct < 0} style:width={Math.abs(r.return_pct) / scale * 50 + '%'}></i></div>
										{/if}
									</td>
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
	{:else if reading}
		<div class="terminal-card results p-5" role="status">Loading comparison…</div>
	{/if}

	{#if arenas.length > 1}
		<div>
			<h2 class="mt-5 mb-3">Arena history</h2>
			<div class="terminal-card divide-y divide-sc-line overflow-hidden">
				{#each arenas as a}
					<button class="flex w-full flex-wrap justify-between gap-x-3 px-3 py-2 text-left text-[12px] hover:bg-sc-raise/50 aria-pressed:bg-sc-raise" disabled={historyLocked} aria-pressed={selected === a.id} on:click={() => { if (!historyLocked) open(a.id); }}>
						<span class="text-sc-ink2">{day(a.window_start)} to {day(a.window_end)}</span>
						<span class="text-sc-ink3">{a.bots} bots · {day(a.created_at)} {a.created_at?.slice(11, 16)} UTC</span>
					</button>
				{/each}
			</div>
		</div>
	{/if}
</BotWorkspace>

<style>
	.mode, .count { background: #192a42; padding: 3px 8px; border-radius: 6px; font-size: 13px; color: var(--accent); }
	.setup { display: grid; grid-template-columns: minmax(0,1.8fr) minmax(340px,1fr); }
	.picker, .run { min-width: 0; padding: 18px; }
	.picker p, .run p { font-size: 13px; line-height: 1.5; }
	.picker a { color: var(--accent); }
	.choices { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,190px),1fr)); gap: 8px; max-height: 325px; overflow-y: auto; }
	.choices label { display: flex; align-items: center; gap: 10px; padding: 10px; background: #0e1622; border: 1px solid var(--line); border-radius: 8px; cursor: pointer; }
	.choices .chosen { border-color: var(--accent); background: #182b44; }
	.choices input { flex: none; width: 16px; height: 16px; }
	.choices small { display: block; color: var(--muted); margin-top: 2px; font-size: 12px; }
	.run { border-left: 1px solid var(--line); }
	.run h2 { margin-bottom: 14px; }
	.run button { min-height: 37px; }
	.results { margin-top: 16px; }
	.results table, .results th { font-size: 13px; }
	.results td, .results th { padding: 12px; }
	.meter { width: min(90%,76px); position: relative; background: #26354b; margin-block: 6px; border-radius: 3px; height: 4px; }
	.meter::after { content: ''; position: absolute; width: 1px; height: 8px; left: 50%; top: -2px; background: #8194ad; }
	.meter i { display: block; height: 100%; position: absolute; left: 50%; border-radius: 3px; background: currentColor; }
	.meter i.loss { left: auto; right: 50%; }
	@container factory (max-width: 795px) {
		.setup { grid-template-columns: minmax(0,1fr); }
		.run { border-top: 1px solid var(--line); border-left: 0; }
		.results td { padding: 4px; }
	}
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
