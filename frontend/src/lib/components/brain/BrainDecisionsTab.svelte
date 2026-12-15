<script lang="ts">
	import { onMount } from 'svelte';
	import { page } from '$app/stores';
	import { recallTarget } from '$lib/utils/navigationLinks';
	import { goto } from '$app/navigation';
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
	$: filtered = Boolean(applied.cycleId || applied.actionType || applied.strategyId || applied.outcome || applied.hours || applied.hasTasks);

	let cycleId = '';
	let actionType = '';
	let strategyId = '';
	let outcome = '';
	let hasTasks = false;
	let hours: number | null = null;

	let selectedId: number | null = null;

	// Recall search state
	let recallQuery = '';
	let recallScope: BrainRecallScope = 'all';
	let recallLoading = false;
	let recallError = '';
	let recallResult: BrainRecallResponse | null = null;

	function readFiltersFromUrl(searchParams: URLSearchParams) {
		cycleId = searchParams.get('d_cycle') ?? '';
		actionType = searchParams.get('d_action') ?? '';
		strategyId = searchParams.get('d_strategy') ?? '';
		outcome = searchParams.get('d_outcome') ?? '';
		hasTasks = searchParams.get('d_has_tasks') === '1';
		const rawHours = searchParams.get('d_hours');
		hours = rawHours && /^\d+$/.test(rawHours) && Number(rawHours) > 0 && Number(rawHours) <= 8760 ? Number(rawHours) : null;
		const sel = searchParams.get('d_id');
		selectedId = sel && recallTarget('decisions', sel) ? Number(sel) : null;
	}

	function writeFiltersToUrl() {
		const url = new URL($page.url);
		const setOrDelete = (key: string, value: string) => {
			if (value) url.searchParams.set(key, value);
			else url.searchParams.delete(key);
		};
		setOrDelete('d_cycle', cycleId);
		setOrDelete('d_action', actionType);
		setOrDelete('d_strategy', strategyId);
		setOrDelete('d_outcome', outcome);
		setOrDelete('d_has_tasks', hasTasks ? '1' : '');
		setOrDelete('d_hours', hours != null ? String(hours) : '');
		if (selectedId != null) url.searchParams.set('d_id', String(selectedId));
		else url.searchParams.delete('d_id');
		goto(url.pathname + url.search, {
			replaceState: true,
			keepFocus: true,
			noScroll: true
		});
	}

	function buildQuery(extraOffset = 0): BrainDecisionsListQuery {
		const q: BrainDecisionsListQuery = {
			limit: PAGE_SIZE,
			offset: extraOffset
		};
		if (cycleId.trim()) q.cycleId = cycleId.trim();
		if (actionType.trim()) q.actionType = actionType.trim();
		if (strategyId.trim()) q.strategyId = strategyId.trim();
		if (outcome) q.outcome = outcome;
		if (hasTasks) q.hasTasks = true;
		if (hours != null) q.hours = hours;
		return q;
	}

	async function loadFirstPage() {
		const request = ++revision;
		applied = buildQuery(0);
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
			items = [];
			total = 0;
			offset = 0;
		} finally {
			if (request === revision) loading = false;
		}
	}

	async function loadMore() {
		if (loading || items.length >= total) return;
		const request = ++revision;
		loading = true;
		error = '';
		try {
			const resp = await getBrainDecisions({ ...applied, offset });
			if (request !== revision) return;
			items = [...items, ...resp.items];
			offset = items.length;
			total = resp.total;
		} catch (e) {
			if (request !== revision) return;
			error = e instanceof Error ? e.message : String(e);
		} finally {
			if (request === revision) loading = false;
		}
	}

	function applyFilters() {
		writeFiltersToUrl();
		void loadFirstPage();
	}

	function clearFilters() {
		cycleId = '';
		actionType = '';
		strategyId = '';
		outcome = '';
		hasTasks = false;
		hours = null;
		writeFiltersToUrl();
		void loadFirstPage();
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
		selectedId = id;
		writeFiltersToUrl();
	}

	function closeDrawer() {
		selectedId = null;
		writeFiltersToUrl();
	}

	function openRecallHit(hit: BrainRecallHit) {
		const target = recallTarget(hit.source === 'brain_decisions' ? 'decisions' : 'tasks', String(hit.id));
		if (!target) return;
		if (hit.source === 'brain_decisions') openDrawer(hit.id);
		else if (hit.source === 'agent_tasks') void goto(target);
	}

	function previewSituation(value: string | null): string {
		if (!value) return '—';
		const max = 160;
		return value.length > max ? `${value.slice(0, max)}…` : value;
	}

	const CHIP = 'rounded border px-1.5 py-px font-plex-cond text-[10.5px] font-medium uppercase tracking-[0.06em]';
	const LABEL = 'flex flex-col gap-1 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3';
	const INPUT =
		'rounded-md border border-sc-line2 bg-sc-bg px-2.5 py-1.5 font-plex text-[13px] normal-case tracking-normal text-sc-ink outline-none placeholder:text-sc-ink4 focus:border-sc-ink4';
	const PRIMARY =
		'rounded-md bg-sc-ink px-3 py-1.5 text-[12px] font-medium text-sc-bg transition-colors hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40';
	const BUTTON =
		'rounded-md border border-sc-line2 px-3 py-1.5 text-[12px] text-sc-ink2 transition-colors hover:border-sc-ink hover:text-sc-ink disabled:cursor-not-allowed disabled:opacity-50';

	function quickChipClass(active: boolean): string {
		return active
			? 'rounded-full border border-sc-ink bg-sc-ink/10 px-2.5 py-1 text-[11.5px] font-medium text-sc-ink transition-colors'
			: 'rounded-full border border-sc-line2 bg-sc-panel px-2.5 py-1 text-[11.5px] text-sc-ink2 transition-colors hover:border-sc-ink hover:text-sc-ink';
	}

	const OUTCOME_LABELS: Record<string, string> = {
		no_action: 'no action',
		timed_out: 'timed out',
		failed: 'failed',
		retried: 'retried',
		running: 'running'
	};

	function rowOutcome(row: BrainDecisionRow): string {
		return row.outcome_display ?? row.outcome_observed ?? 'pending';
	}

	function outcomeClass(value: string | null): string {
		switch ((value ?? '').toLowerCase()) {
			case 'success':
				return `${CHIP} border-[#3cc48f]/40 bg-[#3cc48f]/10 text-[#3cc48f]`;
			case 'failure':
			case 'failed':
			case 'timed_out':
				return `${CHIP} border-[#e5574f]/40 bg-[#e5574f]/10 text-[#f2956f]`;
			case 'mixed':
			case 'retried':
				return `${CHIP} border-[#e7b24a]/40 bg-[#e7b24a]/10 text-[#e7b24a]`;
			case 'no_action':
				return `${CHIP} border-sc-line bg-transparent text-sc-ink3`;
			default:
				return `${CHIP} border-sc-line2 bg-sc-raise text-sc-ink2`;
		}
	}

	function actionLabel(row: BrainDecisionRow): string {
		const decision = row.decision as { action_type?: string } | null;
		if (decision && typeof decision === 'object' && decision.action_type) {
			return decision.action_type;
		}
		const parts: string[] = [];
		const tasks = row.linked_task_count ?? 0;
		if (tasks) parts.push(`${tasks} task${tasks === 1 ? '' : 's'}`);
		if (row.action_taken) {
			try {
				const calls = (JSON.parse(row.action_taken) as { tool_calls?: unknown[] }).tool_calls;
				if (Array.isArray(calls)) parts.push(`${calls.length} tool call${calls.length === 1 ? '' : 's'}`);
			} catch {
				parts.push('multi-action');
			}
		}
		return parts.length ? parts.join(' · ') : '—';
	}

	function formatTimestamp(value: string | null | undefined): string {
		if (!value) return '—';
		const dt = new Date(value);
		return Number.isNaN(dt.getTime()) ? value : dt.toLocaleString();
	}

	$: hasAnyFilter = Boolean(cycleId || actionType || strategyId || outcome || hasTasks || hours != null);

	onMount(() => {
		readFiltersFromUrl($page.url.searchParams);
		void loadFirstPage();
	});

	$: if (typeof window !== 'undefined') {
		const sel = $page.url.searchParams.get('d_id');
		const next = sel && recallTarget('decisions', sel) ? Number(sel) : null;
		if (next !== selectedId) selectedId = next;
	}
</script>

<div class="flex flex-col gap-3">
	<!-- Semantic / FTS Recall Search -->
	<section class="rounded-md border border-sc-line bg-sc-panel p-3.5" aria-label="Brain recall search">
		<div class="mb-2 flex flex-wrap items-baseline justify-between gap-2">
			<h2 class="m-0 text-[13px] font-medium text-sc-ink">Search Past Decisions &amp; Tasks (Recall)</h2>
			<span class="text-[11px] text-sc-ink3">Searches saved history. A configured recall model may use a paid AI call.</span>
		</div>
		<form class="flex flex-col gap-2 sm:flex-row" on:submit|preventDefault={runRecall}>
			<input
				type="search"
				class={`min-w-0 flex-1 ${INPUT}`}
				bind:value={recallQuery}
				placeholder="Ask e.g. 'why did we pause BTC momentum' or 'timeout failures'…"
				disabled={recallLoading}
			/>
			<select class={`sm:w-[130px] ${INPUT}`} bind:value={recallScope} disabled={recallLoading} aria-label="Recall scope">
				<option value="all">All</option>
				<option value="decisions">Decisions</option>
				<option value="tasks">Tasks</option>
			</select>
			<div class="flex gap-2">
				<button type="submit" class={PRIMARY} disabled={recallLoading || !recallQuery.trim()}>
					{recallLoading ? 'Searching…' : 'Recall'}
				</button>
				{#if recallResult || recallError}
					<button type="button" class={BUTTON} on:click={clearRecall} disabled={recallLoading}>Clear</button>
				{/if}
			</div>
		</form>

		{#if recallError}
			<div class="mt-2.5 rounded-md border border-[#e5574f]/40 bg-[#e5574f]/10 px-3 py-2 text-[12.5px] text-[#f2956f]" role="alert">
				{recallError}
			</div>
		{:else if recallResult && recallResult.ok}
			<div class="mt-3 flex flex-col gap-2.5 border-t border-sc-line pt-3">
				{#if recallResult.summary}
					<div class="rounded-md border border-sc-line bg-sc-panel2 px-3 py-2 text-[12.5px] leading-relaxed text-sc-ink">
						{recallResult.summary}
					</div>
				{/if}
				<div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-sc-ink3">
					<span>{recallResult.hits.length} matching {recallResult.hits.length === 1 ? 'hit' : 'hits'}</span>
					<span>
						{#if recallResult.aux_model}{recallResult.aux_model} · {/if}{recallResult.latency_ms}ms
					</span>
				</div>
				{#if recallResult.hits.length === 0}
					<p class="m-0 text-[12.5px] text-sc-ink3">No matching decisions or tasks found for that query.</p>
				{:else}
					<ul class="m-0 flex list-none flex-col gap-1.5 p-0">
						{#each recallResult.hits as hit (`${hit.source}:${hit.id}`)}
							<li>
								<button
									type="button"
									class="flex w-full flex-col gap-1 rounded-md border border-sc-line bg-sc-panel2 px-3 py-2 text-left transition-colors hover:border-sc-line2 hover:bg-sc-hover"
									on:click={() => openRecallHit(hit)}
								>
									<div class="flex flex-wrap items-center gap-2 text-[11.5px]">
										<span class={`${CHIP} border-sc-line2 bg-sc-raise text-sc-ink2`}>
											{hit.source === 'brain_decisions' ? `Decision #${hit.id}` : `Task #${hit.id}`}
										</span>
										{#if hit.outcome}
											<span class={outcomeClass(hit.outcome)}>{OUTCOME_LABELS[hit.outcome] ?? hit.outcome}</span>
										{/if}
										<span class="font-plex-mono text-[11px] text-sc-ink3">score {hit.score.toFixed(2)}</span>
										<span class="text-[11px] text-sc-ink3 sm:ml-auto">{formatTimestamp(hit.created_at)}</span>
									</div>
									<p class="m-0 break-words text-[12.5px] leading-snug text-sc-ink2">
										{hit.snippet || hit.situation || '—'}
									</p>
								</button>
							</li>
						{/each}
					</ul>
				{/if}
			</div>
		{/if}
	</section>

	<!-- Quick Filter Chips -->
	<div class="flex flex-wrap items-center gap-1.5" role="group" aria-label="Quick decision filters">
		<button type="button" class={quickChipClass(!hasAnyFilter)} on:click={() => applyPreset('all')}>
			All
		</button>
		<button type="button" class={quickChipClass(outcome === 'failed')} on:click={() => applyPreset('failed')}>
			Failed
		</button>
		<button type="button" class={quickChipClass(outcome === 'timed_out')} on:click={() => applyPreset('timed_out')}>
			Timed out
		</button>
		<button type="button" class={quickChipClass(hasTasks)} on:click={() => applyPreset('spawned')}>
			Spawned tasks
		</button>
		<button type="button" class={quickChipClass(hours === 24)} on:click={() => applyPreset('24h')}>
			Last 24h
		</button>
	</div>

	<!-- Structured Filter Form (Enter submits) -->
	<form
		class="grid grid-cols-1 items-end gap-3 rounded-md border border-sc-line bg-sc-panel p-3.5 sm:grid-cols-2 lg:grid-cols-[repeat(4,minmax(0,1fr))_auto]"
		on:submit|preventDefault={applyFilters}
	>
		<label class={LABEL}>
			<span>Cycle ID</span>
			<input
				type="text"
				class={INPUT}
				bind:value={cycleId}
				placeholder="e.g. B0142"
			/>
		</label>
		<label class={LABEL}>
			<span>Action type</span>
			<input
				type="text"
				class={INPUT}
				bind:value={actionType}
				placeholder="research, backtest, paper, …"
			/>
		</label>
		<label class={LABEL}>
			<span>Strategy ID</span>
			<input
				type="text"
				class={INPUT}
				bind:value={strategyId}
				placeholder="e.g. S00123"
			/>
		</label>
		<label class={LABEL}>
			<span>Outcome</span>
			<select class={INPUT} bind:value={outcome} on:change={(event) => { outcome = event.currentTarget.value; applyFilters(); }}>
				<option value="">All</option>
				<option value="success">Success</option>
				<option value="failure">Failure</option>
				<option value="mixed">Mixed</option>
				<option value="no_action">No action</option>
				<option value="timed_out">Timed out</option>
				<option value="failed">Failed</option>
				<option value="running">Running</option>
				<option value="retried">Retried</option>
				<option value="pending">Pending</option>
			</select>
		</label>
		<div class="flex gap-2">
			<button type="submit" class={PRIMARY} disabled={loading}>
				Apply
			</button>
			<button type="button" class={BUTTON} on:click={clearFilters} disabled={loading || !hasAnyFilter}>Clear</button>
		</div>
	</form>

	{#if error}
		<div class="rounded-md border border-[#e5574f]/40 bg-[#e5574f]/10 px-3 py-2 text-[12.5px] text-[#f2956f]" role="alert">
			<strong class="font-medium">Failed to load decisions:</strong>
			{error}
			<button class="ml-2 underline transition-colors hover:text-sc-ink" type="button" on:click={() => items.length ? loadMore() : loadFirstPage()}>Retry</button>
		</div>
	{/if}

	{#if loading && items.length === 0}
		<div class="rounded-md border border-dashed border-sc-line p-4 text-center text-[13px] text-sc-ink3">Loading decisions…</div>
	{:else if items.length === 0 && !error}
		<div class="rounded-md border border-dashed border-sc-line p-4 text-center text-[13px] text-sc-ink3">
			{#if filtered}
				No decisions match these filters. <button class="underline" type="button" on:click={clearFilters}>Clear filters</button>
			{:else}
				No decisions yet. They appear here after the Brain's next cycle.
			{/if}
		</div>
	{:else}
		<div class="text-[12px] text-sc-ink3">{items.length} of {total} decisions</div>
		<ul class="m-0 flex list-none flex-col gap-2 p-0">
			{#each items as row (row.id)}
				<li>
					<button
						type="button"
						class="flex w-full flex-col gap-2 rounded-md border border-sc-line bg-sc-panel px-3.5 py-3 text-left text-sc-ink transition-colors hover:border-sc-line2 hover:bg-sc-hover"
						on:click={() => openDrawer(row.id)}
					>
						<div class="flex w-full flex-wrap items-center gap-2 text-[12px]">
							<span class="break-all font-plex-mono text-sc-ink">{row.cycle_id ?? `#${row.id}`}</span>
							<span class={`${CHIP} border-sc-line2 bg-sc-raise text-sc-ink2`}>{actionLabel(row)}</span>
							<span class={outcomeClass(rowOutcome(row))}>
								{OUTCOME_LABELS[rowOutcome(row)] ?? rowOutcome(row)}
							</span>
							<span class="text-[11.5px] text-sc-ink3 sm:ml-auto">{formatTimestamp(row.created_at)}</span>
						</div>
						<div class="break-words text-[13px] leading-snug text-sc-ink2">{previewSituation(row.situation_summary)}</div>
					</button>
				</li>
			{/each}
		</ul>

		{#if items.length < total}
			<div class="flex justify-center py-2">
				<button type="button" class={BUTTON} on:click={loadMore} disabled={loading}>
					{loading ? 'Loading…' : `Load more (${total - items.length} remaining)`}
				</button>
			</div>
		{/if}
	{/if}
</div>

{#if selectedId != null}
	<BrainDecisionDetailDrawer decisionId={selectedId} onClose={closeDrawer} />
{/if}
