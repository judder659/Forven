<script lang="ts">
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import BotWorkspace from '$lib/components/BotWorkspace.svelte';
	const RULE_LABELS: Record<string, string> = { grid: 'Grid bot', dca: 'DCA bot', signal: 'Signal follower' };
	import { onMount, onDestroy } from 'svelte';
	import { savedBotIdentity, startReviewedBot, stopReceipt } from '$lib/api/botExecution';
	import { forvenDashboard } from '$lib/stores/forven';
	import { liveNetwork, exchangeLabel } from '$lib/utils/liveDashboard';
	$: network = liveNetwork($forvenDashboard);
	$: exchange = exchangeLabel(network);
	import { goto } from '$app/navigation';
	import {
		listBots,
		listTemplates,
		stopBot,
		deleteBot,
		cloneBot,
		killAllBots,
		getBotFleet,
		applyRecommendedBotSettings,
		type BotConfig,
		type BotTemplate,
		type BotFleetRow,
		type BotHealthLevel,
	} from '$lib/api';
	import Sparkline from '$lib/components/Sparkline.svelte';
	import { addToast } from '$lib/stores/processTracker';
	import {
		createRealtimeRefresh,
		type RealtimeRefreshController,
	} from '$lib/utils/realtime';

	let bots: BotConfig[] = [];
	let templates: BotTemplate[] = [];
	let fleet: Record<string, BotFleetRow> = {};
	let benchmarkSymbol = 'BTC/USDT';

	type SortKey = 'name' | 'status' | 'health' | 'return' | 'excess' | 'win' | 'open' | 'ai' | 'last';
	let sortKey: SortKey = 'status';
	let sortDir: 1 | -1 = 1;
	let filterText = '';
	let filterStatus: 'all' | 'running' | 'stopped' | 'paused' | 'error' | 'live' | 'paper' | 'attention' = 'all';
	let loading = true;
	let error: string | null = null;
	let confirmDelete: string | null = null;
	let confirmStop: string | null = null;
	let confirmKillAll = false;
	let realtime: RealtimeRefreshController | null = null;

	// In-flight action guards: track which bots have a request in flight (by id)
	// and a global flag for Kill-All, so buttons can be disabled to prevent
	// double-click races.
	let busyBots = new Set<string>();
	let killAllBusy = false;
	let stopNotice = '';
	let revision = 0;
	let disposed = false;
	let fleetUnavailable = false;
	let templatesUnavailable = false;
	let stopReview = '';
	let deleteReview = '';
	function canStop(bot: BotConfig): boolean {
		return ['running', 'paused'].includes(statusOf(bot)) || !!bot.run_id || !!bot.pid;
	}
	function actionIdentity(bot: BotConfig | undefined, currentNetwork: typeof network): string {
		return bot ? JSON.stringify([savedBotIdentity(bot), bot.open_positions, currentNetwork]) : '';
	}
	$: if (confirmStop && (error || stopReview !== actionIdentity(bots.find(b => b.id === confirmStop), network))) confirmStop = null;
	$: if (confirmDelete && (error || deleteReview !== actionIdentity(bots.find(b => b.id === confirmDelete), network))) confirmDelete = null;

	function setBotBusy(id: string, busy: boolean) {
		// Reassign so Svelte tracks the change.
		const next = new Set(busyBots);
		if (busy) next.add(id);
		else next.delete(id);
		busyBots = next;
	}

	$: hasRunningBots = bots.some(canStop);
	$: runningCount = bots.filter((b) => (b.runtime_status || b.status) === 'running').length;
	$: liveCount = bots.filter((b) => b.execution_mode === 'live').length;
	function realized(mode: BotConfig['execution_mode'], all: BotConfig[]): number | null {
		const matching = all.filter(b => b.execution_mode === mode);
		return matching.length && matching.every(b => Number.isFinite(b.realized_pnl))
			? matching.reduce((sum, b) => sum + (b.realized_pnl ?? 0), 0) : null;
	}
	$: paperPnl = realized('paper', bots);
	$: livePnl = realized('live', bots);
	$: openPositions = bots.reduce((sum, b) => sum + (b.open_positions ?? 0), 0);

	async function load() {
		const request = ++revision;
		try {
			const [botList, templateList, fleetData] = await Promise.all([
				listBots(),
				listTemplates().catch(() => null),
				// The cockpit metrics are extra: the roster still renders without them.
				getBotFleet().catch(() => null),
			]);
			if (request !== revision || disposed) return;
			bots = botList;
			templates = templateList ?? [];
			templatesUnavailable = templateList === null;
			fleetUnavailable = !fleetData;
			if (!fleetData) fleet = {};
			if (fleetData) {
				fleet = Object.fromEntries(fleetData.bots.map((row) => [row.bot_id, row]));
				benchmarkSymbol = fleetData.benchmark_symbol;
			}
			error = null;
		} catch (e: any) {
			if (request === revision) error = e.message || 'Failed to load bots';
		} finally {
			if (request === revision) loading = false;
		}
	}

	async function handleStart(id: string) {
		const bot = bots.find(b => b.id === id);
		if (!bot || busyBots.has(id) || killAllBusy || canStop(bot) || bot.execution_mode !== 'paper') return;
		const expected = savedBotIdentity(bot);
		setBotBusy(id, true);
		try {
			await startReviewedBot(bot, () => !disposed && !killAllBusy && bots.some(b => savedBotIdentity(b) === expected), 'paper-roster');
			addToast('Bot started', 'success');
			await load();
		} catch (e: any) {
			addToast(`Start failed: ${e.message}`, 'error');
		} finally {
			setBotBusy(id, false);
		}
	}

	async function handleStop(id: string) {
		const bot = bots.find(b => b.id === id);
		if (busyBots.has(id) || confirmStop !== id || killAllBusy || error || !bot || !canStop(bot)
			|| stopReview !== actionIdentity(bot, network)) return;
		confirmStop = null;
		setBotBusy(id, true);
		try {
			const receipt = stopReceipt(await stopBot(id), bot.execution_mode === 'live');
			if (receipt.tone !== 'success') stopNotice = receipt.message;
			addToast(receipt.message, receipt.tone, undefined, 12000);
			await load();
		} catch (e: any) {
			addToast(`Stop failed: ${e.message}`, 'error');
		} finally {
			setBotBusy(id, false);
		}
	}

	async function handleDelete(id: string) {
		const bot = bots.find(b => b.id === id);
		if (busyBots.has(id) || confirmDelete !== id || killAllBusy || error || !bot || canStop(bot)
			|| deleteReview !== actionIdentity(bot, network)) return;
		confirmDelete = null;
		setBotBusy(id, true);
		try {
			await deleteBot(id);
			addToast('Bot deleted', 'success');
			await load();
		} catch (e: any) {
			addToast(`Delete failed: ${e.message}`, 'error');
		} finally {
			setBotBusy(id, false);
		}
	}

	async function handleClone(id: string, name: string) {
		if (busyBots.has(id)) return;
		setBotBusy(id, true);
		try {
			await cloneBot(id, `${name} (copy)`);
			addToast('Bot cloned', 'success');
			await load();
		} catch (e: any) {
			addToast(`Clone failed: ${e.message}`, 'error');
		} finally {
			setBotBusy(id, false);
		}
	}

	async function handleKillAll() {
		if (killAllBusy) return;
		confirmKillAll = false;
		killAllBusy = true;
		try {
			const result = await killAllBots();
			const unknown = result.failed_stops == null || result.closed_positions == null || result.pending_closes == null || result.failed_closes == null;
			stopNotice = unknown ? 'Check each bot’s status and open positions. This server did not confirm individual closes.'
				: `${result.stopped} stopped, ${result.failed_stops} stops failed. Live positions closed ${result.closed_positions ?? '—'}, pending ${result.pending_closes}, failed or unverified ${result.failed_closes}. Check Positions and Diagnostics.`;
			addToast(stopNotice, result.failed_stops || result.failed_closes ? 'error' : unknown || result.pending_closes ? 'warning' : 'success');
			await load();
		} catch (e: any) {
			addToast(`Kill all failed: ${e.message}`, 'error');
		} finally {
			killAllBusy = false;
		}
	}

	async function handleApplyRecommended(id: string) {
		if (busyBots.has(id)) return;
		setBotBusy(id, true);
		try {
			await applyRecommendedBotSettings(id);
			addToast('Bot now decides once per new candle', 'success');
			await load();
		} catch (e: any) {
			addToast(`Change failed: ${e.message}`, 'error');
		} finally {
			setBotBusy(id, false);
		}
	}

	const STATUS_ORDER: Record<string, number> = { error: 0, paused: 1, running: 2, stopped: 3 };
	const HEALTH_ORDER: Record<BotHealthLevel, number> = { bad: 0, warn: 1, ok: 2, idle: 3 };

	function healthOf(bot: BotConfig): BotHealthLevel {
		return fleet[bot.id]?.health.level ?? (bot.model_check && !bot.model_check.ok ? 'bad' : 'idle');
	}

	function sortValue(bot: BotConfig, key: SortKey): number | string {
		const row = fleet[bot.id];
		switch (key) {
			case 'name': return bot.name.toLowerCase();
			case 'status': return STATUS_ORDER[statusOf(bot)] ?? 9;
			case 'health': return HEALTH_ORDER[healthOf(bot)];
			case 'return': return row?.return_pct ?? -Infinity;
			case 'excess': return row?.excess_return_pct ?? -Infinity;
			case 'win': return row?.win_rate ?? -Infinity;
			case 'open': return row?.open_positions ?? bot.open_positions ?? 0;
			case 'ai': return row?.ai_cost_today_usd ?? bot.llm_cost_today ?? 0;
			case 'last': return row?.health.last_decision_at ? Date.parse(row.health.last_decision_at) : 0;
		}
	}

	function setSort(key: SortKey) {
		if (sortKey === key) sortDir = sortDir === 1 ? -1 : 1;
		else {
			sortKey = key;
			// Text and status read best ascending; numbers best-first.
			sortDir = key === 'name' || key === 'status' || key === 'health' ? 1 : -1;
		}
	}

	function matchesFilter(bot: BotConfig, text: string, status: typeof filterStatus): boolean {
		const q = text.trim().toLowerCase();
		if (q && !`${bot.name} ${bot.model} ${(bot.locked_pairs || []).join(' ')}`.toLowerCase().includes(q)) return false;
		if (status === 'all') return true;
		if (status === 'live') return bot.execution_mode === 'live';
		if (status === 'paper') return bot.execution_mode !== 'live';
		if (status === 'attention') return ['bad', 'warn'].includes(healthOf(bot));
		return statusOf(bot) === status;
	}

	$: visibleBots = bots
		.filter((b) => matchesFilter(b, filterText, filterStatus))
		.sort((a, b) => {
			const va = sortValue(a, sortKey);
			const vb = sortValue(b, sortKey);
			if (va < vb) return -sortDir;
			if (va > vb) return sortDir;
			return a.name.localeCompare(b.name);
		});
	$: attentionCount = bots.filter((b) => ['bad', 'warn'].includes(healthOf(b))).length;

	function healthDot(level: BotHealthLevel): string {
		if (level === 'bad') return 'bg-red-500';
		if (level === 'warn') return 'bg-yellow-400';
		if (level === 'ok') return 'bg-emerald-400';
		return 'bg-sc-line2';
	}

	function fmtPct(v: number | null | undefined, digits = 1): string {
		if (v == null || !Number.isFinite(v)) return '—';
		return `${v >= 0 ? '+' : ''}${v.toFixed(digits)}%`;
	}

	function pctTone(v: number | null | undefined): string {
		if (v == null) return 'text-sc-ink3';
		return v > 0 ? 'text-emerald-400' : v < 0 ? 'text-red-400' : 'text-sc-ink2';
	}

	function fmtAgo(iso: string | null | undefined): string {
		if (!iso) return 'never';
		const secs = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
		if (secs < 90) return `${Math.round(secs)}s ago`;
		if (secs < 5400) return `${Math.round(secs / 60)}m ago`;
		if (secs < 172800) return `${Math.round(secs / 3600)}h ago`;
		return `${Math.round(secs / 86400)}d ago`;
	}

	function createFromTemplate(templateId: string) {
		goto(`/bot-factory/editor?template=${templateId}`);
	}

	function statusOf(bot: BotConfig): string {
		return bot.runtime_status || bot.status || 'stopped';
	}

	function statusColor(s: string): string {
		if (s === 'running') return 'text-emerald-400';
		if (s === 'error') return 'text-red-500';
		if (s === 'paused') return 'text-yellow-400';
		return 'text-sc-ink3';
	}

	function fmtUsd(v: number): string {
		const sign = v < 0 ? '-' : '';
		return `${sign}$${Math.abs(v).toLocaleString(undefined, { maximumFractionDigits: 2 })}`;
	}

	let grid: HTMLDivElement;
	function rememberBots() {
		try {
			sessionStorage.setItem('forven.bots.view', JSON.stringify({filterText, filterStatus, top: grid.parentElement?.scrollTop}));
		} catch { /* Storage is optional. */ }
	}
	onMount(() => {
		let top = 0;
		try {
			const raw = sessionStorage.getItem('forven.bots.view');
			if (raw) ({filterText, filterStatus, top} = JSON.parse(raw));
		} catch { /* Storage is optional. */ }
		void load().then(() => {
			if (top && grid?.parentElement) grid.parentElement.scrollTop = top;
		});
		// WS-driven refresh (trade fills, task events) with polling only as an
		// offline fallback — same realtime pattern as the rest of the app.
		realtime = createRealtimeRefresh(load, {
			seeded: true, fallbackMs: 15_000,
			wsDebounceMs: 1000,
			wsEvents: ['trade', 'kill_switch_activated', 'kill_switch_cleared', 'risk_alert'],
		});
		realtime.start();
	});

	onDestroy(() => {
		disposed = true;
		revision++;
		rememberBots();
		realtime?.stop();
	});
</script>

<svelte:head>
	<title>Bot Factory | Forven</title>
</svelte:head>

<svelte:window on:pagehide={rememberBots} />
<div bind:this={grid}>
<BotWorkspace page="bot-factory">
	<!-- Header -->
	<header class="factory-heading">
		<div>
			<h1 class="text-[22px] font-semibold tracking-[-0.01em] text-sc-ink">Bot Factory</h1>
			<p>Bots run separately from research agents. New bots start on paper.</p>
		</div>
		<div class="flex flex-wrap gap-2">
			<a href="/settings#hyperliquid" class="terminal-button" title="Manage shared and isolated Hyperliquid wallets">Manage Wallets</a>
			{#if hasRunningBots}
				{#if confirmKillAll}
					<button on:click={handleKillAll} disabled={killAllBusy} aria-busy={killAllBusy} class="terminal-button-danger text-[12px]">
						{killAllBusy ? 'Stopping…' : 'Confirm kill all'}
					</button>
					<button on:click={() => (confirmKillAll = false)} disabled={killAllBusy} class="terminal-button text-[12px]">Cancel</button>
				{:else}
					<button on:click={() => (confirmKillAll = true)} disabled={killAllBusy} class="terminal-button-danger text-[12px]">Kill All</button>
				{/if}
			{/if}
			{#if bots.length >= 2}
				<a href="/bot-factory/arena" class="terminal-button text-[12px]" title="Replay several bots over the same dates and rank them">Compare in Arena</a>
			{/if}
			<button on:click={() => goto('/bot-factory/editor')} class="terminal-button-primary inline-flex items-center gap-2"><AgentIcon name="plus" />New Bot</button>
		</div>
	</header>

	{#if confirmKillAll}
		<p role="alert" class="mb-4 text-sm text-red-400">Stop running and paused bots. This also requests reduce-only closes for live positions. {exchange}.</p>
	{/if}
	{#if stopNotice}
		<p role="status" class="mb-4 text-sm text-sc-ink">{stopNotice} <button class="underline" on:click={() => stopNotice = ''}>Dismiss</button></p>
	{/if}
	{#if fleetUnavailable}
		<p role="status" class="mb-4 text-sm text-amber-400">Performance metrics are unavailable. <button class="underline" on:click={load}>Retry</button></p>
	{/if}
	{#if !loading && !error && bots.length > 0}
		<div class="summary-strip">
			<div><span>Bots</span><div>{bots.length}</div></div>
			<div><span>Running</span><div class:text-emerald-400={runningCount > 0}>{runningCount}</div></div>
			<div><span>Live-armed</span><div class:text-red-400={liveCount > 0}>{liveCount}</div></div>
			<div><span>Open positions</span><div>{openPositions}</div></div>
			<div><span title="Realized P&L of bots currently set to paper">Paper bots · realized</span><div class={pctTone(paperPnl)}>{paperPnl == null ? '—' : fmtUsd(paperPnl)}</div></div>
			<div><span title="Realized P&L of bots currently armed for live execution">Live bots · realized</span><div class={pctTone(livePnl)}>{livePnl == null ? '—' : fmtUsd(livePnl)}</div></div>
		</div>
	{/if}

	{#if loading}
		<div class="py-20 text-center font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Loading…</div>
	{:else if error}
		<div class="py-20 text-center text-sm text-red-400">{error} <button class="underline" on:click={load}>Retry</button></div>
	{:else if bots.length === 0}
		<section class="starting">
			<div class="intro">
				<h2>Build your first bot</h2>
				<p>Start from a template or choose a blank configuration.</p>
			</div>
			<ol>
				<li><AgentIcon name="setup" size={19} /><span><strong>Configure</strong>Choose a model or trading rules and set limits.</span></li>
				<li><AgentIcon name="tasks" size={19} /><span><strong>Test on paper</strong>Inspect decisions, fills and replays.</span></li>
				<li><AgentIcon name="overview" size={19} /><span><strong>Compare</strong>Replay two or more bots in Arena.</span></li>
			</ol>
		</section>
		{#if templatesUnavailable}
			<p role="status" class="text-sm text-amber-400">Templates are unavailable. <button class="underline" on:click={load}>Retry templates</button></p>
		{/if}
		<div class="templates">
			<button class="blank" on:click={() => goto('/bot-factory/editor')}>
				<div><AgentIcon name="plus" />Blank bot</div>
				<p>Start from an empty configuration</p>
			</button>
			{#each templates as template}
				<button on:click={() => createFromTemplate(template.id)}>
					<div>{template.name} <AgentIcon name="chevron" /></div>
					<p>{template.description}</p>
				</button>
			{/each}
		</div>
	{:else}
		<div class="filters">
			<input
				bind:value={filterText}
				placeholder="Filter by name, model or coin"
				class="terminal-input w-full max-w-xs text-[12px]"
				aria-label="Filter bots"
			/>
			<select bind:value={filterStatus} class="terminal-select w-auto" aria-label="Show">
				<option value="all">All bots</option>
				<option value="attention">Needs attention{attentionCount ? ` (${attentionCount})` : ''}</option>
				<option value="running">Running</option>
				<option value="paused">Paused</option>
				<option value="error">Error</option>
				<option value="stopped">Stopped</option>
				<option value="paper">Paper</option>
				<option value="live">Live</option>
			</select>
			<div class="order">
				<select class="terminal-select" aria-label="Sort bots by" value={sortKey} on:change={e => setSort(e.currentTarget.value as SortKey)}>
					<option value="health">Health</option><option value="name">Bot name</option>
					<option value="status">Status</option><option value="return">Return</option>
					<option value="excess">vs {benchmarkSymbol.split('/')[0]}</option>
					<option value="win">Win rate</option><option value="open">Open positions</option>
					<option value="ai">AI today</option><option value="last">Last decision</option>
				</select>
				<button type="button" class="terminal-button" on:click={() => setSort(sortKey)} aria-label={sortDir === 1 ? 'Sort descending' : 'Sort ascending'}>{sortDir === 1 ? '↑' : '↓'}</button>
			</div>
			{#if filterText || filterStatus !== 'all'}
				<button type="button" class="clear" on:click={() => { filterText = ''; filterStatus = 'all'; }}>Clear filters</button>
			{/if}
			<span class="ml-auto" role="status">{visibleBots.length} of {bots.length} shown</span>
		</div>
		<div class="roster">
			{#each visibleBots as bot (bot.id)}
				{@const isBusy = busyBots.has(bot.id) || killAllBusy}
				{@const status = statusOf(bot)}
				{@const row = fleet[bot.id]}
				{@const health = row?.health}
				{@const isLive = bot.execution_mode === 'live'}
				{@const walletEquity = bot.live_wallet_equity ?? null}
				<article class="terminal-card" aria-label={bot.name}>
					<header>
						<div>
							<span
								class="mt-1 inline-block h-2 w-2 rounded-full {healthDot(healthOf(bot))}"
								title={health?.reasons.length ? health.reasons.join('\n') : healthOf(bot) === 'ok' ? 'Healthy' : 'Not running'}
							></span>
							<span class="sr-only">Health {healthOf(bot)}</span>
						</div>
						<div class="identity">
							<div class="flex flex-wrap items-center gap-2">
								<a href="/bot-factory/{bot.id}" class="name">{bot.name}</a>
								{#if isLive}
									<span class="border border-red-900 bg-red-500/10 px-1.5 py-px font-plex-cond text-[10px] font-medium uppercase tracking-[0.08em] text-red-400">{network === 'testnet' ? 'Testnet' : network === 'mainnet' ? 'Mainnet' : 'Armed · check network'}</span>
								{:else}
									<span class="border border-sc-line2 px-1.5 py-px font-plex-cond text-[10px] font-medium uppercase tracking-[0.08em] text-sc-ink2">Paper</span>
								{/if}
							</div>
							<div class="mt-0.5 text-[11px] text-sc-ink3">
								{#if bot.bot_type && bot.bot_type !== 'ai'}
									{RULE_LABELS[bot.bot_type] ?? bot.bot_type} · decides in code
								{:else}
									<span class={bot.model_check && !bot.model_check.ok ? 'text-red-400' : ''} title={bot.model_check?.reason ?? ''}>{bot.model}</span>
									· {bot.asset_mode === 'locked' ? (bot.locked_pairs || []).join(', ') : 'Free roam'}
									· {bot.timeframe ?? '1h'} · {bot.decision_cadence === 'candle_close' ? 'per candle' : `every ${bot.cooldown_seconds ?? 60}s`}
								{/if}
							</div>
							{#if !isLive && (bot.bot_type ?? 'ai') === 'ai' && bot.decision_cadence !== 'candle_close'}
								<button
									on:click={() => handleApplyRecommended(bot.id)}
									disabled={isBusy}
									class="mt-1 text-[11px] text-sky-400 hover:underline disabled:opacity-50"
									title="Decide once per closed candle instead of on a timer; stops, targets and drawdown are still checked every minute"
								>Decide once per candle instead</button>
							{/if}
							{#if health && health.reasons.length && status !== 'running' && healthOf(bot) === 'bad'}
								<div class="mt-1 text-[11px] text-red-400">{health.reasons[0]} <a href="/bot-factory/{bot.id}" class="underline">Fix it</a></div>
							{:else if bot.error_message && status !== 'running'}
								<div class="mt-1 truncate text-[11px] text-red-400" title={bot.error_message}>{bot.error_message}</div>
							{/if}
							{#if isLive}<p class="wallet">{bot.live_wallet || 'Shared wallet'}</p>{/if}
						</div>
						<div class="status">
							<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] {statusColor(status)}">{status}</span>
							{#if health && health.reasons.length && status === 'running'}
								<div class="mt-0.5 max-w-[160px] text-[11px] {healthOf(bot) === 'bad' ? 'text-red-400' : 'text-yellow-400'}">{health.reasons[0]}</div>
							{/if}
						</div>
					</header>
					<dl>
						<div class="equity">
							<div>
								<dt>{isLive ? 'Wallet balance' : 'Paper equity'}</dt>
								<dd>{#if isLive}{walletEquity == null ? '—' : fmtUsd(walletEquity)}{:else}{fmtUsd(row?.equity ?? (bot.capital_allocation || 0) + (bot.realized_pnl ?? 0))}{/if}</dd>
							</div>
							{#if row && row.sparkline?.length > 1}<Sparkline data={row.sparkline} width={88} height={28} />{/if}
						</div>
						<div>
							<dt>Return</dt>
							<dd class={pctTone(row?.return_pct)}>{fmtPct(row?.return_pct)}</dd>
						</div>
						<div>
							<dt>vs {benchmarkSymbol.split('/')[0]}</dt>
							<dd class={pctTone(row?.excess_return_pct)}>{fmtPct(row?.excess_return_pct)}</dd>
							<small>{benchmarkSymbol.split('/')[0]} {fmtPct(row?.benchmark_return_pct)}</small>
						</div>
						<div>
							<dt>Win rate</dt>
							<dd>{row?.win_rate != null ? (row.win_rate * 100).toFixed(0) + '%' : '—'}</dd>
							<small>{row?.closed_trades ?? bot.closed_trades ?? 0} trades</small>
						</div>
						<div><dt>Open positions</dt><dd>{row?.open_positions ?? bot.open_positions ?? 0}</dd></div>
						<div>
							<dt>AI today</dt>
							<dd>${(row?.ai_cost_today_usd ?? bot.llm_cost_today ?? 0).toFixed(2)}</dd>
							<small>{bot.llm_calls_today ?? 0}/{bot.max_llm_calls_per_day} calls</small>
						</div>
						<div>
							<dt>Last decision</dt>
							<dd>{row ? fmtAgo(health?.last_decision_at) : '—'}</dd>
							{#if health?.last_action_type}<small>{health.last_action_type}</small>{/if}
						</div>
					</dl>
					<footer>
						{#if canStop(bot)}
							{#if confirmStop === bot.id}
								{@const closesLive = isLive && (bot.open_positions ?? 0) > 0}
								<button on:click={() => handleStop(bot.id)} disabled={isBusy} aria-busy={isBusy} title={closesLive ? `Closes ${bot.open_positions} live position(s) on Hyperliquid` : ''} class="terminal-button-danger px-2 py-1 text-[12px]">{isBusy ? 'Stopping…' : closesLive ? `Confirm + Close ${bot.open_positions}` : 'Confirm'}</button>
								<button on:click={() => (confirmStop = null)} disabled={isBusy} class="terminal-button px-2 py-1 text-[12px]">Cancel</button>
							{:else}
								<button on:click={() => { stopReview = actionIdentity(bot, network); confirmStop = bot.id; }} disabled={isBusy} class="terminal-button-danger px-2 py-1 text-[12px]">Stop</button>
							{/if}
						{:else if isLive}
							<a href="/bot-factory/{bot.id}" class="terminal-button-danger px-2 py-1 text-[12px]">Review start</a>
						{:else}
							<button on:click={() => handleStart(bot.id)} disabled={isBusy} aria-busy={isBusy} class="terminal-button px-2 py-1 text-[12px] hover:border-emerald-500 hover:bg-emerald-500 hover:text-black">{isBusy ? 'Starting…' : 'Start paper'}</button>
						{/if}
						<button on:click={() => goto(`/bot-factory/editor?id=${bot.id}`)} class="terminal-button px-2 py-1 text-[12px]">Edit</button>
						<button on:click={() => handleClone(bot.id, bot.name)} disabled={isBusy} aria-busy={isBusy} class="terminal-button px-2 py-1 text-[12px]">{isBusy ? '…' : 'Clone'}</button>
						{#if confirmDelete === bot.id}
							<button on:click={() => handleDelete(bot.id)} disabled={isBusy} aria-busy={isBusy} class="terminal-button-danger px-2 py-1 text-[12px]">{isBusy ? 'Deleting…' : 'Confirm'}</button>
							<button on:click={() => (confirmDelete = null)} disabled={isBusy} class="terminal-button px-2 py-1 text-[12px]">Cancel</button>
						{:else}
							<button
								on:click={() => { deleteReview = actionIdentity(bot, network); confirmDelete = bot.id; }}
								class="px-2 py-1 text-[12px] text-sc-ink3 transition-colors hover:text-red-400 disabled:cursor-not-allowed disabled:opacity-40"
								disabled={canStop(bot) || isBusy}
							>Delete</button>
						{/if}
					</footer>
				</article>
			{:else}
				<p class="empty">No bots match this filter.</p>
			{/each}
		</div>
		<p class="note">Returns start at each bot’s first run. The comparison uses {benchmarkSymbol} held over the same period.</p>
	{/if}
</BotWorkspace>
</div>

<style>
	.starting { background: linear-gradient(110deg,#172b45,var(--panel) 65%); border: 1px solid #2b4060; border-radius: 14px; padding: 22px; }
	.starting h2 { font-size: 20px; }
	.intro p, ol, .templates p, dt, .wallet, .filters, .empty, .note { color: var(--muted); font-size: 13px; }
	ol { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 20px; margin-top: 22px; }
	li { display: flex; gap: 12px; }
	li :global(svg), .templates :global(svg) { margin-top: 2px; color: var(--accent); }
	strong { color: #e9f1fe; display: block; margin-bottom: 2px; font-size: 14px; font-weight: 550; }
	.templates, .roster { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,310px),1fr)); gap: 15px; margin: 16px 0; }
	.templates button { text-align: left; border: 1px solid var(--line); background: var(--panel); padding: 18px; border-radius: 14px; }
	.templates button:hover { border-color: #6899ce; background: #162234; }
	.templates button div { display: flex; align-items: center; gap: 8px; font-weight: 550; font-size: 16px; }
	.templates button:not(.blank) div { justify-content: space-between; }
	.templates .blank { border-style: dashed; border-color: #426284; color: var(--accent); }
	.templates p { margin-top: 6px; }
	.filters, .order, footer { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
	.filters input { flex: 1 0 min(240px,100%); }
	.filters > select { width: auto; max-width: 100%; }
	.order { flex-wrap: nowrap; min-width: 0; }
	.clear, .name:hover { color: var(--accent); }
	.roster { grid-template-columns: repeat(auto-fit,minmax(min(100%,495px),1fr)); }
	article { display: flex; flex-direction: column; }
	article header { display: flex; align-items: start; gap: 10px; padding: 16px; }
	.identity { flex: 1; min-width: 0; }
	.identity span.border { border-radius: 5px; }
	.status { max-width: 34%; text-align: right; }
	.name { font-size: 16px; font-weight: 600; }
	dl { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap: 15px; padding: 16px; border-block: 1px solid var(--line); flex: 1; }
	.equity { grid-column: span 2; display: flex; align-items: center; gap: 12px; }
	.equity dd { font-size: 20px; }
	dd { font-size: 15px; font-weight: 550; }
	small { color: var(--muted); font-size: 12px; }
	footer { gap: 6px; padding: 12px 16px; }
	footer button:last-child { margin-left: auto; }
	.empty { padding: 36px; text-align: center; }
	@container factory (max-width: 690px) {
		ol { grid-template-columns: 1fr; gap: 12px; }
		.starting { padding: 16px; }
		.filters input { flex-basis: 100%; max-width: none; }
	}
	@container factory (max-width: 475px) {
		dl { grid-template-columns: repeat(2,minmax(0,1fr)); }
		.equity { justify-content: space-between; }
		.order, .filters > select { width: 100%; }
	}
</style>
