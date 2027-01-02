<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { decisionEvidence } from './decisionEvidence';
	import { parseUtc, shortDateTime } from '$lib/utils/forge/time';
	import { plural } from '$lib/utils/agentsHub/format';
	import { page } from '$app/stores';
	import { recallTarget } from '$lib/utils/navigationLinks';
	import { goto } from '$app/navigation';
	import { ApiError } from '$lib/api/core';
	import {
		getBrainDecisions,
		recallSimilarSituation,
		type BrainDecisionRow,
		type BrainDecisionsListQuery,
		type BrainRecallHit,
		type BrainRecallResponse,
		type BrainRecallScope
	} from '$lib/api/brain';
	import BrainDecisionDetailDrawer from './BrainDecisionDetailDrawer.svelte';

	const PAGE_SIZE = 50;

	let items: BrainDecisionRow[] = [];
	let total = 0;
	let offset = 0;
	let loading = false;
	let error = '';
	let applied: BrainDecisionsListQuery = { limit: PAGE_SIZE, offset: 0 };
	let revision = 0;
	let mounted = false;
	let routeFilters: string | null = null;
	$: filtered = Boolean(applied.cycleId || applied.actionType || applied.strategyId || applied.outcome || applied.hours || applied.hasTasks);

	let cycleId = '';
	let actionType = '';
	let strategyId = '';
	let outcome = '';
	let hasTasks = false;
	let hours: number | null = null;

	let advanced = false;
	let selectedId: number | null = null;

	// Recall search state
	let recallQuery = '';
	let recallScope: BrainRecallScope = 'all';
	let recallLoading = false;
	let recallError = '';
	let recallResult: BrainRecallResponse | null = null;

	function filterKey(searchParams: URLSearchParams) {
		return JSON.stringify(['d_cycle', 'd_action', 'd_strategy', 'd_outcome', 'd_has_tasks', 'd_hours'].map(key => searchParams.get(key)));
	}

	function readFiltersFromUrl(searchParams: URLSearchParams) {
		if (searchParams.get('tab') !== 'decisions') return;
		const key = filterKey(searchParams);
		if (key === routeFilters) return;
		routeFilters = key;
		cycleId = searchParams.get('d_cycle') ?? '';
		actionType = searchParams.get('d_action') ?? '';
		strategyId = searchParams.get('d_strategy') ?? '';
		outcome = searchParams.get('d_outcome') ?? '';
		hasTasks = searchParams.get('d_has_tasks') === '1';
		const rawHours = searchParams.get('d_hours');
		hours = rawHours && /^\d+$/.test(rawHours) && Number(rawHours) > 0 && Number(rawHours) <= 8760 ? Number(rawHours) : null;
		advanced = Boolean(cycleId || actionType || strategyId);
		void loadFirstPage(buildQuery());
	}

	$: if (mounted) readFiltersFromUrl($page.url.searchParams);

	function writeFiltersToUrl(query: BrainDecisionsListQuery, drawerId: number | null) {
		const url = new URL($page.url);
		const setOrDelete = (key: string, value: string) => {
			if (value) url.searchParams.set(key, value);
			else url.searchParams.delete(key);
		};
		setOrDelete('d_cycle', query.cycleId ?? '');
		setOrDelete('d_action', query.actionType ?? '');
		setOrDelete('d_strategy', query.strategyId ?? '');
		setOrDelete('d_outcome', query.outcome ?? '');
		setOrDelete('d_has_tasks', query.hasTasks ? '1' : '');
		setOrDelete('d_hours', query.hours != null ? String(query.hours) : '');
		if (drawerId != null) url.searchParams.set('d_id', String(drawerId));
		else url.searchParams.delete('d_id');
		routeFilters = filterKey(url.searchParams);
		goto(url.pathname + url.search, {
			replaceState: true,
			keepFocus: true,
			noScroll: true
		});
	}

	function buildQuery(): BrainDecisionsListQuery {
		const q: BrainDecisionsListQuery = {
			limit: PAGE_SIZE,
			offset: 0
		};
		if (cycleId.trim()) q.cycleId = cycleId.trim();
		if (actionType.trim()) q.actionType = actionType.trim();
		if (strategyId.trim()) q.strategyId = strategyId.trim();
		if (outcome) q.outcome = outcome;
		if (hasTasks) q.hasTasks = true;
		if (hours != null) q.hours = hours;
		return q;
	}

	async function loadFirstPage(query: BrainDecisionsListQuery) {
		const request = ++revision;
		applied = query;
		items = [];
		total = 0;
		offset = 0;
		loading = true;
		error = '';
		try {
			const resp = await getBrainDecisions(applied);
			if (request !== revision) return;
			items = resp.items;
			total = resp.total;
			offset = resp.items.length;
		} catch (e) {
			if (request !== revision) return;
			error = e instanceof Error ? e.message : String(e);
		} finally {
			if (request === revision) loading = false;
		}
	}

	async function loadMore() {
		if (loading || offset >= total) return;
		const request = ++revision;
		loading = true;
		error = '';
		try {
			const resp = await getBrainDecisions({ ...applied, offset });
			if (request !== revision) return;
			// A new cycle can move the page boundary between requests.
			const loaded = new Set(items.map(item => item.id));
			items = [...items, ...resp.items.filter(item => !loaded.has(item.id))];
			offset = resp.items.length ? offset + resp.items.length : resp.total;
			total = resp.total;
		} catch (e) {
			if (request !== revision) return;
			if (e instanceof ApiError && [401, 403].includes(e.status)) {
				items = [];
				total = offset = 0;
				recallResult = null;
			}
			error = e instanceof Error ? e.message : String(e);
		} finally {
			if (request === revision) loading = false;
		}
	}

	function applyFilters() {
		const query = buildQuery();
		writeFiltersToUrl(query, selectedId);
		void loadFirstPage(query);
	}

	function clearFilters() {
		cycleId = '';
		actionType = '';
		strategyId = '';
		outcome = '';
		hasTasks = false;
		hours = null;
		applyFilters();
	}

	function applyPreset(preset: 'all' | 'failed' | 'timed_out' | 'spawned' | '24h') {
		if (preset === 'all') {
			clearFilters();
			return;
		}
		if (preset === 'failed') {
			outcome = outcome === 'failed' ? '' : 'failed';
		} else if (preset === 'timed_out') {
			outcome = outcome === 'timed_out' ? '' : 'timed_out';
		} else if (preset === 'spawned') {
			hasTasks = !hasTasks;
		} else if (preset === '24h') {
			hours = hours === 24 ? null : 24;
		}
		applyFilters();
	}

	async function runRecall() {
		const q = recallQuery.trim();
		if (!q || recallLoading) return;
		recallLoading = true;
		recallError = '';
		try {
			const resp = await recallSimilarSituation(q, { scope: recallScope, limit: 8 });
			recallResult = resp;
			if (!resp.ok) {
				recallError = resp.detail || resp.error || 'Recall failed.';
			}
		} catch (e) {
			recallError = e instanceof Error ? e.message : String(e);
			recallResult = null;
		} finally {
			recallLoading = false;
		}
	}

	function clearRecall() {
		recallQuery = '';
		recallError = '';
		recallResult = null;
	}

	function openDrawer(id: number) {
		writeFiltersToUrl(applied, id);
	}

	function closeDrawer() {
		writeFiltersToUrl(applied, null);
	}

	function openRecallHit(hit: BrainRecallHit) {
		const target = recallTarget(hit.source === 'brain_decisions' ? 'decisions' : 'tasks', String(hit.id));
		if (!target) return;
		if (hit.source === 'brain_decisions') openDrawer(hit.id);
		else if (hit.source === 'agent_tasks') void goto(target);
	}

	const day = new Intl.DateTimeFormat('en-US', { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
	const clock = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit' });

	function outcomeTone(value: string) {
		switch (value) {
			case 'success': return 'positive';
			case 'failure': case 'failed': case 'timed_out': return 'negative';
			case 'mixed': case 'retried': case 'held': return 'attention';
			case 'running': case 'dispatched': return 'active';
			default: return 'neutral';
		}
	}

	function describe(row: BrainDecisionRow) {
		const stamp = parseUtc(row.created_at);
		const decision = row.decision as Record<string, unknown> | null;
		const evidence = decisionEvidence(row.action_taken);
		const research = /^research-[a-f0-9]{32}$/.test(row.cycle_id || '');
		const source = research ? 'Research' : typeof decision?.source === 'string' ? decision.source : '';
		const context = row.situation_summary?.trim() || '';
		const prompt = source && context.startsWith('[' + source + '] ') ? context.slice(source.length + 3) : context;
		const action = typeof decision?.action_type === 'string' ? decision.action_type : '';
		const status = row.outcome_display || row.outcome_observed || 'pending';
		const info = [
			source.replaceAll('_', ' '),
			action.replaceAll('_', ' '),
			row.linked_task_count ? plural(row.linked_task_count, 'linked task') : '',
			evidence.actions.length ? plural(evidence.actions.length, evidence.toolCalls ? 'tool call' : 'action') : '',
		].filter(Boolean);
		return {
			id: row.id,
			cycle: row.cycle_id || '#' + row.id,
			day: stamp == null ? 'Date unavailable' : day.format(stamp),
			time: stamp == null ? '' : clock.format(stamp),
			status,
			description: evidence.response || prompt || 'No summary recorded',
			meta: info.join(' · '),
		};
	}

	$: rows = items.map(describe);
	$: advancedCount = [applied.actionType, applied.cycleId, applied.strategyId].filter(Boolean).length;
	$: drawer = $page.url.searchParams.get('d_id');
	$: selectedId = drawer && recallTarget('decisions', drawer) ? Number(drawer) : null;

	onMount(() => {
		mounted = true;
	});
	onDestroy(() => { revision++; });
</script>

<div class="decisions">
	<section aria-label="Brain recall search" class="recall">
		<header>
			<h2><AgentIcon name="brief" size={19} />Recall decisions and tasks</h2>
			<span id="recall-cost">Recall may use a paid model call.</span>
		</header>
		<form class="search" on:submit|preventDefault={runRecall}>
			<input type="search" aria-label="Search saved decisions and tasks" placeholder="What happened the last time a strategy timed out?"
				disabled={recallLoading} bind:value={recallQuery} />
			<select bind:value={recallScope} disabled={recallLoading} aria-label="Recall scope">
				<option value="all">All history</option>
				<option value="decisions">Decisions</option>
				<option value="tasks">Tasks</option>
			</select>
			<button type="submit" class="primary" disabled={recallLoading || !recallQuery.trim()} aria-describedby="recall-cost">
				{recallLoading ? 'Searching…' : 'Recall'}
			</button>
			{#if recallResult || recallError}
				<button type="button" class="secondary" on:click={clearRecall} disabled={recallLoading}>Clear</button>
			{/if}
		</form>

		{#if recallError}
			<p class="notice" role="alert">{recallError}</p>
		{:else if recallResult?.ok}
			<div class="matches">
				{#if recallResult.summary}<p class="answer">{recallResult.summary}</p>{/if}
				<div class="result-count" role="status">
					<span>{plural(recallResult.hits.length, 'match', 'matches')} for “{recallResult.query}”</span>
					<span>{#if recallResult.aux_model}{recallResult.aux_model} · {/if}{recallResult.latency_ms}ms</span>
				</div>
				{#each recallResult.hits as hit (hit.source + ':' + hit.id)}
					<button type="button" class="match" on:click={() => openRecallHit(hit)}>
						<span class="reference">{hit.source === 'brain_decisions' ? 'Decision' : 'Task'} #{hit.id}</span>
						{#if hit.outcome}
							<span class="outcome" data-tone={outcomeTone(hit.outcome)}>{hit.outcome.replaceAll('_', ' ')}</span>
						{/if}
						<span>Score {hit.score.toFixed(2)}</span>
						<time>{shortDateTime(hit.created_at)}</time>
						<span class="excerpt">{hit.snippet || hit.situation || 'Open record'}</span>
					</button>
				{:else}
					<p>No matching decisions or tasks found for that query.</p>
				{/each}
			</div>
		{/if}
	</section>

	<section class="history" aria-label="Decision history">
		<header>
			<h2>Decision history</h2>
			<span role="status">
				{#if loading && !items.length}Loading decisions…
				{:else if items.length || !error}{items.length} of {total} decisions{/if}
			</span>
			<button type="button" class="refresh" disabled={loading} on:click={() => loadFirstPage(applied)}>
				<AgentIcon name="refresh" size={15} /> Refresh
			</button>
		</header>
		<div class="controls">
			<div class="presets" role="group" aria-label="Quick decision filters">
				<button type="button" aria-pressed={!filtered} on:click={() => applyPreset('all')}>All</button>
				<button type="button" aria-pressed={hours === 24} on:click={() => applyPreset('24h')}>Last 24h</button>
				<button type="button" aria-pressed={hasTasks} on:click={() => applyPreset('spawned')}>Spawned tasks</button>
				<button type="button" aria-pressed={outcome === 'failed'} on:click={() => applyPreset('failed')}>Failed</button>
				<button type="button" aria-pressed={outcome === 'timed_out'} on:click={() => applyPreset('timed_out')}>Timed out</button>
			</div>
			<div class="tools">
				<select aria-label="Outcome" bind:value={outcome} on:change={(event) => { outcome = event.currentTarget.value; applyFilters(); }}>
					<option value="">All outcomes</option>
					<option value="success">Success</option>
					<option value="failure">Failure</option>
					<option value="mixed">Mixed</option>
					<option value="no_action">No action</option>
					<option value="timed_out">Timed out</option>
					<option value="failed">Failed</option>
					<option value="running">Running</option>
					<option value="retried">Retried</option>
					<option value="pending">Pending</option>
					<optgroup label="Research status">
						<option value="accepted">Accepted</option>
						<option value="rejected">Rejected</option>
						<option value="expired">Expired</option>
						<option value="dispatched">Dispatched</option>
						<option value="held">Held</option>
						<option value="completed">Completed</option>
						<option value="stopped">Stopped</option>
					</optgroup>
				</select>
				<button type="button" class="secondary" aria-expanded={advanced} aria-controls="decision-filters" on:click={() => advanced = !advanced}>
					<AgentIcon name="setup" />Filters{#if advancedCount} ({advancedCount}){/if}
				</button>
			</div>
		</div>
		{#if hours && hours !== 24}<p class="range">Last {plural(hours, 'hour')} · <button type="button" on:click={clearFilters}>Clear filters</button></p>{/if}
		<form id="decision-filters" hidden={!advanced} on:submit|preventDefault={applyFilters}>
			<label>
				Cycle ID
				<input type="text" bind:value={cycleId} placeholder="e.g. B0142" />
			</label>
			<label>
				Linked task type
				<input type="text" bind:value={actionType} placeholder="e.g. generate_strategies" />
			</label>
			<label>
				Strategy ID
				<input type="text" bind:value={strategyId} placeholder="e.g. S00123" />
			</label>
			<div class="tools">
				<button type="submit" class="primary" disabled={loading}>Apply</button>
				<button type="button" class="secondary" on:click={clearFilters} disabled={loading || (!filtered && !cycleId && !strategyId && !actionType)}>Clear</button>
			</div>
		</form>

		{#if error}
			<p class="notice" role="alert">
				{error}
				<button type="button" on:click={() => items.length ? loadMore() : loadFirstPage(applied)}>Retry</button>
			</p>
		{/if}

		{#if !loading && !items.length && !error}
			<p class="empty">
				{#if filtered}
					No decisions match these filters. <button type="button" on:click={clearFilters}>Clear filters</button>
				{:else}
					No decisions yet. They appear here after the Brain's next cycle.
				{/if}
			</p>
		{:else if items.length}
			<ol>
				{#each rows as row, i (row.id)}
					<li>
						{#if rows[i - 1]?.day !== row.day}
							<h3>{row.day}</h3>
						{/if}
						<button type="button" class="entry" aria-haspopup="dialog" aria-expanded={selectedId === row.id} on:click={() => openDrawer(row.id)}>
							<span class="stamp">
								<span class="reference" title={row.cycle}>{row.cycle}</span>
								<time>{row.time}</time>
							</span>
							<span class="what">
								<span class="excerpt">{row.description}</span>
								{#if row.meta}<span class="meta">{row.meta}</span>{/if}
							</span>
							<span class="outcome" data-tone={outcomeTone(row.status)}>{row.status.replaceAll('_', ' ')}</span>
							<AgentIcon name="chevron" size={15} />
						</button>
					</li>
				{/each}
			</ol>
			{#if offset < total && !error}
				<footer>
					<button type="button" class="secondary" on:click={loadMore} disabled={loading}>
						{loading ? 'Loading…' : 'Load more (' + (total - offset) + ' remaining)'}
					</button>
				</footer>
			{/if}
		{/if}
	</section>
</div>

{#if selectedId != null}
	<BrainDecisionDetailDrawer decisionId={selectedId} onClose={closeDrawer} returnTo={$page.url.pathname + $page.url.search} />
{/if}

<style>
	.decisions {
		--edge: #253146;
		--accent: #8dbfff;
		--ink: #e9f1fe;
		--pad: clamp(13px, 1.8vw, 20px);
		display: grid;
		grid-template-columns: minmax(0,1fr);
		gap: 16px;
		font-size: 13px;
		font-variant-numeric: tabular-nums;
		color: #a4b5cc;
		line-height: 1.5;
		overflow-wrap: anywhere;
	}
	section {
		container-type: inline-size;
		min-width: 0;
		background: #101824;
		border: 1px solid var(--edge);
		border-radius: 14px;
	}
	header, h2, form:not([hidden]), .controls, .presets, .tools, .match, .result-count, .refresh, .secondary {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 8px;
	}
	header { padding: 16px var(--pad) 0; font-size: 12px; gap: 5px 12px; }
	h2 { font-size: 16px; font-weight: 600; color: var(--ink); letter-spacing: -.015em; }
	h2 :global(svg), .refresh, .notice button, .empty button, .range button { color: var(--accent); }
	.refresh { margin-left: auto; font-size: 13px; gap: 6px; }
	.refresh:hover, .notice button:hover, .empty button:hover, .range button:hover { text-decoration: underline; }
	input, select, .primary, .secondary, .presets button {
		border: 1px solid #2b3b53;
		background: #0c1420;
		color: var(--ink);
		border-radius: 8px;
		min-height: 36px;
		min-width: 0;
		padding: 7px 11px;
		font-size: 13px;
	}
	input { width: 100%; }
	input::placeholder { color: #869ab6; }
	select { cursor: pointer; padding-right: 6px; }
	.primary, .secondary, .presets button { font-weight: 500; }
	.primary { background: var(--accent); border-color: var(--accent); color: #081321; }
	.primary:hover:enabled { background: #b0d3ff; }
	.secondary { color: #c5d6ee; background: #162132; justify-content: center; gap: 6px; }
	.secondary:hover:enabled, .presets button:hover { background: #1c304b; color: var(--ink); }
	:disabled { opacity: .55; cursor: not-allowed; }
	:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
	.search, .controls { padding: 13px var(--pad) 16px; }
	.search input { flex: 1 1 320px; }
	.recall header, .controls, .result-count { justify-content: space-between; }
	.matches, .notice, .range { padding: 0 var(--pad) 14px; }
	.matches { padding-top: 12px; border-top: 1px solid var(--edge); }
	.answer { white-space: pre-wrap; color: var(--ink); font-size: 14px; }
	.result-count { margin: 6px 0 10px; }
	.match { width: 100%; padding: 12px 0; border-top: 1px solid var(--edge); text-align: left; font-size: 12px; }
	.match time { margin-left: auto; }
	.match .excerpt { flex-basis: 100%; }
	.controls { gap: 10px; }
	.presets { gap: 6px; }
	.presets button { color: #b7c9e1; background: transparent; border-color: transparent; }
	.presets button[aria-pressed=true], .secondary[aria-expanded=true] {
		background: #1b304d;
		color: #a8cfff;
		border-color: #305177;
	}
	#decision-filters { align-items: end; gap: 12px; padding: 0 var(--pad) 16px; }
	label { display: grid; min-width: 0; gap: 5px; flex: 1 1 165px; }
	.notice { color: #ffb6b8; }
	.empty, footer { padding: 22px var(--pad); border-top: 1px solid var(--edge); text-align: center; }
	footer button { margin: auto; }
	h3 { background: #0d1521; border-top: 1px solid var(--edge); padding: 8px var(--pad); font-size: 12px; color: #b7c9e1; font-weight: 500; }
	.entry {
		display: grid;
		grid-template-columns: 98px minmax(0,1fr) 105px auto;
		gap: 14px;
		align-items: center;
		width: 100%;
		text-align: left;
		border-top: 1px solid var(--edge);
		padding: 14px var(--pad);
	}
	.entry:hover, .entry[aria-expanded=true] { background: #162338; }
	.entry:focus-visible { outline-offset: -2px; }
	li:last-child .entry { border-radius: 0 0 14px 14px; }
	.stamp, .what { min-width: 0; display: grid; gap: 4px; font-size: 12px; }
	.reference { font-size: 13px; color: var(--accent); font-weight: 500; }
	.stamp .reference { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	.excerpt {
		display: -webkit-box;
		-webkit-box-orient: vertical;
		-webkit-line-clamp: 2;
		line-clamp: 2;
		overflow: hidden;
		color: var(--ink);
		font-size: 14px;
	}
	.entry:hover .excerpt, .match:hover .excerpt { color: #afd4ff; }
	.meta::first-letter, .outcome::first-letter { text-transform: uppercase; }
	.outcome {
		justify-self: end;
		padding: 3px 9px;
		background: color-mix(in srgb, currentColor 10%, transparent);
		border-radius: 7px;
		font-size: 12px;
		font-weight: 500;
		color: #b5c5dc;
	}
	[data-tone=positive] { color: #5cdebe; }
	[data-tone=attention] { color: #ffbd79; }
	[data-tone=negative] { color: #ff9da5; }
	[data-tone=active] { color: var(--accent); }
	@container (max-width: 715px) {
		.search input { flex-basis: 100%; }
		.search select { flex: 1; }
		.presets button { font-size: 12px; padding: 6px 8px; }
		.tools { width: 100%; }
		.tools > * { flex: 1; }
		.entry { grid-template-columns: minmax(0,1fr) auto auto; gap: 8px; }
		.stamp { display: flex; align-items: baseline; gap: 8px; }
		.what { grid-column: 1 / -1; grid-row: 2; }
		.excerpt { -webkit-line-clamp: 3; line-clamp: 3; }
		.outcome { max-width: 110px; }
	}
	@container (max-width: 420px) {
		.history header > span { flex-basis: 100%; order: 1; }
		.presets { gap: 3px; }
		.match time { margin-left: 0; }
	}
</style>
