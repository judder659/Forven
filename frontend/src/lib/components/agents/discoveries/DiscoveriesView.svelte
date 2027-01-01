<script lang="ts">
	import { onMount, tick } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import {
		compareResearchFindings, getResearchFinding, importResearchFindings, listResearchFindings,
		previewResearchFindings, requestFindingCorrection, type CorrectionReason, type FindingComparison,
		type ComparisonOutcome, type FindingPage, type FindingPreview, type FindingScope, type ResearchFinding,
	} from '$lib/api/researchFindings';
	import type { MissionSubject } from '$lib/api/researchMissions';
	import { accessDenied, discoveriesHref, missionHref } from '../missions/display';
	import ComparisonRecord from './ComparisonRecord.svelte';
	import HistoricalImport from './HistoricalImport.svelte';
	import StudyComparison from './StudyComparison.svelte';

	export let missionId: string | null;
	export let findingId: string | null;
	export let savedThrough: string | null = null;
	export let setSavedThrough: ((day: string) => void) | undefined = undefined;

	let page: FindingPage | null = null;
	let selected: ResearchFinding | null = null;
	let comparison: FindingComparison | null = null;
	let correction: CorrectionReason | '' = '';
	let preview: { result: FindingPreview; scope: FindingScope } | null = null;
	let continuation: string | null = null;
	let retryPreview: FindingScope | null = null;
	let restartSearch = false;
	let confirmed = '';
	let message = '';
	type Operation = 'read' | 'preview' | 'save' | 'compare' | 'flag';
	let busy: Operation | null = null;
	let heading: HTMLHeadingElement;
	let mounted = false;
	let request = 0;
	let lastRefocus = -Infinity;
	let recheck: (() => Promise<void>) | null = null;
	let suspended = false;
	let previousMission: string | null = null;
	let cursors: (string | null)[] = [null];
	const empty = () => ({ q: '', subject: '' as MissionSubject | '', conclusion: '' as ComparisonOutcome | '', through: '' });
	let filters = empty();
	let form = empty();
	$: filtered = !!(filters.q || filters.subject || filters.conclusion || filters.through);
	$: invalidCutoff = savedThrough !== null && !validDate(savedThrough);

	function resetSearch(through = '') {
		filters = { ...empty(), through };
		form = { ...filters };
		cursors = [null];
	}

	function navigate(mission: string | null, finding: string | null, through: string | null) {
		if (mission !== previousMission) resetSearch();
		previousMission = mission;
		if (filters.through !== (through ?? '')) {
			filters = { ...filters, through: through ?? '' };
			cursors = [null];
		}
		void read(finding);
	}

	function validDate(day: string): boolean {
		if (!/^\d{4}-\d\d-\d\d$/.test(day) || day.startsWith('0000')) return false;
		const ms = Date.parse(day);
		return Number.isFinite(ms) && new Date(ms).toISOString().startsWith(day + 'T');
	}

	$: if (mounted) navigate(missionId, findingId, savedThrough);
	onMount(() => {
		mounted = true;
		return () => { mounted = false; request++; };
	});

	function begin(operation: Operation, reload: (() => Promise<void>) | null = null) {
		recheck = reload;
		suspended = reload !== null && document.hidden;
		busy = operation;
		restartSearch = false;
		message = confirmed = '';
		page = selected = comparison = preview = retryPreview = continuation = null;
		correction = '';
		return ++request;
	}

	function fail(error: unknown, scope?: FindingScope) {
		recheck = null;
		if (accessDenied(error)) {
			resetSearch(filters.through);
			message = 'Operator access is required to read discoveries.';
		} else if (error instanceof ApiError && error.status === 503) {
			message = 'Discoveries is unavailable on this profile. You can still check the source missions.';
		} else if (error instanceof ApiError && error.status === 404) {
			message = 'This record is unavailable. Its evidence may have changed or a newer version may exist.';
		} else if (busy === 'flag') {
			message = error instanceof ApiError && error.status === 409
				? 'This version already has a correction flag. Read it again to check the reason.'
				: 'Correction unconfirmed. Read this version again to check for a flag before retrying.';
		} else if (scope && error instanceof ApiError && error.status === 409) {
			message = 'The results changed. Check the latest preview before saving.';
			retryPreview = scope;
		} else if (busy === 'compare' && error instanceof ApiError && error.status === 409) {
			message = 'A source changed during comparison. Retry the selected study, then compare again.';
		} else if (busy === 'compare' && error instanceof ApiError && error.status === 408) {
			message = 'Checking studies across missions timed out. Retry the selected study, then compare again later.';
		} else if (busy === 'read' && error instanceof ApiError && error.status === 409) {
			message = 'This page changed. Restart the search to see current results.';
			cursors = [null];
			restartSearch = true;
		} else if (busy === 'read' && error instanceof ApiError && error.status === 408) {
			message = 'History verification timed out. Open a source mission to check one comparison at a time.';
		} else if (busy === 'save') {
			message = 'Save unconfirmed. Check the preview again to see what still needs saving.';
			retryPreview = scope ?? null;
		} else if (busy === 'preview') {
			message = 'Could not check the completed comparisons.';
			retryPreview = scope ?? null;
		} else {
			message = 'Could not read research history. Check the link and connection.';
		}
		busy = null;
	}

	async function focusHeading() {
		await tick();
		if (mounted) heading?.focus();
	}

	function scopeFor(cursor?: string | null): FindingScope {
		return { ...(missionId !== null && { mission_id: missionId }), ...(cursor && { cursor }) };
	}

	async function read(id: string | null, options: {
		saved?: string; nextPreview?: string | null; refocusing?: boolean; compare?: boolean; flagged?: CorrectionReason;
	} = {}) {
		const { saved = '', nextPreview = null, refocusing = false, compare = false, flagged } = options;
		const ticket = begin(compare ? 'compare' : flagged ? 'flag' : 'read',
			() => read(id, { saved, nextPreview, refocusing: true, compare, flagged }));
		if (suspended) return;
		try {
			// Keep a saved-through link scoped on reload or retry. Reject even
			// an explicitly empty date instead of broadening it to all history.
			if (invalidCutoff) {
				message = 'The link has an invalid saved-through date. Open all discoveries to choose another date.';
				busy = null;
				return;
			}
			const asOf = filters.through ? filters.through + 'T23:59:59.999999Z' : undefined;
			if (id !== null) {
				const data = compare
					? await compareResearchFindings(id, asOf)
					: { anchor: await (asOf ? getResearchFinding(id, asOf) : getResearchFinding(id)) };
				if (ticket !== request) return;
				const item = data.anchor;
				if (item.id !== id || (missionId !== null && item.mission_id !== missionId)) {
					throw new ApiError(404, 'Record unavailable');
				}
				if (flagged && item.correction_reason !== flagged) throw new Error('Correction unconfirmed');
				selected = item;
				comparison = 'related' in data ? data : null;
				if (flagged) confirmed = 'Correction flag recorded for this version.';
			} else {
				if (!refocusing) form = { ...filters };
				const data = await listResearchFindings({
					...scopeFor(cursors.at(-1)), subject: filters.subject || undefined,
					conclusion: filters.conclusion || undefined, q: filters.q || undefined,
					as_of: asOf,
				});
				if (ticket !== request) return;
				page = data;
				if (data.enabled) {
					confirmed = saved;
					continuation = nextPreview;
				} else {
					resetSearch(filters.through);
				}
			}
			busy = null;
			if (!refocusing && (saved || id !== null)) void focusHeading();
		} catch (error) {
			if (ticket === request) fail(error);
		}
	}

	export async function refresh() {
		if (busy !== 'save' && busy !== 'flag') await read(findingId, { compare: !!comparison });
	}

	// Retain just the parameters of a read. A delayed reply from before
	// the tab was hidden cannot restore a withdrawn result on return.
	function suspend() {
		lastRefocus = -Infinity;
		if (!recheck || suspended) return;
		request++;
		suspended = true;
		page = selected = comparison = preview = null;
		busy = 'read';
	}

	function refocus() {
		if (document.hidden) return suspend();
		if (!mounted || !recheck || (busy && !suspended)) return;
		const now = performance.now();
		if (now - lastRefocus < 150) return;
		lastRefocus = now;
		void recheck();
	}

	async function check(scope: FindingScope, expectedDigest?: string) {
		const ticket = begin('preview', () => check(scope, expectedDigest));
		if (suspended) return;
		try {
			const result = await previewResearchFindings(scope);
			if (ticket !== request) return;
			// Never substitute newly changed results under a confirmation button.
			if (expectedDigest !== undefined && result.preview_digest !== expectedDigest) {
				return fail(new ApiError(409, 'Preview changed'), scope);
			}
			preview = { result, scope };
			const digest = result.preview_digest;
			recheck = () => check(scope, digest);
			busy = null;
			if (expectedDigest === undefined) void focusHeading();
		} catch (error) {
			if (ticket === request) fail(error, scope);
		}
	}

	async function save() {
		if (busy || !preview?.result.items.length) return;
		const { result, scope } = preview;
		const ticket = begin('save');
		try {
			const { saved } = await importResearchFindings(scope, result.preview_digest);
			if (ticket !== request) return;
			if (!Number.isSafeInteger(saved) || saved < 0 || saved > result.items.length) throw new Error();
			resetSearch(filters.through);
			await read(null, {
				saved: saved === 1 ? 'Saved 1 result to history.' : `Saved ${saved} results to history.`,
				nextPreview: result.next_cursor,
			});
		} catch (error) {
			if (ticket === request) fail(error, scope);
		}
	}

	async function flag() {
		if (busy || !selected || selected.correction_reason || !correction) return;
		const id = selected.id;
		const reason = correction;
		const ticket = begin('flag');
		try {
			const receipt = await requestFindingCorrection(id, reason);
			if (ticket !== request) return;
			if (receipt.reason !== reason) throw new Error('Unexpected correction receipt');
			await read(id, { flagged: reason });
		} catch (error) {
			if (ticket === request) fail(error);
		}
	}

	function search() {
		filters = { ...form, q: form.q.trim() };
		cursors = [null];
		// Route changes trigger navigate() and the scoped read. Only the date
		// belongs on the URL. Never put an operator's search text in history.
		if (setSavedThrough && (savedThrough ?? '') !== filters.through) {
			setSavedThrough(filters.through);
		} else {
			void refresh();
		}
	}

	function clearFilters() {
		form = empty();
		search();
	}

	function move(next: string | null) {
		cursors = next ? [...cursors, next] : cursors.slice(0, -1);
		void refresh();
	}
</script>

<svelte:window on:focus={refocus} on:blur={() => { lastRefocus = -Infinity; if (busy) suspend(); }} />
<svelte:document on:visibilitychange={refocus} />

<section aria-label="Discoveries" data-testid="research-discoveries"
	class="mx-auto grid min-w-0 max-w-[1120px] gap-3 text-[13px] leading-relaxed text-sc-ink2 [overflow-wrap:anywhere]">
	<header class="flex flex-wrap items-center justify-between gap-3">
		<div class="flex flex-wrap items-center gap-3">
			<h2 class="text-[17px] font-semibold text-sc-ink" tabindex="-1" bind:this={heading}>
				{findingId !== null ? 'Comparison details' : preview ? 'Preview results' : 'Research history'}
			</h2>
			{#if page?.enabled || selected || preview}
				<span class="rounded-full border border-sc-line2 px-2 py-0.5 text-xs">0 trusted findings</span>
			{/if}
		</div>
		{#if findingId !== null && !invalidCutoff}
			<a class="terminal-button" href={discoveriesHref(missionId) + (filters.through ? '&savedThrough=' + encodeURIComponent(filters.through) : '')}>Back to history</a>
		{:else if preview}
			<button type="button" class="terminal-button" on:click={() => void refresh()}>Close preview</button>
		{:else if page?.enabled}
			<button type="button" class="terminal-button" on:click={() => void check(scopeFor())}>Check for new results</button>
		{/if}
	</header>

	{#if message}
		<div class="flex flex-wrap items-center gap-3 rounded-md border border-[#e7b24a]/40 p-3 text-[#e7b24a]" role="alert">
			<p>{message}</p>
			{#if retryPreview}
				<button type="button" class="underline" on:click={() => retryPreview && void check(retryPreview)}>Recheck preview</button>
			{/if}
			<button type="button" class="underline" on:click={() => void refresh()}>{restartSearch ? 'Restart search' : 'Retry read'}</button>
			{#if filtered && findingId === null && !invalidCutoff}
				<button type="button" class="underline" on:click={clearFilters}>Clear filters</button>
			{/if}
			<a href={missionHref(missionId ?? undefined)} class="text-sc-accent underline">View source missions</a>
			{#if missionId !== null || invalidCutoff}
				<a href={discoveriesHref()} class="text-sc-accent underline">All discoveries</a>
			{/if}
		</div>
	{:else if busy}
		<p role="status">
			{#if busy === 'flag'}Recording the correction flag…
			{:else if busy === 'compare'}Comparing saved studies…
			{:else if busy === 'save'}Saving this page…
			{:else if busy === 'preview'}Checking comparisons…
			{:else}Reading history…{/if}
		</p>
	{:else if page && !page.enabled}
		<div class="terminal-card grid gap-2 p-4" role="status">
			<h3 class="font-medium text-sc-ink">Discoveries is off</h3>
			<p>{page.disabled_reason || 'This profile has not enabled research history.'}</p>
			<a class="justify-self-start text-sc-accent underline" href={missionHref(missionId ?? undefined)}>View source missions</a>
		</div>
	{:else if selected}
		{#if confirmed}<p role="status" class="text-sc-ink">{confirmed}</p>{/if}
		<div class="flex flex-wrap items-center gap-3">
			<button type="button" class="terminal-button min-h-10" on:click={() => void read(findingId, { compare: !comparison })}>
				{comparison ? 'Close comparison' : 'Compare studies'}
			</button>
			<p class="text-xs">
				Compare across saved missions{filters.through ? ' through ' + filters.through + ' UTC' : ''}, including results outside your search filters.
			</p>
		</div>
		{#if comparison}
			<StudyComparison {comparison} through={filters.through} />
		{:else}
			<div class="terminal-card min-w-0"><ComparisonRecord item={selected} view="detail" {missionId} /></div>
			{#if !selected.correction_reason}
				<form class="terminal-card grid min-w-0 gap-2 p-4" on:submit|preventDefault={flag}>
					<h3 class="font-medium text-sc-ink">Report a problem with version {selected.version}</h3>
					<p>One flag can be recorded per version. It leaves the evidence unchanged and starts no work.</p>
					<div class="flex flex-wrap items-end gap-2">
						<label class="grid min-w-0 gap-1">Correction reason
							<select class="terminal-select" required bind:value={correction}>
								<option value="">Choose a reason</option>
								<option value="measurement">Measurement</option>
								<option value="scope">Scope</option>
								<option value="source">Source</option>
							</select>
						</label>
						<button class="terminal-button min-h-10" type="submit" disabled={!correction}>Flag for correction</button>
					</div>
				</form>
			{/if}
		{/if}
	{:else if preview || page}
		{#if missionId}
			<div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
				<span>Only this mission</span>
				<a href={missionHref(missionId)} class="font-plex-mono text-sc-accent underline">{missionId}</a>
				<a href={discoveriesHref()} class="text-sc-accent underline">All discoveries</a>
			</div>
		{/if}
		{#if preview}
			{@const result = preview.result}
			<div class="terminal-card grid gap-1 p-4">
				<p class="font-medium text-sc-ink" role="status">
					{result.items.length ? result.items.length + ' new or updated on this page' : 'No new results on this page'}
					· {result.unchanged} unchanged · {result.unavailable} unavailable
				</p>
				<p>Preview covers all completed comparisons {missionId ? 'in this mission' : 'across missions'}, regardless of search filters. Saving adds these results to history only. Agents cannot use them as guidance.</p>
				{#if result.unavailable}<p>Some comparisons could not be verified. Check their source missions.</p>{/if}
			</div>
			{#if result.items.length}
				<div class="terminal-card min-w-0 divide-y divide-sc-line">
					{#each result.items as item (item.id)}<ComparisonRecord {item} {missionId} view="preview" />{/each}
				</div>
			{/if}
			<div class="flex flex-wrap gap-2">
				{#if result.items.length}
					<button type="button" class="terminal-button-primary min-h-10" on:click={() => void save()}>Save this page</button>
				{/if}
				{#if result.next_cursor}
					<button type="button" class="terminal-button min-h-10" on:click={() => void check(scopeFor(result.next_cursor))}>Next preview</button>
				{/if}
			</div>
		{:else if page}
			<p>{page.publication_hold}</p>
			{#if !missionId}
				{#if page.portfolio_enabled}
					<a class="terminal-button justify-self-start" href="/agents?tab=discoveries&paper=1">Inspect paper portfolio</a>
				{/if}
				{#key filters.through}<HistoricalImport through={filters.through} />{/key}
			{/if}
			{#if confirmed}
				<div class="flex flex-wrap items-center gap-3">
					<p role="status" class="text-sc-ink">{confirmed}</p>
					{#if continuation}
						<button type="button" class="terminal-button" on:click={() => void check(scopeFor(continuation))}>Next preview</button>
					{/if}
				</div>
			{/if}
			<form class="grid min-w-0 items-end gap-2 sm:grid-cols-2 xl:grid-cols-[minmax(12rem,1fr)_9rem_12rem_11rem_auto]"
				on:submit|preventDefault={search}>
				<label class="min-w-0">Search history
					<input class="terminal-input mt-1" type="search" maxlength="100" bind:value={form.q} placeholder="Search comparison text" />
				</label>
				<label>Subject
					<select class="terminal-select mt-1" bind:value={form.subject}>
						<option value="">All subjects</option><option value="strategy">Strategy</option><option value="setting">Setting</option>
					</select>
				</label>
				<label>Outcome
					<select class="terminal-select mt-1" bind:value={form.conclusion}>
						<option value="">All outcomes</option><option value="supported_in_scope">Supported in scope</option>
						<option value="contradicted">Contradicted</option><option value="inconclusive">Inconclusive</option>
					</select>
				</label>
				<label class="min-w-0">Saved through (UTC)
					<input class="terminal-input mt-1 min-w-0" type="date" min="0001-01-01" max="9999-12-31" bind:value={form.through} />
				</label>
				<div class="flex flex-wrap gap-2">
					<button type="submit" class="terminal-button-primary">Search</button>
					{#if filtered}
						<button type="button" class="terminal-button" on:click={clearFilters}>Clear filters</button>
					{/if}
				</div>
			</form>
			{#if filters.through}
				<p class="text-xs">Showing current versions saved by the end of {filters.through} UTC. Superseded or withdrawn versions stay hidden.</p>
			{/if}
			<div class="terminal-card min-w-0 divide-y divide-sc-line">
				{#each page.items as item (item.id)}
					<ComparisonRecord {item} {missionId} view="history" through={filters.through} />
				{:else}
					<p class="p-4" role="status">
						{#if filtered || page.next_cursor || cursors.length > 1}
							No matching results on this page.
						{:else}
							No saved results yet. Check for new results to preview completed comparisons.
						{/if}
					</p>
				{/each}
			</div>
			{#if cursors.length > 1 || page.next_cursor}
				<nav aria-label="History pages" class="flex flex-wrap items-center gap-3">
					<button type="button" class="terminal-button" disabled={cursors.length < 2} on:click={() => move(null)}>Previous</button>
					<span>Page {cursors.length}</span>
					<button type="button" class="terminal-button" disabled={!page.next_cursor} on:click={() => page?.next_cursor && move(page.next_cursor)}>Next</button>
				</nav>
			{/if}
		{/if}
	{/if}
</section>
