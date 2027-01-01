<script lang="ts">
	import HistoryStatus from '$lib/components/ui/HistoryStatus.svelte';
	import { onMount, tick } from 'svelte';
	import { getResultsPage } from '$lib/api';
	import { buildStrategyHref } from '$lib/utils/strategyLinks';
	import { parseUtc } from '$lib/utils/forge/time';
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import SortableTh from '$lib/components/ui/SortableTh.svelte';

	const sortLabels = {
		created: 'Created', strategy: 'Strategy', symbol: 'Market', timeframe: 'Timeframe', type: 'Type',
		return: 'Return', cagr: 'CAGR', sharpe: 'Sharpe', drawdown: 'Max DD', win_rate: 'Win rate',
		trades: 'Trades', profit_factor: 'Profit factor', months: 'Months',
	};
	type SortField = keyof typeof sortLabels;
	const columns: SortField[] = ['strategy', 'symbol', 'return', 'sharpe', 'drawdown', 'win_rate', 'trades'];
	type SortDirection = 'asc' | 'desc';
	type ResultWithExtras = Awaited<ReturnType<typeof getResultsPage>>['items'][number];
	let currentEngine: number | undefined;
	let expanded = new Set<string>();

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
				top: list.scrollTop, left: list.scrollLeft, expanded: [...expanded]
			}));
		} catch { /* Session storage can be disabled. */ }
	}

	onMount(() => {
		try {
			const saved = sessionStorage.getItem(viewKey);
			if (saved) {
				const state = JSON.parse(saved);
				if (typeof state.search !== 'string' || typeof state.symbolFilter !== 'string' || typeof state.typeFilter !== 'string'
					|| !Object.hasOwn(sortLabels, state.sortBy) || !['asc', 'desc'].includes(state.sortDirection)
					|| !Number.isSafeInteger(state.offset) || state.offset < 0) throw new Error('Invalid saved view');
				({ search, symbolFilter, typeFilter, sortBy, sortDirection, offset } = state);
				if (Array.isArray(state.expanded)) expanded = new Set(state.expanded);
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
			if (!page.items.length && page.total > 0) {
				if (!offset) throw new Error('Backtest history is incomplete.');
				offset = 0;
				return loadResults();
			}
			sortedResults = page.items;
			expanded = new Set(page.items.filter(row => expanded.has(row.id)).map(row => row.id));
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

	const day = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
	const time = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'UTC' });
	function formatDate(value: string | null | undefined, clock = false) {
		const stamp = parseUtc(value);
		return stamp == null ? '—' : clock ? time.format(stamp) + ' UTC' : day.format(stamp);
	}

	function number(value: number | null | undefined, decimals = 2, suffix = '') {
		return value != null && Number.isFinite(value) ? value.toFixed(decimals) + suffix : '—';
	}

	function additionalMetrics(row: ResultWithExtras) {
		return {
			months: number(row.backtest_months, (row.backtest_months ?? 0) < 1 ? 2 : 1),
			cagr: number(row.annualized_return_pct, 2, '%'),
			profit_factor: row.profit_factor_is_infinite ? 'Inf' : number(row.profit_factor),
		};
	}

	function tone(verdict?: string) {
		switch (verdict?.trim().toLowerCase()) {
			case 'promising': case 'robust': return 'gain';
			case 'weak': case 'failed': case 'not robust': return 'loss';
			case 'marginal': return 'caution';
			default: return '';
		}
	}

	function describe(results: ResultWithExtras[]) {
		let positive = 0, negative = 0, flat = 0, unavailable = 0, scale = 0;
		for (const { total_return: value } of results) {
			if (value == null || !Number.isFinite(value)) { unavailable++; continue; }
			scale = Math.max(scale, Math.abs(value));
			if (value > 0) positive++;
			else if (value < 0) negative++;
			else flat++;
		}
		return { scale, buckets: [
			{ label: 'positive', count: positive, color: '#59dabc' },
			{ label: 'negative', count: negative, color: '#ff94a1' },
			{ label: 'flat', count: flat, color: '#8dbfff' },
			{ label: 'unavailable', count: unavailable, color: '#7587a2' },
		] };
	}
	$: returns = describe(sortedResults);

	function toggle(id: string) {
		if (expanded.has(id)) expanded.delete(id);
		else expanded.add(id);
		expanded = new Set(expanded);
	}

	function clearFilters() {
		search = '';
		symbolFilter = typeFilter = 'all';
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
	<title>Backtest history | Forven</title>
	<meta name="description" content="Sortable backtest result inventory for strategy containers." />
</svelte:head>

<div class="history" data-testid="backtest-history">
	<header>
		<div class="title">
			<h1>Backtest history</h1>
			<span role="status">{loadedSummary}</span>
		</div>
		<div class="actions">
			<button type="button" on:click={loadResults} disabled={loading} aria-label="Refresh" title="Refresh results"><AgentIcon name="refresh" /></button>
			<a href="/lab">The Forge</a>
			<a href="/backtest/new" class="primary"><AgentIcon name="plus" />New backtest</a>
		</div>
	</header>

	<section aria-label="Saved results">
		<div class="filters">
			<label class="search">
				<svg aria-hidden="true" viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="2">
					<circle cx="10" cy="10" r="7"/><path d="m15 15 6 6" />
				</svg>
				<input type="search" aria-label="Search backtests" bind:value={search} placeholder="Search strategy, ID or market" />
			</label>
			<select aria-label="Filter by symbol" bind:value={symbolFilter}>
				{#each symbolOptions as symbol}
					<option value={symbol}>{symbol === 'all' ? 'All symbols' : symbol}</option>
				{/each}
			</select>
			<select aria-label="Filter by result type" bind:value={typeFilter}>
				{#each typeOptions as type}
					<option value={type}>{type === 'all' ? 'All types' : type}</option>
				{/each}
			</select>
			<div class="order">
				<select aria-label="Sort backtests by" value={sortBy} on:change={e => toggleSort(e.currentTarget.value as SortField)}>
					{#each Object.entries(sortLabels) as [field, label]}
						<option value={field}>{field === 'created' ? 'Date created' : label}</option>
					{/each}
				</select>
				<button type="button" on:click={() => toggleSort(sortBy)}
					aria-label={sortDirection === 'desc' ? 'Sort ascending' : 'Sort descending'}
					title={sortDirection === 'desc' ? 'Sort ascending' : 'Sort descending'}>{sortDirection === 'desc' ? '↓' : '↑'}</button>
			</div>
			{#if filtered && (loading || error || sortedResults.length)}
				<button class="clear" type="button" on:click={clearFilters}>Clear filters</button>
			{/if}
		</div>
		{#if remoteCapped}<p class="cap">Remote history is limited to the latest 5,000 remote results.</p>{/if}

		{#if !error && sortedResults.length}
			<div class="summary">
				{#if !loading}
					<div class="distribution">
						<strong>Returns on this page</strong>
						<div class="band" aria-hidden="true">
							{#each returns.buckets as bucket}
								{#if bucket.count}<i style:flex-grow={bucket.count} style:background={bucket.color}></i>{/if}
							{/each}
						</div>
						{#each returns.buckets as bucket}
							{#if bucket.count}
								<span><i style:background={bucket.color}></i>{bucket.count} {bucket.label}</span>
							{/if}
						{/each}
					</div>
				{/if}
				{#if total > pageSize}
					<div class="pages">
						<button type="button" aria-label="Previous" title="Previous page" disabled={loading || !offset}
							on:click={() => { offset = Math.max(0, offset - pageSize); void loadResults(); }}><AgentIcon name="chevron" /></button>
						{Math.floor(offset / pageSize) + 1} / {Math.ceil(total / pageSize)}
						<button type="button" aria-label="Next" title="Next page" disabled={loading || offset + pageSize >= total}
							on:click={() => { offset += pageSize; void loadResults(); }}><AgentIcon name="chevron" /></button>
					</div>
				{/if}
			</div>
		{/if}

		<div class="list" bind:this={list} aria-busy={loading}>
			{#if error || !sortedResults.length}
				<HistoryStatus kind="backtests" {loading} {error} {filtered} clear={clearFilters} retry={loadResults} />
			{:else}
				<table aria-label="Backtest results">
					<thead>
						<tr>
							{#each columns as field}
								<SortableTh {field} label={sortLabels[field]} active={sortBy === field} direction={sortDirection}
									thClass={field} on:sort={() => toggleSort(field)} />
							{/each}
							<th>Verdict</th>
							<SortableTh field="created" label="Created" active={sortBy === 'created'} direction={sortDirection} on:sort={() => toggleSort('created')} />
							<th><span class="sr-only">Details</span></th>
						</tr>
					</thead>
					<tbody>
						{#if !loading}
							{#each sortedResults as result (result.id)}
								{@const strategyId = resultStrategyId(result)}
								{@const name = result.strategy_name || strategyId || 'Unknown strategy'}
								{@const kind = resultType(result)}
								{@const hasReport = kind === 'backtest' || kind === 'example'}
								{@const href = buildStrategyHref(strategyId, { returnTo: '/lab/backtests', resultId: hasReport ? result.id : undefined })}
								{@const stamped = Number.isSafeInteger(result.engine_version) && (result.engine_version ?? 0) > 0}
								{@const stale = stamped && currentEngine != null && result.engine_version !== currentEngine}
								{@const value = Number.isFinite(result.total_return) ? result.total_return : null}
								{@const open = expanded.has(result.id)}
								{@const extra = additionalMetrics(result)}
								<tr class:open>
									<td class="identity">
										{#if href}
											<a href={href} title={(hasReport ? 'Open backtest report · ' : 'Open strategy · ') + name}>{name}</a>
										{:else}<strong>{name}</strong>{/if}
										<small><span title={result.id}>{result.id}</span> · {kind}</small>
										{#if sortBy === 'cagr' || sortBy === 'profit_factor' || sortBy === 'months'}
											<small class="sorted">{sortLabels[sortBy]} {extra[sortBy]}</small>
										{/if}
									</td>
									<td class="market">{result.symbol || '—'}<small>{result.timeframe || '—'}</small></td>
									<td data-label="Return" class="return" class:gain={value != null && value > 0} class:loss={value != null && value < 0}>
										{value != null && value > 0 ? '+' : ''}{number(value, 2, '%')}
										{#if value != null}
											<div class="bar" aria-hidden="true">
												<i style:width={(returns.scale ? Math.abs(value) / returns.scale * 50 : 0) + '%'}></i>
											</div>
										{/if}
									</td>
									<td data-label="Sharpe">{number(result.sharpe_ratio)}</td>
									<td data-label="Max DD">{number(result.max_drawdown, 2, '%')}</td>
									<td data-label="Win rate">{number(result.win_rate, 1, '%')}</td>
									<td data-label="Trades">{number(result.total_trades, 0)}</td>
									<td class="verdict">
										<span class={stale ? 'caution' : tone(result.verdict)}>{stale ? 'Historical · ' : ''}{result.verdict || '—'}</span>
										<small>{stamped ? 'Engine ' + result.engine_version : 'Engine unrecorded'}{stale ? ' · Rerun on engine ' + currentEngine : ''}</small>
									</td>
									<td class="created">{formatDate(result.created_at)}<small>{formatDate(result.created_at, true)}</small></td>
									<td class="disclosure">
										<button type="button" aria-label={'Run details for ' + result.id} title="Run details" aria-expanded={open} on:click={() => toggle(result.id)}>
											<AgentIcon name="chevron" />
										</button>
									</td>
								</tr>
								{#if open}
									<tr class="detail">
										<td colspan="10">
											<dl>
												<div><dt>Test window (UTC)</dt><dd>{formatDate(result.start)} – {formatDate(result.end)}</dd></div>
												<div><dt>Months</dt><dd>{extra.months}</dd></div>
												<div><dt>CAGR</dt><dd>{extra.cagr}</dd></div>
												<div><dt>Profit factor</dt><dd>{extra.profit_factor}</dd></div>
												<div><dt>Strategy ID</dt><dd>{strategyId || '—'}</dd></div>
												<div><dt>Result ID</dt><dd>{result.id}</dd></div>
												<div><dt>Job ID</dt><dd>{result.job_id || '—'}</dd></div>
											</dl>
											{#if result.description}<p>{result.description}</p>{/if}
											{#if href}<a href={href}>{hasReport ? 'Open full report' : 'Open strategy'} →</a>{/if}
										</td>
									</tr>
								{/if}
							{/each}
						{/if}
					</tbody>
				</table>
			{/if}
		</div>
	</section>
</div>

<style>
	.history {
		container: history / inline-size; max-width: 1440px; height: 100%; margin: 0 auto;
		padding: clamp(12px,1.65vw,26px); display: flex; flex-direction: column; gap: 18px;
		color: #e4edfc; font-size: 14px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere;
		--sub: #a4b5cc; --line: #253146; --accent: #8dbfff;
	}
	header, .title, .actions, .actions > *, .filters, .summary, .distribution, .distribution span, .pages, button, .search, .order {
		display: flex; align-items: center; gap: 8px;
	}
	header, .summary { justify-content: space-between; flex-wrap: wrap; gap: 12px; }
	.title { flex-wrap: wrap; gap: 3px 12px; }
	h1 { font-size: 24px; line-height: 1.3; letter-spacing: -.65px; font-weight: 600; }
	.title span, .summary, dt, small { color: var(--sub); font-size: 12px; }
	button, select, .search, .actions a {
		min-width: 0; min-height: 36px; border: 1px solid #2b3b52; border-radius: 8px; padding: 7px 11px;
		font-size: 13px; color: #ccdbf2; background: #141e2d;
	}
	button { justify-content: center; padding: 7px 9px; min-width: 36px; }
	button:hover, .actions a:hover, select:hover { background: #20314a; color: white; }
	.actions .primary { color: #07182c; font-weight: 600; background: #92c5ff; border-color: #acd2ff; }
	.actions .primary:hover { background: #b4d8ff; color: #07182c; }
	button:disabled { opacity: .45; }
	section { min-height: 290px; border: 1px solid var(--line); border-radius: 14px; background: #101824; display: flex; flex-direction: column; overflow: hidden; }
	.filters { padding: 15px 18px; flex-wrap: wrap; }
	.filters > select { width: clamp(130px,14cqi,210px); }
	.search, select { background: #0b121d; }
	.search { min-width: min(100%,240px); flex: 1; color: var(--sub); }
	.search:focus-within { border-color: var(--accent); }
	.search input { background: transparent; outline: none; flex: 1; min-width: 0; color: #e4edfc; }
	.order { gap: 5px; min-width: 0; }
	.order button { font-size: 17px; line-height: 1; }
	.clear { background: transparent; border: none; color: var(--accent); }
	.cap { color: #efbc77; padding: 0 18px 12px; font-size: 13px; }
	.summary { padding: 10px 18px; border-top: 1px solid var(--line); }
	.distribution { flex-wrap: wrap; gap: 6px 14px; }
	.distribution strong { color: #c5d6ec; font-weight: 500; }
	.distribution span { gap: 5px; }
	.distribution span i { width: 7px; height: 7px; border-radius: 50%; }
	.band { display: flex; gap: 2px; height: 6px; width: 120px; border-radius: 4px; overflow: hidden; }
	.pages { margin-left: auto; }
	.pages button { min-width: 28px; min-height: 28px; padding: 4px; }
	.pages button:first-child { transform: rotate(180deg); }
	.list { overflow: auto; min-height: 140px; border-top: 1px solid var(--line); }
	table { width: 100%; table-layout: fixed; font-size: 13px; }
	thead { position: sticky; top: 0; background: #0d1521; z-index: 1; }
	thead :global(th) { color: var(--sub); font-size: 12px; font-weight: 500; text-align: left; padding: 10px 8px; }
	thead :global(button) { color: inherit; white-space: nowrap; }
	thead :global(button:hover), thead :global(th[aria-sort=ascending]), thead :global(th[aria-sort=descending]) { color: var(--accent); }
	thead :global(button:focus-visible) { outline: 1px solid var(--accent); outline-offset: 2px; }
	thead :global(th:first-child) { width: 24%; padding-left: 18px; }
	thead :global(th:nth-child(2)) { width: 11%; }
	thead :global(th:nth-child(3)) { width: 10%; }
	thead :global(th:nth-child(8)) { width: 14%; }
	thead :global(th:nth-child(9)) { width: 11%; }
	thead :global(th:last-child) { width: 48px; }
	td { padding: 12px 8px; border-top: 1px solid var(--line); }
	tbody tr:hover, .open { background: #162234; }
	.identity { padding-left: 18px; }
	.identity a, .identity strong { display: block; width: fit-content; max-width: 100%; color: #e7f0ff; font-weight: 550; font-size: 14px; }
	.identity a:hover, .detail a { color: var(--accent); }
	small { display: block; margin-top: 3px; font-size: 11.5px; }
	.identity small { display: flex; gap: 4px; }
	.identity .sorted { color: var(--accent); font-size: 12px; }
	.identity span { max-width: 65%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	.return { font-weight: 600; }
	.bar { position: relative; width: min(90%,90px); height: 4px; background: #263348; border-radius: 5px; margin-top: 6px; }
	.bar::before { content: ''; position: absolute; left: 50%; top: -2px; height: 8px; width: 1px; background: #7486a0; }
	.bar i { position: absolute; left: 50%; height: 100%; background: currentColor; border-radius: 2px; }
	.loss .bar i { left: auto; right: 50%; }
	.gain { color: #59dabc; }
	.loss { color: #ff94a1; }
	.caution { color: #efbc77; }
	.verdict span { font-weight: 500; }
	.disclosure button { border: none; background: transparent; }
	.disclosure button:hover { background: #223149; }
	.open .disclosure button { transform: rotate(90deg); color: var(--accent); }
	.detail td { padding: 16px 18px; background: #0e1622; box-shadow: inset 2px 0 var(--accent); }
	dl { display: grid; grid-template-columns: 2fr .7fr .8fr 1fr 1fr 1.5fr 1.5fr; gap: 16px; }
	dd { margin-top: 4px; }
	.detail p, .detail a { display: block; margin-top: 12px; }
	.detail p { white-space: pre-wrap; max-width: 75ch; color: #bccce4; }

	@media (max-height: 730px) {
		section { flex-shrink: 0; }
		.list { max-height: 65dvh; }
	}
	@container history (max-width: 1120px) {
		thead :global(th:first-child) { width: 20%; }
		thead :global(th:nth-child(8)) { width: 13%; }
		thead :global(th:nth-child(9)) { width: 12%; }
		td, thead :global(th) { padding-inline: 5px; }
		dl { grid-template-columns: 2fr repeat(3,1fr); }
	}
	@container history (max-width: 950px) {
		.list { min-height: 180px; }
		table, tbody { display: block; }
		thead { display: none; }
		tr { display: grid; grid-template-columns: repeat(5,minmax(0,1fr)) 36px; gap: 12px; padding: 14px; align-items: center; border-top: 1px solid var(--line); }
		td, .identity { padding: 0; border: none; }
		.identity { grid-area: 1/1/2/3; }
		.market { grid-area: 1/3; }
		.verdict { grid-area: 1/4; }
		.created { grid-area: 1/5; }
		.disclosure { grid-area: 1/6; }
		td[data-label] { align-self: start; }
		td[data-label]::before { content: attr(data-label); display: block; color: var(--sub); font-size: 12px; font-weight: 400; margin-bottom: 3px; }
		.detail { display: block; padding: 0; }
		.detail td { display: block; }
	}
	@container history (max-width: 760px) {
		.filters, .summary { padding: 12px; }
		.search { flex-basis: 100%; }
		.filters > select, .order { flex: 1; }
		.order select { flex: 1; }
		.band { width: 80px; }
		.distribution { gap: 5px 10px; }
	}
	@container history (max-width: 620px) {
		.title { width: 100%; }
		h1 { font-size: 21px; }
		.filters { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); }
		.filters > select { width: 100%; }
		.search, .order { grid-column: 1/-1; }
		.clear { grid-column: 1/-1; padding: 0; min-height: 24px; }
		.distribution { width: 100%; }
		.distribution strong { min-width: 54%; }
		.band { flex: 1 0 38%; }
		.pages { margin: 0; }
		tr { grid-template-columns: repeat(3,minmax(0,1fr)); gap: 12px 6px; }
		.identity { grid-area: 1/1/2/4; padding-right: 38px; }
		.disclosure { grid-area: 1/3; justify-self: end; }
		.market { grid-area: 2/1; }
		.verdict { grid-area: 2/2; }
		.created { grid-area: 2/3; }
		dl { grid-template-columns: repeat(2,minmax(0,1fr)); }
		dl div:first-child { grid-column: 1/-1; }
	}
</style>
