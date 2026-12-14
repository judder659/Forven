<script lang="ts">
	import { onMount, tick } from 'svelte';
	import { getResultsPage } from '$lib/api';
	import StrategyLink from '$lib/components/ui/StrategyLink.svelte';
	import SortableTh from '$lib/components/ui/SortableTh.svelte';

	type SortField =
		| 'created'
		| 'strategy'
		| 'symbol'
		| 'timeframe'
		| 'type'
		| 'return'
		| 'cagr'
		| 'sharpe'
		| 'drawdown'
		| 'win_rate'
		| 'trades'
		| 'profit_factor'
		| 'months';
	type SortDirection = 'asc' | 'desc';
	type ResultWithExtras = Awaited<ReturnType<typeof getResultsPage>>['items'][number];
	let currentEngine: number | undefined;

	const pageSize = 50;
	const viewKey = 'forven.backtests.view';
	let offset = 0;
	let total = 0;
	let remoteCapped = false;
	let symbolOptions = ['all'];
	let typeOptions = ['all'];
	let list: HTMLDivElement;
	let revision = 0;
	let lastQuery = '';
	let mounted = false;
	let timer: ReturnType<typeof setTimeout>;
	let restore: { top: number; left: number } | null = null;

	let loading = true;
	let error = '';
	let sortedResults: ResultWithExtras[] = [];
	let search = '';
	let symbolFilter = 'all';
	let typeFilter = 'all';
	let sortBy: SortField = 'created';
	let sortDirection: SortDirection = 'desc';

	function remember() {
		try {
			sessionStorage.setItem(viewKey, JSON.stringify({
				search, symbolFilter, typeFilter, sortBy, sortDirection, offset,
				top: list.scrollTop, left: list.scrollLeft
			}));
		} catch { /* Session storage can be disabled. */ }
	}

	onMount(() => {
		try {
			const saved = sessionStorage.getItem(viewKey);
			if (saved) {
				const state = JSON.parse(saved);
				({ search, symbolFilter, typeFilter, sortBy, sortDirection, offset } = state);
				restore = state;
				symbolOptions = [...new Set(['all', symbolFilter])];
				typeOptions = [...new Set(['all', typeFilter])];
			}
		} catch { /* Start with defaults. */ }
		mounted = true;
		window.addEventListener('pagehide', remember);
		return () => {
			remember();
			window.removeEventListener('pagehide', remember);
			revision++;
			clearTimeout(timer);
		};
	});

	$: if (mounted) queue(JSON.stringify([search, symbolFilter, typeFilter, sortBy, sortDirection]));

	function queue(query: string) {
		if (query === lastQuery) return;
		const first = !lastQuery;
		if (!first) { offset = 0; restore = null; }
		lastQuery = query;
		clearTimeout(timer);
		revision++;
		loading = true;
		timer = setTimeout(loadResults, first ? 0 : 85);
	}

	async function loadResults(): Promise<void> {
		const id = ++revision;
		loading = true;
		error = '';
		try {
			const page = await getResultsPage({
				search: search.trim(), symbol: symbolFilter === 'all' ? '' : symbolFilter,
				kind: typeFilter === 'all' ? '' : typeFilter, sort: sortBy, direction: sortDirection,
				offset, limit: pageSize
			});
			if (id !== revision) return;
			sortedResults = page.items;
			currentEngine = page.current_engine_version;
			total = page.total;
			offset = page.offset;
			remoteCapped = page.remote_capped;
			symbolOptions = [...new Set(['all', ...page.symbols, symbolFilter])];
			typeOptions = [...new Set(['all', ...page.types, typeFilter])];
			loading = false;
			await tick();
			if (id !== revision) return;
			list.scrollTop = restore?.top ?? 0;
			list.scrollLeft = restore?.left ?? list.scrollLeft;
			restore = null;
		} catch (err) {
			if (id === revision) error = err instanceof Error ? err.message : 'Failed to load backtests';
		} finally {
			if (id === revision) loading = false;
		}
	}

	function resultStrategyId(result: ResultWithExtras): string {
		return String(result.lifecycle_strategy_id || result.strategy_id || '').trim();
	}

	function resultType(result: ResultWithExtras): string {
		return String(result.result_type || 'backtest').trim().toLowerCase() || 'backtest';
	}

	function formatDateTime(value: string | null | undefined): string {
		if (!value) return '-';
		const date = new Date(value);
		if (Number.isNaN(date.getTime())) return '-';
		return `${date.toLocaleDateString()} ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
	}

	function formatDate(value: string | null | undefined): string {
		if (!value) return '-';
		const date = new Date(value);
		if (Number.isNaN(date.getTime())) return '-';
		return date.toLocaleDateString();
	}

	function formatPercent(value: number | null | undefined, decimals = 2): string {
		if (value === null || value === undefined || !Number.isFinite(value)) return '-';
		return `${value.toFixed(decimals)}%`;
	}

	function formatNumber(value: number | null | undefined, decimals = 2): string {
		if (value === null || value === undefined || !Number.isFinite(value)) return '-';
		return value.toFixed(decimals);
	}

	function formatMonths(value: number | null | undefined): string {
		if (value === null || value === undefined || !Number.isFinite(value)) return '-';
		if (value < 1) return value.toFixed(2);
		return value.toFixed(1);
	}

	function metricClass(kind: 'return' | 'sharpe' | 'drawdown' | 'win_rate' | 'profit_factor', value: number | null | undefined): string {
		if (value === null || value === undefined || !Number.isFinite(value)) return 'text-sc-ink3';
		switch (kind) {
			case 'return':
				return value >= 0 ? 'text-emerald-400' : 'text-red-400';
			case 'sharpe':
				if (value >= 1.0) return 'text-emerald-400';
				if (value >= 0.5) return 'text-emerald-300';
				if (value > 0) return 'text-yellow-300';
				return 'text-red-400';
			case 'drawdown':
				if (value <= 20) return 'text-emerald-400';
				if (value <= 35) return 'text-yellow-300';
				return 'text-red-400';
			case 'win_rate':
				if (value >= 55) return 'text-emerald-400';
				if (value >= 45) return 'text-yellow-300';
				return 'text-red-400';
			case 'profit_factor':
				if (value >= 1.5) return 'text-emerald-400';
				if (value >= 1.0) return 'text-yellow-300';
				return 'text-red-400';
		}
	}

	function verdictClass(verdict: string | undefined): string {
		const normalized = String(verdict ?? '').trim().toLowerCase();
		if (normalized.includes('promising') || normalized.includes('robust')) {
			return 'border-emerald-800 bg-emerald-950/20 text-emerald-300';
		}
		if (normalized.includes('marginal')) {
			return 'border-yellow-800 bg-yellow-950/20 text-yellow-300';
		}
		if (normalized.includes('weak') || normalized.includes('failed') || normalized.includes('not robust')) {
			return 'border-red-800 bg-red-950/20 text-red-300';
		}
		return 'border-sc-line2 bg-sc-panel2 text-sc-ink2';
	}

	function toggleSort(field: SortField): void {
		if (sortBy === field) {
			sortDirection = sortDirection === 'desc' ? 'asc' : 'desc';
			return;
		}
		sortBy = field;
		sortDirection = field === 'drawdown' ? 'asc' : 'desc';
	}

	$: filtered = !!search || typeFilter !== 'all' || symbolFilter !== 'all';
	$: loadedSummary = loading ? 'Loading…' : error ? 'History unavailable' :
		total ? `${offset + 1}–${offset + sortedResults.length} of ${total} results` : '0 results';
</script>

<svelte:head>
	<title>All Backtests | Forven</title>
	<meta name="description" content="Sortable backtest result inventory for strategy containers." />
</svelte:head>

<div class="h-full flex flex-col overflow-auto">
	<div class="px-4 py-3 bg-sc-panel border-b border-sc-line flex-shrink-0">
		<div class="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
			<div>
				<div class="mb-1">
					<a href="/lab" class="text-xs text-sc-ink3 uppercase tracking-wider transition-colors hover:text-sc-ink">The Forge</a>
				</div>
				<h1 class="text-[22px] font-semibold tracking-[-0.01em] text-sc-ink">All Backtests</h1>
				<p role="status" class="mt-1 text-xs text-sc-ink3">{loadedSummary}</p>
				{#if remoteCapped}<p class="text-xs text-amber-300">Remote history is limited to the latest 5,000 remote results.</p>{/if}
			</div>
			<div class="flex items-center gap-2 self-start md:self-auto">
				<a
					href="/lab"
					class="text-xs border border-sc-line2 px-3 py-1.5 text-sc-ink2 transition-colors hover:border-sc-ink hover:text-sc-ink"
				>
					Back to Forge
				</a>
				<button
					type="button"
					on:click={loadResults}
					disabled={loading}
					class="rounded-md text-[12px] border border-sc-line2 px-3 py-1.5 text-sc-ink2 transition-colors hover:border-sc-ink hover:text-sc-ink disabled:opacity-40"
				>
					{loading ? 'Loading...' : 'Refresh'}
				</button>
			</div>
		</div>
	</div>

	<section class="flex-1 flex flex-col overflow-hidden min-h-[500px]">
		<div class="border-b border-sc-line px-4 py-2 flex items-center gap-2 flex-wrap bg-sc-panel">
			<input
				type="text"
				aria-label="Search backtests" bind:value={search}
				placeholder="Search strategy, result id, symbol..."
				class="rounded-md bg-sc-bg border border-sc-line2 px-3 py-1.5 text-xs w-full focus:outline-none focus:border-sc-ink sm:w-80"
			/>
			<select
				aria-label="Filter by symbol"
				bind:value={symbolFilter}
				class="terminal-input !w-full !py-1 !px-2 text-xs sm:!w-44"
			>
				{#each symbolOptions as symbol}
					<option value={symbol}>{symbol === 'all' ? 'All symbols' : symbol}</option>
				{/each}
			</select>
			<select
				aria-label="Filter by result type"
				bind:value={typeFilter}
				class="terminal-input !w-full !py-1 !px-2 text-xs sm:!w-44"
			>
				{#each typeOptions as type}
					<option value={type}>{type === 'all' ? 'All types' : type}</option>
				{/each}
			</select>
			{#if filtered}
				<button class="terminal-button" on:click={() => { search = ''; symbolFilter = typeFilter = 'all'; }}>Clear filters</button>
			{/if}
			<div class="ml-auto flex gap-2">
				<button class="terminal-button" disabled={loading || offset === 0} on:click={() => { offset -= pageSize; void loadResults(); }}>Previous</button>
				<button class="terminal-button" disabled={loading || !!error || offset + pageSize >= total} on:click={() => { offset += pageSize; void loadResults(); }}>Next</button>
			</div>
		</div>

		{#if error}
			<div class="border-b border-red-900 bg-red-500/5 px-4 py-2 text-xs text-red-400">{error}</div>
		{/if}

		<div bind:this={list} class="flex-1 overflow-auto bg-sc-bg">
			<table class="w-full min-w-[1280px] text-xs">
				<thead class="sticky top-0 z-10 bg-sc-panel2">
					<tr class="border-b border-sc-line text-sc-ink3">
						<th class="py-2 px-2 text-left">Backtest</th>
						<SortableTh field="strategy" label="Strategy" active={sortBy === 'strategy'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="symbol" label="Pair" active={sortBy === 'symbol'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="timeframe" label="TF" active={sortBy === 'timeframe'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="type" label="Type" active={sortBy === 'type'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="return" label="Return" active={sortBy === 'return'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} title="Total return over the tested window." />
						<SortableTh field="cagr" label="CAGR" active={sortBy === 'cagr'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} title="Annualized return when available." />
						<SortableTh field="sharpe" label="Sharpe" active={sortBy === 'sharpe'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="drawdown" label="Max DD" active={sortBy === 'drawdown'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="win_rate" label="Win%" active={sortBy === 'win_rate'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="trades" label="Trades" active={sortBy === 'trades'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="profit_factor" label="PF" active={sortBy === 'profit_factor'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<SortableTh field="months" label="Months" active={sortBy === 'months'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
						<th class="py-2 px-2 text-left">Window</th>
						<th class="py-2 px-2 text-left">Verdict</th>
						<SortableTh field="created" label="Created" active={sortBy === 'created'} direction={sortDirection} on:sort={(e) => toggleSort(e.detail as SortField)} />
					</tr>
				</thead>
				<tbody>
					{#if loading}
						<tr><td colspan="16" class="py-8 text-center text-sc-ink3">Loading backtests...</td></tr>
					{:else if error}
						<tr><td colspan="16" class="p-4">Refresh to try again.</td></tr>
					{:else if !total && !filtered}
						<tr><td colspan="16" class="p-4">No backtests yet. <a class="underline" href="/backtest/new?example=1">Try an example</a></td></tr>
					{:else if sortedResults.length === 0}
						<tr><td colspan="16" class="py-8 text-center text-sc-ink3">No backtests match this view.</td></tr>
					{:else}
						{#each sortedResults as result (result.id)}
							{@const strategyId = resultStrategyId(result)}
							{@const stamped = Number.isSafeInteger(result.engine_version) && (result.engine_version ?? 0) > 0}
							{@const stale = stamped && currentEngine != null && result.engine_version !== currentEngine}
							<tr class="border-t border-sc-line hover:bg-sc-panel2">
								<td class="py-2 px-2 font-mono text-sc-ink2">
									<div class="text-sc-ink">{result.id}</div>
									<div class="mt-0.5 text-[10px] text-sc-ink3">{result.job_id}</div>
									{#if stale}
										<div class="mt-1 text-xs text-amber-300">Engine {result.engine_version} · Rerun on engine {currentEngine}</div>
									{:else}
										<div class="mt-1 text-xs text-sc-ink3">{stamped ? `Engine ${result.engine_version}` : 'Engine unrecorded'}</div>
									{/if}
								</td>
								<td class="py-2 px-2 max-w-[360px]">
									<StrategyLink
										strategyId={strategyId}
										label={result.strategy_name || strategyId || 'Unknown Strategy'}
										returnTo="/lab/backtests"
										className="max-w-full truncate bg-transparent border-0 px-0 py-0 text-left text-sc-ink hover:text-emerald-400"
										titlePrefix="Open strategy container"
									/>
									{#if strategyId}
										<div class="mt-0.5 font-mono text-[10px] text-sc-ink3">{strategyId}</div>
									{/if}
								</td>
								<td class="py-2 px-2 font-mono text-sc-ink2">{result.symbol || '-'}</td>
								<td class="py-2 px-2 font-mono text-sc-ink2">{result.timeframe || '-'}</td>
								<td class="py-2 px-2">
									<span class="rounded-md border border-sc-line2 bg-sc-panel2 px-1.5 py-0.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink2">{resultType(result)}</span>
								</td>
								<td class={`py-2 px-2 font-mono ${metricClass('return', result.total_return)}`}>{formatPercent(result.total_return)}</td>
								<td class={`py-2 px-2 font-mono ${metricClass('return', result.annualized_return_pct)}`}>{formatPercent(result.annualized_return_pct)}</td>
								<td class={`py-2 px-2 font-mono ${metricClass('sharpe', result.sharpe_ratio)}`}>{formatNumber(result.sharpe_ratio)}</td>
								<td class={`py-2 px-2 font-mono ${metricClass('drawdown', result.max_drawdown)}`}>{formatPercent(result.max_drawdown)}</td>
								<td class={`py-2 px-2 font-mono ${metricClass('win_rate', result.win_rate)}`}>{formatPercent(result.win_rate, 1)}</td>
								<td class="py-2 px-2 font-mono text-sc-ink2">{formatNumber(result.total_trades, 0)}</td>
								<td class={`py-2 px-2 font-mono ${result.profit_factor_is_infinite ? 'text-emerald-400' : metricClass('profit_factor', result.profit_factor)}`}>
									{result.profit_factor_is_infinite ? 'Inf' : formatNumber(result.profit_factor)}
								</td>
								<td class="py-2 px-2 font-mono text-sc-ink2">{formatMonths(result.backtest_months)}</td>
								<td class="py-2 px-2 text-sc-ink3">{formatDate(result.start)} to {formatDate(result.end)}</td>
								<td class="py-2 px-2">
									<span class={`border px-1.5 py-0.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] ${stale ? 'border-amber-800 text-amber-300' : verdictClass(result.verdict)}`}>
										{stale ? 'Historical · ' : ''}{result.verdict || '-'}
									</span>
								</td>
								<td class="py-2 px-2 text-sc-ink3">{formatDateTime(result.created_at)}</td>
							</tr>
						{/each}
					{/if}
				</tbody>
			</table>
		</div>
	</section>
</div>
