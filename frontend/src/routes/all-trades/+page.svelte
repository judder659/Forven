<script lang="ts">
	import DeskIcon from '$lib/components/trading/desk/DeskIcon.svelte';
	import HistoryStatus from '$lib/components/ui/HistoryStatus.svelte';
	import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';
	import { onMount, onDestroy, tick } from 'svelte';
	import { getForvenAllTrades, getForvenTradesStats, markForvenTradeFailed } from '$lib/api';
	import { ApiError, asRecord } from '$lib/api/core';
	import type { ForvenTrade, ForvenTradesPage, ForvenTradesStats, ForvenTradesQuery } from '$lib/api';
	import { forvenLivePrices } from '$lib/stores/forvenWebSocket';
	import { toNumber, liveUnrealizedUsd } from '$lib/utils/livePnl';
	import RegimeChip from '$lib/components/regime/RegimeChip.svelte';

	export let data: { initialPage: ForvenTradesPage | null; initialStats: ForvenTradesStats | null };

	const STATUSES = ['ALL', 'OPEN', 'CLOSED', 'FAILED'] as const;
	type StatusFilter = (typeof STATUSES)[number];
	const VIEW_KEY = 'forven.trades.view';
	const PAGE_SIZES = [50, 100, 200];

	// Server-sortable columns (label is the header text; key is the API sort param).
	const SORT_LABELS: Record<string, string> = {
		opened_at: 'Opened',
		strategy: 'Strategy',
		asset: 'Asset',
		status: 'Status',
		size: 'Notional',
		pnl_usd: 'Recorded P&L',
		net_pnl_usd: 'Net P&L',
		duration: 'Held'
	};

	interface Col {
		key: string;
		label: string;
		sortKey?: string;
		align?: 'left' | 'right' | 'center';
	}
	const COLUMNS: Col[] = [
		{ key: 'expand', label: '' },
		{ key: 'opened_at', label: 'Opened', sortKey: 'opened_at' },
		{ key: 'strategy', label: 'Strategy', sortKey: 'strategy' },
		{ key: 'asset', label: 'Asset', sortKey: 'asset' },
		{ key: 'side', label: 'Side' },
		{ key: 'type', label: 'Type' },
		{ key: 'regime', label: 'Regime', align: 'center' },
		{ key: 'status', label: 'Status', sortKey: 'status' },
		{ key: 'entry', label: 'Entry', align: 'right' },
		{ key: 'exit', label: 'Exit', align: 'right' },
		{ key: 'notional', label: 'Notional', sortKey: 'size', align: 'right' },
		{ key: 'pnl_usd', label: '$ P&L', sortKey: 'net_pnl_usd', align: 'right' },
		{ key: 'pnl_pct', label: 'P&L / notional', align: 'right' },
		{ key: 'duration', label: 'Held', sortKey: 'duration', align: 'right' },
		{ key: 'actions', label: '', align: 'right' }
	];

	let trades: ForvenTrade[] = data.initialPage?.trades ?? [];
	let total: number = data.initialPage?.total ?? trades.length;
	let stats: ForvenTradesStats | null = data.initialStats ?? null;

	// Filters
	let statusFilter: StatusFilter = 'ALL';
	let assetFilter = '';
	let strategyFilter = '';
	let directionFilter = '';
	let execTypeFilter = '';
	let fromDate = '';
	let toDate = '';
	let search = '';

	// Sort + paging
	let sort = data.initialPage?.sort ?? 'opened_at';
	let sortDir: 'asc' | 'desc' = data.initialPage?.sort_dir === 'asc' ? 'asc' : 'desc';
	let pageSize = 100;
	let offset = 0;

	let list: HTMLDivElement;
	let sequence = 0;
	let statsSequence = 0;
	let loading = false;
	let statsLoading = false;
	let filtersActive = false;
	let showStats = false;
	let showFilters = false;
	let moreColumns = false;
	$: extraCount = [assetFilter, strategyFilter, directionFilter, fromDate, toDate].filter(Boolean).length;
	$: hasActions = trades.some(isOpen);
	$: filtersActive = !!(statusFilter !== 'ALL' || assetFilter || strategyFilter || directionFilter || execTypeFilter || fromDate || toDate || search);

	function rememberList() {
		try {
			sessionStorage.setItem(VIEW_KEY, JSON.stringify({
				statusFilter, assetFilter, strategyFilter, directionFilter, execTypeFilter, fromDate, toDate, search,
				sort, sortDir, pageSize, offset, top: list?.scrollTop ?? 0, left: list?.scrollLeft ?? 0
			}));
		} catch { /* Storage is optional. */ }
	}

	function text(value: unknown): string {
		return typeof value === 'string' ? value : '';
	}

	function nonnegativeInteger(value: unknown): number {
		return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : 0;
	}

	function dateFilter(value: unknown): string {
		if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith('0000')) return '';
		const timestamp = Date.parse(value);
		return Number.isFinite(timestamp) && new Date(timestamp).toISOString().startsWith(value + 'T') ? value : '';
	}

	onMount(() => {
		try {
			const raw = sessionStorage.getItem(VIEW_KEY);
			if (!raw) return;
			const state = asRecord(JSON.parse(raw));
			if (!state) return;
			statusFilter = STATUSES.find(status => status === state.statusFilter) ?? 'ALL';
			assetFilter = text(state.assetFilter);
			strategyFilter = text(state.strategyFilter);
			directionFilter = state.directionFilter === 'long' || state.directionFilter === 'short' ? state.directionFilter : '';
			execTypeFilter = state.execTypeFilter === 'paper' || state.execTypeFilter === 'live' ? state.execTypeFilter : '';
			fromDate = dateFilter(state.fromDate);
			toDate = dateFilter(state.toDate);
			search = text(state.search);
			if (typeof state.sort === 'string' && Object.hasOwn(SORT_LABELS, state.sort)) sort = state.sort;
			if (state.sortDir === 'asc' || state.sortDir === 'desc') sortDir = state.sortDir;
			pageSize = PAGE_SIZES.find(size => size === state.pageSize) ?? pageSize;
			offset = nonnegativeInteger(state.offset);
			const restoring = refreshHistory();
			const restoredSequence = sequence;
			void restoring.then(async () => {
				await tick();
				if (list && sequence === restoredSequence) {
					list.scrollTop = nonnegativeInteger(state.top);
					list.scrollLeft = nonnegativeInteger(state.left);
				}
			});
		} catch { /* Ignore unreadable view state. */ }
	});
	onDestroy(() => { sequence++; statsSequence++; clearTimeout(searchTimer); rememberList(); });
	let error = data.initialPage ? '' : 'Trade history unavailable.';
	let actionError = '';
	let notice = '';
	let busyTradeId = '';
	let expandedId = '';
	let searchTimer: ReturnType<typeof setTimeout> | undefined;

	function buildQuery(): ForvenTradesQuery {
		const q: ForvenTradesQuery = {
			limit: pageSize,
			offset,
			sort,
			sort_dir: sortDir
		};
		if (statusFilter !== 'ALL') q.status = statusFilter;
		if (assetFilter.trim()) q.asset = assetFilter.trim().toUpperCase();
		if (strategyFilter.trim()) q.strategy = strategyFilter.trim();
		if (directionFilter) q.direction = directionFilter;
		if (execTypeFilter) q.execution_type = execTypeFilter;
		if (fromDate) q.opened_from = fromDate;
		if (toDate) q.opened_to = toDate;
		if (search.trim()) q.search = search.trim();
		return q;
	}

	async function loadTrades(reset = false): Promise<void> {
		const id = ++sequence;
		if (reset) offset = 0;
		loading = true;
		error = '';
		try {
			const page = await getForvenAllTrades(buildQuery());
			if (id !== sequence) return;
			if (!page.trades.length && page.total > 0) {
				if (offset > 0) return loadTrades(true);
				throw new Error('Trade history is incomplete.');
			}
			trades = page.trades;
			total = page.total;
		} catch (e) {
			if (id !== sequence) return;
			if (e instanceof ApiError && [401, 403].includes(e.status)) {
				trades = [];
				total = 0;
				expandedId = '';
				statsSequence++;
				stats = null;
				statsLoading = false;
			}
			error = e instanceof Error ? e.message : 'Failed to load trades';
		} finally {
			if (id === sequence) loading = false;
		}
	}

	async function loadStats(): Promise<void> {
		const id = ++statsSequence;
		statsLoading = true;
		stats = null;
		try {
			const { limit, offset: _o, sort: _s, sort_dir: _sd, ...filters } = buildQuery();
			const next = await getForvenTradesStats(filters);
			if (id === statsSequence) stats = next;
		} catch {
			/* stat bar is best-effort; the table is the source of truth */
		} finally {
			if (id === statsSequence) statsLoading = false;
		}
	}

	async function refreshHistory(): Promise<void> {
		await Promise.all([loadTrades(), loadStats()]);
	}

	/** Filter change → reset to page 1 and refresh BOTH the table and the stat bar. */
	async function applyFilters(): Promise<void> {
		clearTimeout(searchTimer);
		notice = '';
		actionError = '';
		trades = [];
		await Promise.all([loadTrades(true), loadStats()]);
	}

	function setStatus(s: StatusFilter): void {
		if (statusFilter === s) return;
		statusFilter = s;
		void applyFilters();
	}

	function onSearchInput(): void {
		clearTimeout(searchTimer);
		sequence++;
		statsSequence++;
		loading = true;
		statsLoading = true;
		stats = null;
		trades = [];
		searchTimer = setTimeout(() => void applyFilters(), 300);
	}

	function clearFilters(): void {
		statusFilter = 'ALL';
		assetFilter = '';
		strategyFilter = '';
		directionFilter = '';
		execTypeFilter = '';
		fromDate = '';
		toDate = '';
		search = '';
		void applyFilters();
	}

	function toggleSort(col: Col): void {
		if (!col.sortKey) return;
		if (sort === col.sortKey) {
			sortDir = sortDir === 'asc' ? 'desc' : 'asc';
		} else {
			sort = col.sortKey;
			sortDir = 'desc';
		}
		void loadTrades(true);
	}

	function toggleExpand(id: string | undefined): void {
		const tid = (id ?? '').trim();
		if (!tid) return;
		expandedId = expandedId === tid ? '' : tid;
	}

	async function nextPage(): Promise<void> {
		if (offset + pageSize >= total) return;
		offset += pageSize;
		await loadTrades();
	}
	async function prevPage(): Promise<void> {
		if (offset === 0) return;
		offset = Math.max(0, offset - pageSize);
		await loadTrades();
	}
	function changePageSize(e: Event): void {
		pageSize = Number((e.target as HTMLSelectElement).value) || 100;
		void loadTrades(true);
	}

	async function handleMarkFailed(trade: ForvenTrade): Promise<void> {
		const tradeId = (trade.id ?? '').trim();
		if (!tradeId || loading || busyTradeId || error || !trades.some(row => row.id === tradeId && isOpen(row))) return;
		const confirmed = window.confirm(
			`Mark trade ${tradeId} as FAILED and release its risk slot?\n\n` +
				'Use this only for a phantom open that never filled — it does NOT send any ' +
				'exchange order. For a real position, use Close on the Live Trading page.'
		);
		if (!confirmed) return;
		busyTradeId = tradeId;
		actionError = '';
		notice = '';
		try {
			const receipt = await markForvenTradeFailed(tradeId);
			if (!receipt.ok || receipt.trade_id !== tradeId || String(receipt.status).toUpperCase() !== 'FAILED') {
				throw new Error(`Marking ${tradeId} failed could not be verified. Review its current state before retrying.`);
			}
			const latest = await getForvenAllTrades({ search: tradeId, limit: 100 });
			if (!latest.trades.some(row => row.id === tradeId && String(row.status).toUpperCase() === 'FAILED')) {
				throw new Error(`Could not confirm the FAILED status of trade ${tradeId}. Review its current state before retrying.`);
			}
			notice = `Trade ${tradeId} is marked FAILED.`;
		} catch (e) {
			actionError = e instanceof Error ? e.message : `Failed to mark ${tradeId} failed`;
		} finally {
			await refreshHistory();
			busyTradeId = '';
		}
	}

	// ---- derivations & formatting -------------------------------------------
	// (toNumber / livePrice / liveUnrealizedUsd live in $lib/utils/livePnl,
	// shared with the global header P&L ticker.)

	function signalData(trade: ForvenTrade): Record<string, unknown> {
		const sd = trade.signal_data;
		if (sd && typeof sd === 'object') return sd as Record<string, unknown>;
		if (typeof sd === 'string' && sd.trim()) {
			try {
				return asRecord(JSON.parse(sd)) ?? {};
			} catch {
				return {};
			}
		}
		return {};
	}

	function notional(t: ForvenTrade): number | null {
		const size = toNumber(t.size);
		const price =
			toNumber(t.fill_entry_price) ?? toNumber(t.entry_price) ?? toNumber(t.signal_entry_price);
		if (size === null || price === null) return null;
		return Math.abs(size * price);
	}

	function realizedUsd(t: ForvenTrade): number | null {
		return String(t.status).toUpperCase() === 'CLOSED' ? measuredNet(t) : null;
	}

	function isOpen(t: ForvenTrade): boolean {
		return String(t.status ?? '').toUpperCase() === 'OPEN';
	}

	/** Dollar P&L shown in the table: realized for closed, LIVE unrealized for open. */
	function effectiveUsd(t: ForvenTrade, prices: Record<string, number>): number | null {
		return isOpen(t) ? liveUnrealizedUsd(t, prices) : realizedUsd(t);
	}

	/** Return on entry notional, derived from the effective dollar P&L —
	 * convention-independent (avoids the stored pnl_pct equity-fraction-vs-margin
	 * unit blend), and live for open trades. */
	function effectivePct(t: ForvenTrade, prices: Record<string, number>): number | null {
		const pnl = effectiveUsd(t, prices);
		const n = notional(t);
		if (pnl === null || n === null || n === 0) return null;
		return (pnl / n) * 100;
	}

	/** Display label for a trade's execution engine. `paper` and `paper_challenger`
	 * are the same simulated stage on two engines (kernel vs legacy per-bar); the
	 * blotter shows one "Paper" label so the distinction isn't user-facing. */
	function execTypeLabel(execType: string | null | undefined): string {
		const v = String(execType ?? '').toLowerCase();
		if (v === 'paper' || v === 'paper_challenger') return 'Paper';
		if (v === 'live') return 'Live';
		if (v === 'simulation') return 'Sim';
		return execType ? String(execType) : '—';
	}

	/** Strategy link target: hop into that strategy's trade on the Paper Trades or
	 * Live Trades page (selecting its session), NOT the strategy-lab container. */
	function tradeHref(t: ForvenTrade): string {
		const sid = strategyId(t);
		if (sid.startsWith('bot:')) return '/bot-factory';
		const live = String(t.execution_type ?? '').toLowerCase() === 'live';
		return `${live ? '/live-trades' : '/paper-trades'}?select=${encodeURIComponent(sid)}`;
	}

	function rMultiple(t: ForvenTrade): number | null {
		const sd = signalData(t);
		const stop = toNumber(sd.stop_loss_price ?? sd.stop_loss);
		const entry = toNumber(t.fill_entry_price) ?? toNumber(t.entry_price);
		const size = toNumber(t.size);
		const pnl = realizedUsd(t);
		if (stop === null || entry === null || size === null || pnl === null) return null;
		const risk = Math.abs(entry - stop) * Math.abs(size);
		if (risk === 0) return null;
		return pnl / risk;
	}

	function durationMs(t: ForvenTrade): number | null {
		const o = t.opened_at ? new Date(t.opened_at).getTime() : NaN;
		if (Number.isNaN(o)) return null;
		const isOpen = String(t.status ?? '').toUpperCase() === 'OPEN';
		const end = t.closed_at
			? new Date(t.closed_at).getTime()
			: isOpen
				? Date.now()
				: NaN;
		if (Number.isNaN(end)) return null;
		return Math.max(0, end - o);
	}

	/** The STRATEGY number (S####) — not the per-execution id (E####, which is the
	 * row's `id`/`display_id`). This is what links to the strategy's detail page. */
	function strategyId(t: ForvenTrade): string {
		return String(t.strategy_id ?? t.strategy ?? '').trim();
	}

	function fmtPrice(value: number | null): string {
		if (value === null) return '—';
		if (Math.abs(value) >= 1) return value.toLocaleString(undefined, { maximumFractionDigits: 4 });
		return value.toLocaleString(undefined, { maximumFractionDigits: 8 });
	}
	function fmtUsd(value: number | null, signed = true): string {
		if (value == null || !Number.isFinite(value)) return '—';
		const abs = Math.abs(value).toLocaleString(undefined, {
			minimumFractionDigits: 2,
			maximumFractionDigits: 2
		});
		if (!signed) return `$${abs}`;
		return `${value >= 0 ? '+' : '-'}$${abs}`;
	}
	function fmtUsdCompact(value: number | null): string {
		if (value === null) return '—';
		const abs = Math.abs(value);
		if (abs >= 1000) return `$${(value / 1000).toLocaleString(undefined, { maximumFractionDigits: 1 })}k`;
		return `$${value.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
	}
	function fmtPct(value: number | null, digits = 2): string {
		if (value === null) return '—';
		return `${value >= 0 ? '+' : ''}${value.toFixed(digits)}%`;
	}
	function fmtRatio(value: number | null): string {
		if (value == null || Number.isNaN(value)) return '—';
		if (!Number.isFinite(value)) return '∞';
		return value.toFixed(2);
	}
	function fmtDuration(ms: number | null): string {
		if (ms === null) return '—';
		const m = Math.floor(ms / 60000);
		if (m < 60) return `${m}m`;
		const h = Math.floor(m / 60);
		const rem = m % 60;
		if (h < 24) return `${h}h${rem ? `${rem}m` : ''}`;
		const d = Math.floor(h / 24);
		const hr = h % 24;
		return `${d}d${hr ? `${hr}h` : ''}`;
	}
	function fmtTs(value: string | null | undefined): string {
		if (!value) return '—';
		const date = new Date(value);
		if (Number.isNaN(date.getTime())) return '—';
		return `${date.toLocaleDateString(undefined, { month: '2-digit', day: '2-digit' })} ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
	}

	function pnlClass(value: number | null): string {
		if (value === null || value === 0) return 'text-sc-ink3';
		return value > 0 ? 'text-emerald-400' : 'text-red-400';
	}
	function statusClass(status: unknown): string {
		const t = String(status ?? '').toUpperCase();
		if (t === 'OPEN') return 'text-sc-ink';
		if (t === 'FAILED') return 'text-red-400';
		if (t === 'CLOSED') return 'text-sc-ink2';
		return 'text-sc-ink3';
	}

	$: showingFrom = total === 0 ? 0 : offset + 1;
	$: showingTo = Math.min(offset + trades.length, total);
	$: winRatePct = stats && stats.win_rate != null && Number.isFinite(stats.win_rate) ? stats.win_rate * 100 : null;
	// Assets seen on the current page — a convenience datalist for the asset filter.
	$: assetOptions = Array.from(
		new Set(trades.map((t) => String(t.asset ?? '').toUpperCase()).filter(Boolean))
	).sort();
</script>
<svelte:window on:pagehide={rememberList} />

<svelte:head><title>All Trades | Forven</title></svelte:head>

<div class="ledger" data-testid="all-trades">
	<header>
		<div class="heading">
			<h1>All Trades</h1>
			<span>{execTypeFilter === 'live' ? 'Live trades' : execTypeFilter === 'paper' ? 'Simulated paper trades' : 'Paper and live trades combined'}</span>
		</div>
		<div class="actions">
			<button type="button" aria-label={loading ? 'Loading…' : 'Refresh'} title="Refresh" on:click={refreshHistory} disabled={loading}>
				<DeskIcon name="reset" />
			</button>
			<button type="button" class="summary-switch" aria-expanded={showStats} aria-controls="trade-stats" on:click={() => showStats = !showStats}>
				{showStats ? 'Hide summary' : 'Show summary'}
			</button>
			<a href={`/pnl-calendar?scope=${execTypeFilter || 'all'}`}><DeskIcon name="clock" /> P&amp;L calendar</a>
		</div>
	</header>
	<div id="trade-stats" class:visible={showStats}>
		{#if stats}
			<div class="stat">
				<span class="stat-label">Net P&L</span>
				<span class="stat-value {pnlClass(stats.net_pnl)}">{fmtUsd(stats.net_pnl)}</span>
				<span class="stat-sub">{coverageNote(stats) || 'realized'}</span>
			</div>
			<div class="stat">
				<span class="stat-label">Open exposure</span>
				<span class="stat-value">{fmtUsd(stats.open_exposure, false)}</span>
				<span class="stat-sub">{stats.open_count} {stats.open_count === 1 ? 'position' : 'positions'}</span>
			</div>
			<div class="stat">
				<span class="stat-label">Trades</span>
				<span class="stat-value">{stats.total}</span>
				<span class="stat-sub">{stats.closed_count} closed · {stats.open_count} open</span>
			</div>
			<div class="stat">
				<span class="stat-label">Win rate</span>
				<span class="stat-value">{winRatePct === null ? '—' : `${winRatePct.toFixed(1)}%`}</span>
				<span class="stat-sub">{stats.wins}W / {stats.losses}L{#if stats.incomplete_count} · measured{/if}</span>
				{#if winRatePct !== null}<div class="meter" aria-hidden="true"><i style:width={Math.min(100, Math.max(0, winRatePct)) + '%'}></i></div>{/if}
			</div>
			<div class="stat">
				<span class="stat-label">Profit factor</span>
				<span class="stat-value">{fmtRatio(stats.profit_factor)}</span>
			</div>
			<div class="stat">
				<span class="stat-label">Avg win / loss</span>
				<span class="stat-value">
					<span class="text-emerald-400">{fmtUsd(stats.avg_win)}</span>
					<span class="text-sc-ink3"> / </span>
					<span class="text-red-400">{fmtUsd(stats.avg_loss)}</span>
				</span>
				<span class="stat-sub">expectancy {fmtUsd(stats.expectancy)}</span>
			</div>
			<div class="stat">
				<span class="stat-label">Best / worst</span>
				<span class="stat-value">
					<span class="text-emerald-400">{fmtUsd(stats.best)}</span>
					<span class="text-sc-ink3"> / </span>
					<span class="text-red-400">{fmtUsd(stats.worst)}</span>
				</span>
			</div>
		{:else}
			<span class="stat-sub">{statsLoading ? 'Loading summary…' : 'Trade summary unavailable'}</span>
		{/if}
	</div>

	<section aria-label="Trade history" class:moreColumns class:hasActions>
	<div class="toolbar">
		<div class="statuses" role="group" aria-label="Trade status">
			{#each STATUSES as status}
				<button type="button" aria-pressed={statusFilter === status} on:click={() => setStatus(status)}>{status}</button>
			{/each}
		</div>
		<input type="search" class="filter-input search" placeholder="Search ID or strategy" aria-label="Search by ID or strategy"
			bind:value={search} on:input={onSearchInput} />
		<select class="filter-input" aria-label="Execution type" bind:value={execTypeFilter} on:change={() => applyFilters()}>
			<option value="">Any type</option>
			<option value="paper">Paper</option>
			<option value="live">Live</option>
		</select>
		<button type="button" class="filters" aria-expanded={showFilters} aria-controls="trade-filters" on:click={() => showFilters = !showFilters}>
			<DeskIcon name="filter" />{showFilters ? 'Hide filters' : 'Filters'}{extraCount ? ' · ' + extraCount : ''}
		</button>
		{#if filtersActive}<button type="button" class="clear" on:click={clearFilters}>Clear</button>{/if}
		<button type="button" class="columns" aria-pressed={moreColumns} on:click={() => moreColumns = !moreColumns}>
			{moreColumns ? 'Fewer columns' : 'More columns'}
		</button>
	</div>
	<div id="trade-filters" hidden={!showFilters}>
			<input
				class="filter-input"
				placeholder="Asset" aria-label="Asset"
				list="asset-options"
				bind:value={assetFilter}
				on:change={() => applyFilters()}
			/>
			<datalist id="asset-options">
				{#each assetOptions as a}<option value={a}></option>{/each}
			</datalist>
			<input
				class="filter-input"
				placeholder="Strategy" aria-label="Strategy"
				bind:value={strategyFilter}
				on:change={() => applyFilters()}
			/>
			<select class="filter-input" aria-label="Trade direction" bind:value={directionFilter} on:change={() => applyFilters()}>
				<option value="">Any side</option>
				<option value="long">Long</option>
				<option value="short">Short</option>
			</select>
			<label class="flex items-center gap-1 text-sc-ink3">
				from <input class="filter-input" type="date" bind:value={fromDate} on:change={() => applyFilters()} />
			</label>
			<label class="flex items-center gap-1 text-sc-ink3">
				to <input class="filter-input" type="date" bind:value={toDate} on:change={() => applyFilters()} />
			</label>
	</div>

	{#if !error && !loading && trades.length}
		<div class="mobile-sort">
			<select class="filter-input" aria-label="Sort trades by" value={sort}
				on:change={event => toggleSort(COLUMNS.find(col => col.sortKey === event.currentTarget.value)!)}>
				{#each COLUMNS.filter(col => col.sortKey) as col}
					<option value={col.sortKey}>{SORT_LABELS[col.sortKey!]}</option>
				{/each}
			</select>
			<button type="button" aria-label={sortDir === 'desc' ? 'Sort ascending' : 'Sort descending'}
				on:click={() => toggleSort({ key: sort, sortKey: sort, label: sort })}>{sortDir === 'desc' ? '↓' : '↑'}</button>
			<span>{showingFrom}–{showingTo} of {total}</span>
		</div>
	{/if}

	{#if actionError}
		<div role="alert" class="px-4 py-2 text-xs text-red-400 border-b border-red-900 bg-red-500/5">{actionError}</div>
	{/if}
	{#if notice}
		<div class="px-4 py-2 text-xs text-emerald-400 border-b border-emerald-900 bg-emerald-500/5">{notice}</div>
	{/if}

	{#if error || !trades.length}
		<HistoryStatus kind="trades" {loading} {error} filtered={filtersActive} clear={clearFilters}
			retry={refreshHistory} />
	{:else}
	<!-- Blotter -->
	<div bind:this={list} class="table-scroll">
		<table aria-busy={loading} class="w-full" aria-label="Trades">
			<thead class="text-sc-ink3 border-b border-sc-line bg-sc-panel sticky top-0 z-10">
				<tr>
					{#each COLUMNS as col}
						<th data-col={col.key} class="px-2 py-2 {col.align === 'right' ? 'text-right' : 'text-left'}"
							aria-sort={col.sortKey && sort === col.sortKey ? (sortDir === 'asc' ? 'ascending' : 'descending') : undefined}>
							{#if col.sortKey}
								<button class="hover:text-sc-ink" on:click={() => toggleSort(col)}>{col.label}
									{#if sort === col.sortKey}<span aria-hidden="true">{sortDir === 'asc' ? ' ▲' : ' ▼'}</span>{/if}
								</button>
							{:else}{col.label}{/if}
						</th>
					{/each}
				</tr>
			</thead>
			<tbody>
				{#if !loading}
					{#each trades as trade (trade.id)}
						{@const sd = signalData(trade)}
						{@const usd = effectiveUsd(trade, $forvenLivePrices)}
						{@const pct = effectivePct(trade, $forvenLivePrices)}
						{@const rowOpen = isOpen(trade)}
						<tr class="record" class:active={expandedId === trade.id}>
							<td data-col="expand" data-label="" class="px-2 py-1.5 text-center">
								<button
									class="text-sc-ink3 hover:text-sc-ink"
									on:click={() => toggleExpand(trade.id)}
									aria-label="Toggle trade {trade.id} detail" aria-expanded={expandedId === trade.id}
								>
									<DeskIcon name={expandedId === trade.id ? 'down' : 'right'} />
								</button>
							</td>
							<td data-col="opened_at" data-label="Opened" class="px-2 py-1.5 text-sc-ink2 whitespace-nowrap">{fmtTs(trade.opened_at)}</td>
							<td data-col="strategy" data-label="Strategy" class="px-2 py-1.5 font-mono">
								{#if strategyId(trade)}
									<a
										class="text-sc-accent hover:underline"
										href={tradeHref(trade)}
										title="Hop into {strategyId(trade)}'s trade on the {String(trade.execution_type ?? '').toLowerCase() === 'live' ? 'Live' : 'Paper'} Trades page"
									>{strategyId(trade)}</a>
								{:else}
									<span class="text-sc-ink3">—</span>
								{/if}
								{#if trade.strategy_name}<small title={trade.strategy_name}>{trade.strategy_name}</small>{/if}
							</td>
							<td data-col="asset" data-label="Asset" class="px-2 py-1.5 text-sc-ink font-bold">
								{String(trade.asset ?? '—').toUpperCase()}
								<small class="combined">{String(trade.direction ?? '—').toUpperCase()}</small>
							</td>
							<td data-col="side" data-label="Side" class="px-2 py-1.5 font-bold {String(trade.direction ?? '').toLowerCase() === 'short' ? 'text-red-400' : 'text-emerald-400'}">
								{String(trade.direction ?? '—').toUpperCase()}
							</td>
							<td data-col="type" data-label="Type" class="px-2 py-1.5">
								<span
									class="rounded-md px-1.5 py-0.5 border text-[11px] uppercase {String(trade.execution_type ?? '').toLowerCase() === 'live'
										? 'border-red-900 text-red-400'
										: 'border-sc-line2 text-sc-ink2'}"
									title={String(trade.execution_type ?? '—')}
								>
									{execTypeLabel(trade.execution_type)}
								</span>
							</td>
							<td data-col="regime" data-label="Regime" class="px-2 py-1.5 text-center">
								{#if trade.regime}
									<RegimeChip mini regime={trade.regime} />
								{:else}
									<span class="text-sc-ink4">—</span>
								{/if}
							</td>
							<td data-col="status" data-label="Status" class="px-2 py-1.5 font-bold {statusClass(trade.status)}">{String(trade.status ?? '—').toUpperCase()}</td>
							<td data-col="entry" data-label="Entry / exit" class="px-2 py-1.5 text-right text-sc-ink2">{fmtPrice(toNumber(trade.fill_entry_price) ?? toNumber(trade.entry_price))}
								<small class="combined">→ {fmtPrice(toNumber(trade.fill_exit_price) ?? toNumber(trade.exit_price))}</small>
							</td>
							<td data-col="exit" data-label="Exit" class="px-2 py-1.5 text-right text-sc-ink2">{fmtPrice(toNumber(trade.fill_exit_price) ?? toNumber(trade.exit_price))}</td>
							<td data-col="notional" data-label="Notional" class="px-2 py-1.5 text-right text-sc-ink2">{fmtUsd(notional(trade), false)}</td>
							<td data-col="pnl_usd" data-label="P&L" class="px-2 py-1.5 text-right font-bold {pnlClass(usd)}">
								{usd === null && String(trade.status).toUpperCase() === 'CLOSED' ? 'Unavailable' : fmtUsd(usd)}{#if rowOpen && usd !== null}<span class="text-sc-ink3 text-[9px] ml-0.5">●</span>{/if}
								<small class="combined">{fmtPct(pct)} of notional</small>
							</td>
							<td data-col="pnl_pct" data-label="P&L / notional" class="px-2 py-1.5 text-right font-bold {pnlClass(pct)}">{fmtPct(pct)}</td>
							<td data-col="duration" data-label="Held" class="px-2 py-1.5 text-right text-sc-ink2 whitespace-nowrap">{fmtDuration(durationMs(trade))}</td>
							<td data-col="actions" data-label="" class="px-2 py-1.5 text-right">
								{#if rowOpen}
									<button
										class="terminal-button-danger text-[12px] py-0.5"
										on:click={() => handleMarkFailed(trade)}
										disabled={Boolean(busyTradeId)}
									>
										{busyTradeId === trade.id ? '…' : 'Mark Failed'}
									</button>
								{:else}
									<span class="text-sc-ink4">—</span>
								{/if}
							</td>
						</tr>
						{#if expandedId === trade.id}
							<tr class="details">
								<td colspan={COLUMNS.length} class="px-6 py-3">
									<div class="facts">
										<div class="detail"><span class="detail-k">Trade ID</span><span class="detail-v font-mono">{trade.id ?? '—'}</span></div>
										<div class="detail"><span class="detail-k">Strategy</span><span class="detail-v font-mono">{trade.strategy_id ?? trade.strategy ?? '—'}{trade.strategy_name ? ` · ${trade.strategy_name}` : ''}</span></div>
										<div class="detail"><span class="detail-k">Source</span><span class="detail-v">{trade.source ?? '—'}{trade.book ? ` · book ${trade.book}` : ''}</span></div>
										<div class="detail"><span class="detail-k">Regime</span><span class="detail-v">{#if trade.regime}<RegimeChip mini regime={trade.regime} />{:else}—{/if}</span></div>
										<div class="detail"><span class="detail-k">Timeframe</span><span class="detail-v">{trade.timeframe ?? '—'}</span></div>

										<div class="detail"><span class="detail-k">Size</span><span class="detail-v">{toNumber(trade.size) === null ? '—' : trade.size} units</span></div>
										<div class="detail"><span class="detail-k">Leverage</span><span class="detail-v">{toNumber(trade.leverage) === null ? '—' : `${trade.leverage}×`}</span></div>
										<div class="detail"><span class="detail-k">Notional</span><span class="detail-v">{fmtUsd(notional(trade), false)}</span></div>
										<div class="detail"><span class="detail-k">R-multiple</span><span class="detail-v {pnlClass(rMultiple(trade))}">{fmtRatio(rMultiple(trade))}{rMultiple(trade) === null ? '' : 'R'}</span></div>

										<div class="detail"><span class="detail-k">Stop loss</span><span class="detail-v">{fmtPrice(toNumber(sd.stop_loss_price ?? sd.stop_loss))}</span></div>
										<div class="detail"><span class="detail-k">Take profit</span><span class="detail-v">{fmtPrice(toNumber(sd.take_profit_price ?? sd.take_profit))}</span></div>
										<div class="detail"><span class="detail-k">Close reason</span><span class="detail-v">{String(sd.close_reason ?? '—')}</span></div>
										<div class="detail"><span class="detail-k">Close source</span><span class="detail-v">{String(sd.close_price_source ?? '—')}</span></div>

										<div class="detail"><span class="detail-k">Entry signal / fill</span><span class="detail-v">{fmtPrice(toNumber(trade.signal_entry_price))} / {fmtPrice(toNumber(trade.fill_entry_price))}</span></div>
										<div class="detail"><span class="detail-k">Exit signal / fill</span><span class="detail-v">{fmtPrice(toNumber(trade.signal_exit_price))} / {fmtPrice(toNumber(trade.fill_exit_price))}</span></div>
										<div class="detail"><span class="detail-k">Slippage in / out</span><span class="detail-v">{toNumber(trade.entry_slippage_bps) ?? '—'} / {toNumber(trade.exit_slippage_bps) ?? '—'} bps</span></div>
										<div class="detail"><span class="detail-k">Recorded fees · before verification</span><span class="detail-v">{toNumber(trade.fees_pct) === null ? '—' : `${(Number(trade.fees_pct) * 100).toFixed(3)}%`}</span></div>

										<div class="detail"><span class="detail-k">Opened</span><span class="detail-v">{fmtTs(trade.opened_at)}</span></div>
										<div class="detail"><span class="detail-k">Closed</span><span class="detail-v">{fmtTs(trade.closed_at)}</span></div>
										<div class="detail"><span class="detail-k">Held</span><span class="detail-v">{fmtDuration(durationMs(trade))}</span></div>
										<div class="detail"><span class="detail-k">Recorded P&L · before verification</span><span class="detail-v">{fmtUsd(toNumber(trade.pnl_usd) ?? toNumber(trade.pnl))}</span></div>
										<div class="detail"><span class="detail-k">Recorded net P&L % · before verification</span><span class="detail-v {pnlClass(toNumber(trade.net_pnl_pct))}">{toNumber(trade.net_pnl_pct) === null ? '—' : `${(Number(trade.net_pnl_pct) * 100).toFixed(3)}%`}</span></div>
									</div>
								</td>
							</tr>
						{/if}
					{/each}
				{/if}
			</tbody>
		</table>
	</div>

	<!-- Pagination -->
	<div class="pagination">
		<div class="flex items-center gap-2">
			<button class="terminal-button text-[12px]" on:click={prevPage} disabled={offset === 0 || loading}>Prev</button>
			<button
				class="terminal-button text-[12px]"
				on:click={nextPage}
				disabled={offset + pageSize >= total || loading}
			>
				Next
			</button>
		</div>
		<span class="text-sc-ink3">{showingFrom}–{showingTo} of {total}</span>
		<label class="flex items-center gap-1 text-sc-ink3">
			rows
			<select class="filter-input" value={pageSize} on:change={changePageSize}>
				{#each PAGE_SIZES as size}<option value={size}>{size}</option>{/each}
			</select>
		</label>
	</div>
	{/if}
	</section>
</div>

<style>
	.ledger {
		max-width:1440px; height:100%; margin:auto; padding:clamp(12px,1.65vw,26px);
		container:ledger / inline-size; display:flex; flex-direction:column; gap:15px;
		color:#e4edfc; font-size:14px; font-variant-numeric:tabular-nums; overflow-wrap:anywhere;
		--line:#253146; --sub:#a4b5cc; --accent:#8dbfff;
	}
	header,.heading,.actions,.actions > *,.toolbar,.filters,.pagination,.statuses,.mobile-sort {
		display:flex; align-items:center; gap:8px; flex-wrap:wrap;
	}
	header,.pagination { justify-content:space-between; }
	.heading { gap:3px 12px; }
	h1 { font-weight:600; font-size:24px; letter-spacing:-.65px; line-height:1.3; }
	.heading span,.stat-sub,.detail-k,.mobile-sort,.pagination,small { font-size:12px; color:var(--sub); }
	.actions > *,.toolbar > button,.filter-input,.mobile-sort button,.pagination button {
		background:#111a28; color:#c1d3ec; font-weight:500; border-radius:8px; min-height:36px;
		font-size:13px; border:1px solid #2b3b52; padding:7px 11px; max-width:100%; min-width:0;
	}
	.actions > *:hover,.toolbar button:is(:hover,[aria-expanded=true],[aria-pressed=true]),.mobile-sort button:hover,.pagination button:hover {
		background:#20314a; color:white;
	}
	button:disabled {opacity:.5}
	.actions .summary-switch,.mobile-sort { display:none; }
	#trade-stats { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)) .8fr 1.35fr 1.35fr; gap:1px; background:var(--line); border:1px solid var(--line); border-radius:14px; overflow:hidden; flex-shrink:0; }
	#trade-stats > .stat-sub { grid-column:1/-1; padding:16px; background:#101824; }
	.stat { background:#101824; padding:15px clamp(12px,1.25cqi,18px); display:flex; flex-direction:column; gap:5px; }
	.stat:first-child { background:linear-gradient(120deg,#182c44,#101824); }
	.stat-label { font-size:13px; color:var(--sub); }
	.stat-value { font-size:clamp(17px,1.5cqi,21px); font-weight:600; letter-spacing:-.45px; line-height:1.2; }
	.stat:nth-last-child(-n+2) .stat-value { font-size:15px; }
	.meter { margin-top:3px; background:#ff94a1; height:4px; border-radius:5px; overflow:hidden; max-width:110px; }
	.meter i { display:block; height:100%; background:#59dabc; }
	section { border:1px solid var(--line); border-radius:14px; background:#101824; display:flex; flex-direction:column; min-height:280px; overflow:hidden; }
	.toolbar { padding:14px 16px; }
	.toolbar .clear { color:var(--accent); background:none; border:none; }
	.filter-input { background:#0b121d; color:#dce9fc; font-weight:400; }
	.filter-input:focus { border-color:var(--accent); }
	.search { flex:1 1 175px; }
	.statuses { flex-wrap:nowrap; background:#0b121d; border:1px solid #2b3b52; padding:3px; gap:3px; border-radius:9px; font-size:12px; font-weight:500; }
	.statuses button { color:var(--sub); border-radius:6px; padding:5px 11px; }
	#trade-filters:not([hidden]) { display:grid; gap:8px; grid-template-columns:repeat(3,minmax(0,1fr)) auto auto; padding:0 16px 14px; font-size:13px; }
	.table-scroll { overflow:auto; min-height:150px; border-top:1px solid var(--line); }
	table { font-size:13px; }
	thead { background:#0d1521; color:var(--sub); }
	th { font-size:12px; font-weight:500; white-space:nowrap; }
	th[aria-sort] { color:var(--accent); }
	.record { border-bottom:1px solid var(--line); }
	.record td { padding-block:10px; }
	.record:hover,.record.active { background:#162234; }
	.record.active { box-shadow: inset 2px 0 var(--accent); }
	small { display:block; margin-top:3px; font-weight:400; font-size:11.5px; }
	[data-col=strategy] small { max-width:160px; white-space:nowrap; text-overflow:ellipsis; overflow:hidden; }
	[data-col=expand] button { padding:6px; display:flex; align-items:center; justify-content:center; border-radius:7px; }
	[data-col=expand] button:hover,[data-col=expand] button[aria-expanded=true] { background:#20314a; color:var(--accent); }
	[data-col=expand] { width:42px; }
	[data-col=actions] button { white-space:nowrap; }
	section:not(.moreColumns) [data-col]:is([data-col=side],[data-col=regime],[data-col=exit],[data-col=pnl_pct]),
	section:not(.hasActions) [data-col=actions],.moreColumns .combined {display:none}
	.details { background:#0e1622; border-bottom:1px solid var(--line); box-shadow:inset 2px 0 var(--accent); }
	.facts { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:14px 18px; padding:4px 0; }
	.detail { display:grid; gap:3px; align-content:start; }
	.pagination { padding:10px 16px; }
	.pagination button,.pagination .filter-input { padding:5px 10px; min-height:32px; }
	@container ledger (max-width:1170px) {
		#trade-stats {grid-template-columns:repeat(4,minmax(0,1fr))}
		.stat {padding:12px 14px}
		.stat:nth-last-child(2) {grid-column:span 2}
		#trade-filters:not([hidden]) {grid-template-columns:repeat(3,minmax(0,1fr))}
	}
	@container ledger (max-width:950px) {
		section {flex-shrink:0}
		.table-scroll {max-height:70dvh}
		.actions .summary-switch,.mobile-sort {display:flex}
		#trade-stats:not(.visible),thead,.columns,.record [data-col=actions]:not(:has(button)),.record [data-col=regime],.record [data-col=side],.record [data-col=exit],.record [data-col=pnl_pct] {display:none}
		.mobile-sort {padding:0 12px 12px}
		.mobile-sort span {margin-left:auto}
		.mobile-sort button {font-size:16px; line-height:1}
		.mobile-sort select {flex:1;max-width:180px}
		table,tbody,.details,.details td,.moreColumns .combined {display:block}
		.record {display:grid;grid-template-columns:repeat(4,minmax(0,1fr)) 38px;gap:14px 8px; padding:14px}
		.record td {padding:0; text-align:left; min-width:0; white-space:normal}
		.record td::before {content:attr(data-label);display:block;color:var(--sub);line-height:1.4;margin-bottom:4px;font-size:12px;font-weight:400}
		.record [data-col=expand] {grid-area:1/5}
		.record [data-col=asset] {grid-area:1/1}
		.record [data-col=strategy] {grid-area:1/2}
		.record [data-col=strategy] small {white-space:normal}
		.record [data-col=type] {grid-area:1/3}
		.record [data-col=status] {grid-area:1/4}
		.record [data-col=actions] {grid-column:3/5; text-align:right}
		.facts {grid-template-columns:repeat(3,minmax(0,1fr))}
	}
	@container ledger (max-width:640px) {
		h1 {font-size:21px}
		.toolbar {padding:12px}
		#trade-stats {grid-template-columns:repeat(2,minmax(0,1fr))}
		.stat:nth-last-child(2) {grid-column:auto}
		.stat:last-child {grid-column:span 2}
		.statuses {width:100%}
		.statuses button {flex:1; padding-inline:3px}
		#trade-filters:not([hidden]) {grid-template-columns:repeat(2,minmax(0,1fr));padding-inline:12px}
		#trade-filters label {grid-column:1/-1}
		#trade-filters label input {margin-left:auto; width:78%}
		.record {grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px}
		.record [data-col=expand] {grid-area:1/3; justify-self:end}
		.record [data-col=strategy] {grid-column:2/-1; padding-right:30px}
		.record [data-col=type] {grid-area:2/1}
		.record [data-col=status] {grid-area:2/2}
		.record [data-col=opened_at] {grid-area:2/3}
		.record [data-col=actions] {grid-column:2/-1}
		.details td {padding:14px}
		.facts {grid-template-columns:repeat(2,minmax(0,1fr))}
	}
	@media (max-height:780px) {section {flex-shrink:0}.table-scroll {max-height:65dvh}}
</style>
