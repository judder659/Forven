<script lang="ts">
	import { onDestroy, onMount, tick } from 'svelte';
	import { parseUtc, shortDateTime } from '$lib/utils/forge/time';
	import { ApiError } from '$lib/api/core';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import { dialogFocus } from '$lib/utils/dialogFocus';
	import { beforeNavigate } from '$app/navigation';
	import {
		getBrainMemory,
		getBrainMemoryHistory,
		putBrainMemory,
		type BrainMemoryHistoryRow,
		type BrainMemoryState
	} from '$lib/api/brain';

	let state: BrainMemoryState | null = null;
	let history: BrainMemoryHistoryRow[] = [];
	let loading = true;
	let error = '';
	let saveError = '';
	let toast = '';
	let toastTimer: ReturnType<typeof setTimeout> | null = null;
	let realtime: RealtimeRefreshController | null = null;

	let editing = false;
	let draft = '';
	let saving = false;
	let originalBody = '';
	let query = '';
	let editor: HTMLTextAreaElement;
	let originalRevision: string | undefined;
	let historyError = false;
	let requestRevision = 0;
	let disposed = false;

	$: dirty = editing && draft !== originalBody;
	$: conflict = editing && state != null && (state.revision !== originalRevision || state.body !== originalBody);
	beforeNavigate((navigation) => {
		if (!dirty && !saving) return;
		if (navigation.willUnload || saving || !confirm('Discard your unsaved working notes and leave?')) navigation.cancel();
	});

	// Saving, clearing and restoring all replace the full note.
	let confirmMessage = '';
	let confirmResolve: ((ok: boolean) => void) | null = null;

	function askConfirm(message: string): Promise<boolean> {
		confirmMessage = message;
		return new Promise<boolean>((resolve) => {
			confirmResolve = resolve;
		});
	}

	function resolveConfirm(ok: boolean) {
		const resolve = confirmResolve;
		confirmResolve = null;
		confirmMessage = '';
		if (resolve) resolve(ok);
	}

	$: charCount = editing ? Array.from(draft).length : state?.char_count ?? 0;
	$: cap = state?.cap ?? 2000;
	$: pct = cap === 0 ? 0 : Math.min(100, (charCount / cap) * 100);
	$: overCap = charCount > cap;

	// Capture the matched text for highlighting while keeping every character
	// of the notes literal. Search only the excerpts returned by this profile.
	$: needle = query.trim();
	$: matcher = needle ? new RegExp('(' + needle.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')', 'iu') : null;
	$: current = matcher ? (state?.body ?? '').split(matcher) : [state?.body ?? ''];
	$: visible = history.filter(row => !matcher || [
		row.mutated_by, row.before_excerpt, row.after_excerpt, changeLabel(row)
	].some(value => value && matcher.test(value)));

	function changeLabel(row: BrainMemoryHistoryRow): string {
		if (row.mutation_type === 'add') return 'Added';
		if (row.mutation_type === 'remove') return 'Removed';
		return row.after_excerpt === '' ? 'Cleared' : 'Replaced';
	}

	function hideIfDenied(error: unknown) {
		if (!(error instanceof ApiError && [401, 403].includes(error.status))) return false;
		history = [];
		state = null;
		query = '';
		editing = false;
		draft = '';
		originalBody = '';
		originalRevision = undefined;
		saveError = '';
		toast = '';
		resolveConfirm(false);
		return true;
	}

	function showToast(message: string) {
		toast = message;
		if (toastTimer) clearTimeout(toastTimer);
		toastTimer = setTimeout(() => {
			toast = '';
		}, 5000);
	}

	async function refresh(silent = false) {
		if (silent && saving) return;
		const request = ++requestRevision;
		try {
			const [notes, changes] = await Promise.allSettled([getBrainMemory(), getBrainMemoryHistory(20)]);
			if (request !== requestRevision || disposed) return;
			if ((notes.status === 'rejected' && hideIfDenied(notes.reason)) ||
				(changes.status === 'rejected' && hideIfDenied(changes.reason))) {
				error = 'Sign in to read working notes.';
				return;
			}
			historyError = changes.status === 'rejected';
			if (changes.status === 'fulfilled') history = changes.value.history;
			if (notes.status === 'rejected') throw notes.reason;
			state = notes.value;
			error = '';
		} catch (e) {
			if (request === requestRevision) error = e instanceof Error ? e.message : 'Check the connection and retry.';
		} finally {
			if (request === requestRevision) loading = false;
		}
	}

	function reviewLatest() {
		originalBody = state?.body ?? '';
		originalRevision = state?.revision;
		saveError = '';
	}

	async function startEdit() {
		reviewLatest();
		query = '';
		draft = originalBody;
		editing = true;
		await tick();
		editor?.focus();
	}

	function cancelEdit() {
		if (dirty && !confirm('Discard your unsaved working notes?')) return;
		editing = false;
		draft = '';
		saveError = '';
	}

	function canRestore(value: string | null): value is string {
		// A prefix at the excerpt cap or a window around a deep edit can be incomplete.
		return value != null && Array.from(value).length < 200 && !value.startsWith('…') && !value.endsWith('…');
	}

	async function save() {
		if (overCap || saving || confirmResolve || conflict || error || !state) return;
		const body = draft;
		if (body === state.body) {
			editing = false;
			showToast('No changes to save.');
			return;
		}
		await commit(body, `Replace the current working notes with your draft? (${charCount} of ${cap} characters)`, 'Working notes saved.');
	}

	async function commit(body: string, prompt: string, success: string, restoring = false) {
		if (!state?.revision || error || saving || confirmResolve || conflict || disposed || Array.from(body).length > cap) return;
		const revision = state.revision;
		const previous = state.body;
		const fromDraft = editing;
		const confirmed = await askConfirm(prompt);
		if (!confirmed || error || disposed || fromDraft !== editing || (fromDraft && body !== draft)) return;
		if (Array.from(body).length > cap || (restoring && historyError)) return;
		if (revision !== state?.revision || previous !== state?.body) {
			saveError = 'The notes changed during confirmation. Review the current version and try again.';
			return;
		}
		++requestRevision;
		saving = true;
		saveError = '';
		try {
			const next = await putBrainMemory(body, { expectedRevision: revision });
			if (disposed) return;
			state = next;
			editing = false;
			draft = '';
			showToast(success);
			await refresh();
		} catch (e) {
			if (disposed) return;
			if (hideIfDenied(e)) {
				error = 'Sign in to edit working notes.';
				return;
			}
			const msg = e instanceof Error ? e.message : String(e);
			saveError = msg.includes('memory_cap_exceeded') ? `Shorten the draft to ${cap} characters before saving.` : `Could not save. ${msg}`;
			if (!disposed) await refresh();
		} finally {
			saving = false;
		}
	}

	function formatTimestamp(value: string | null | undefined): string {
		if (!value) return '—';
		const stamp = parseUtc(value);
		return stamp === null ? value : new Date(stamp).toLocaleString();
	}

	onMount(() => {
		void refresh(false);
		realtime = createRealtimeRefresh(() => refresh(true), {
			seeded: true, fallbackMs: 30000, wsDebounceMs: 1500, pollWhenWsOfflineOnly: false
		});
		realtime.start();
	});

	onDestroy(() => {
		disposed = true;
		requestRevision++;
		realtime?.stop();
		if (toastTimer) clearTimeout(toastTimer);
		// Reject any in-flight confirm so a pending save() promise can settle.
		if (confirmResolve) resolveConfirm(false);
	});
</script>

{#snippet highlight(parts: string[])}
	{#each parts as part, index}{#if index % 2}<mark>{part}</mark>{:else}{part}{/if}{/each}
{/snippet}

<div class="notes">
	{#if loading}
		<p role="status">Reading working notes…</p>
	{/if}
	{#if error}
		<div class="notice" role="alert">
			{#if state}Working notes may be out of date.{/if} {error}
			<button type="button" class="link" on:click={() => refresh()}>Retry</button>
		</div>
	{/if}

	{#if state}
		<div class="tools">
			<p>Brain reads these notes at the start of each cycle. <a href="/agents?agent=brain">Agent memory →</a></p>
			{#if !editing}
				<label class="search">
					<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
						<circle cx="10" cy="10" r="7" /><path d="m15 15 6 6" />
					</svg>
					<input type="search" placeholder="Search notes and changes" aria-label="Search notes and changes" bind:value={query} />
				</label>
			{/if}
		</div>
		<div class="workspace">
			<section class="panel current" aria-label="Current working notes">
				<header>
					<div class="min-w-0">
						<h2>{editing ? 'Edit notes' : 'Current notes'}</h2>
						{#if state.updated_at || state.updated_by}
							<p>Updated{state.updated_by ? ' by ' + state.updated_by : ''}{#if state.updated_at}{' · '}<time title={formatTimestamp(state.updated_at)}>{shortDateTime(state.updated_at)}</time>{/if}</p>
						{/if}
					</div>
					{#if !editing}
						<div class="actions">
							<button type="button" class="outline-btn" title="Refresh" aria-label="Refresh" disabled={saving} on:click={() => refresh()}><AgentIcon name="refresh" /></button>
							<button type="button" class="primary" on:click={startEdit} disabled={saving || !!error || !state.revision}>Edit</button>
						</div>
					{:else if dirty}
						<span>Unsaved changes</span>
					{/if}
				</header>

				{#if editing}
					{#if conflict}
						<div class="notice" role="alert">
							<p>Working notes changed while you were editing. Review the latest version and merge any changes into your draft.</p>
							<p class="copy">{state.body || 'The notes were cleared.'}</p>
							<button type="button" class="link" on:click={reviewLatest}>I reviewed the latest notes</button>
						</div>
					{/if}
					<textarea
						bind:this={editor}
						bind:value={draft}
						rows="13"
						aria-label="Working notes draft"
						aria-invalid={overCap}
						placeholder="What should Brain keep in mind next cycle?"
						disabled={saving}
					></textarea>
				{:else if state.body}
					{#if needle}
						<p role="status">{(current.length - 1) / 2} {current.length === 3 ? 'match' : 'matches'} in current notes</p>
					{/if}
					<div class="copy" data-testid="current-notes">{@render highlight(current)}</div>
				{:else}
					<p class="empty">No working notes yet. Choose Edit to add a focus or blocker for the next cycle.</p>
				{/if}

				{#if saveError}
					<p class="notice" role="alert">{saveError}</p>
				{/if}
				{#if !state.revision}
					<p class="notice" role="status">Refresh to get the latest revision before editing.</p>
				{/if}
				<footer>
					<div class="capacity" class:over={overCap}>
						<div class="track" aria-hidden="true"><div style:width={pct + '%'}></div></div>
						<span>{charCount} / {cap} characters</span>
						{#if overCap}<span role="alert">Remove {charCount - cap} more {charCount - cap === 1 ? 'character' : 'characters'}.</span>{/if}
					</div>
					{#if editing}
						<div class="actions">
							<button type="button" class="outline-btn" on:click={cancelEdit} disabled={saving}>Cancel</button>
							<button type="button" class="primary" on:click={save} disabled={saving || overCap || conflict || !!error || !state.revision}>{saving ? 'Saving…' : 'Save'}</button>
						</div>
					{:else if state.body}
						<button type="button" class="link clear" disabled={saving || !!error || !state.revision}
							on:click={() => commit('', 'Clear all working notes? Only a short excerpt may remain in the history.', 'Working notes cleared.')}>Clear notes</button>
					{/if}
				</footer>
			</section>

			<section class="panel history" aria-label="Recent changes">
				<header>
					<h2>Recent changes</h2>
					<span class="count">{needle ? visible.length + ' of ' : ''}{history.length}</span>
				</header>
				<p>Up to 20 changes. Only complete notes can be restored from these excerpts.</p>
				{#if historyError}
					<div class="notice" role="status">
						Change history is unavailable. {history.length ? 'Showing the last loaded excerpts.' : ''}
						<button type="button" class="link" on:click={() => refresh()}>Retry history</button>
					</div>
				{/if}
				{#if visible.length}
					<ul>
						{#each visible as row (row.id)}
							{@const before = row.before_excerpt ?? ''}
							{@const after = row.after_excerpt ?? ''}
							{@const preview = matcher?.test(before) && !matcher.test(after) ? before : after || before}
							<li>
								<details>
									<summary>
										<span class="event" data-type={row.mutation_type}>{changeLabel(row)}</span>
										<time title={formatTimestamp(row.mutated_at)}>{shortDateTime(row.mutated_at)}</time>
										<span class="arrow"><AgentIcon name="chevron" size={15} /></span>
										<span class="author">{row.mutated_by ?? 'Unknown author'} · #{row.id}</span>
										{#if preview}<span class="preview">{@render highlight(matcher ? preview.split(matcher) : [preview])}</span>{/if}
									</summary>
									<div class="compare">
										<h3>Before</h3>
										<p class="copy">{@render highlight(matcher ? before.split(matcher) : [before])}{#if !before}<i>{row.before_excerpt == null ? 'Unavailable' : 'Empty'}</i>{/if}</p>
										<h3>After</h3>
										<p class="copy">{@render highlight(matcher ? after.split(matcher) : [after])}{#if !after}<i>{row.after_excerpt == null ? 'Unavailable' : 'Empty'}</i>{/if}</p>
										{#if !editing && canRestore(row.before_excerpt) && before !== state.body && Array.from(before).length <= cap}
											<button type="button" class="link" disabled={saving || historyError || !!error || !state.revision}
												on:click={() => commit(before, 'Restore the previous notes from change #' + row.id + '? ' + (before ? 'This replaces the current notes.' : 'This clears the current notes.'), 'Working notes restored.', true)}>Revert to before</button>
										{/if}
									</div>
								</details>
							</li>
						{/each}
					</ul>
				{:else if needle && history.length}
					<p class="empty">No matching changes. <button type="button" class="link" on:click={() => query = ''}>Clear search</button></p>
				{:else if !historyError}
					<p class="empty">No changes recorded yet.</p>
				{/if}
			</section>
		</div>
	{/if}

	{#if confirmMessage}
		<button type="button" class="backdrop" aria-label="Dismiss confirmation" tabindex="-1" on:click={() => resolveConfirm(false)}></button>
		<div class="panel confirm" use:dialogFocus role="dialog" aria-modal="true" aria-label="Confirm" tabindex="-1"
			on:keydown={e => { if (e.key === 'Escape') resolveConfirm(false); }}>
			<p>{confirmMessage}</p>
			<div class="actions">
				<button type="button" class="outline-btn" on:click={() => resolveConfirm(false)}>Cancel</button>
				<button type="button" class="primary" on:click={() => resolveConfirm(true)}>Confirm</button>
			</div>
		</div>
	{/if}
	{#if toast}<div class="panel toast" role="status">{toast}</div>{/if}
</div>

<style>
	.notes { container-type: inline-size; min-width: 0; color: #a4b5cc; font-size: 13px; line-height: 1.55; overflow-wrap: anywhere; }
	.workspace { display: grid; grid-template-columns: minmax(0, 1.7fr) minmax(325px, 1fr); align-items: start; gap: 16px; }
	.panel { padding: clamp(14px, 2cqw, 20px); min-width: 0; border-radius: 14px; border: 1px solid #253146; background: #101824; }
	.tools, header, footer, .actions, .capacity, .search { display: flex; gap: 8px 12px; align-items: center; flex-wrap: wrap; }
	.tools, header, footer { justify-content: space-between; }
	.tools { margin-bottom: 16px; }
	.tools p { flex: 1 1 380px; }
	.search { flex: 1 1 245px; max-width: 355px; flex-wrap: nowrap; gap: 8px; background: #101824; padding: 8px 12px; border: 1px solid #2c3b53; border-radius: 8px; }
	.search:focus-within, textarea:focus { border-color: #8dbfff; }
	input { width: 100%; min-width: 0; background: transparent; color: #e9f1fe; outline: none; }
	textarea { resize: vertical; width: 100%; min-height: 150px; padding: 13px; background: #0b111b; color: #e9f1fe; border-radius: 10px; border: 1px solid #30445d; font-size: 14px; line-height: 1.7; outline: none; }
	.actions { gap: 8px; }
	.primary, .outline-btn { display: inline-flex; justify-content: center; align-items: center; min-height: 35px; border-radius: 8px; font-size: 13px; font-weight: 550; border: 1px solid #31435c; padding: 6px 11px; color: #d6e6fb; }
	.primary { background: #8dbfff; border-color: transparent; color: #091523; padding-inline: 17px; }
	.primary:hover:enabled { background: #b1d4ff; }
	.outline-btn:hover:enabled { background: #1c2a40; }
	button:disabled { opacity: .55; cursor: not-allowed; }
	a, .link { color: #8dbfff; }
	a:hover, .link:hover:enabled { text-decoration: underline; }
	.clear { color: #b8c9e1; }
	.clear:hover:enabled { color: #ffadb4; }
	h2 { margin: 0; color: #e9f1fe; font-size: 16px; font-weight: 600; }
	.current header { margin-bottom: 16px; border-bottom: 1px solid #253146; padding-bottom: 14px; }
	.copy { white-space: pre-wrap; color: #dce7f6; font-size: 14px; line-height: 1.75; }
	.current > .copy { margin: 8px 0 0; max-width: 90ch; }
	mark { color: #f1f7ff; background: #2c5385; border-radius: 2px; }
	footer { margin-top: 18px; border-top: 1px solid #253146; padding-top: 14px; }
	.capacity { font-size: 12px; font-variant-numeric: tabular-nums; }
	.track { width: 92px; height: 5px; background: #24354c; border-radius: 8px; }
	.track div { background: #8dbfff; height: 100%; border-radius: inherit; }
	.over { color: #ff9da5; }
	.over .track div { background: currentColor; }
	.count { border-radius: 6px; background: #1d2d42; padding: 1px 7px; font-size: 12px; }
	.history > p { margin-top: 4px; }
	.history ul { margin: 14px 0 0; padding: 0; list-style: none; max-height: min(66vh, 720px); overflow-y: auto; }
	li { border-top: 1px solid #253146; }
	summary { cursor: pointer; display: grid; align-items: center; grid-template-columns: 1fr auto auto; gap: 3px 10px; padding: 13px 3px; }
	summary::-webkit-details-marker { display: none; }
	summary:hover .event { color: #8dbfff; }
	.event { font-size: 14px; font-weight: 550; color: #e1ecfa; }
	.event[data-type=add] { color: #67dec0; }
	.event[data-type=remove] { color: #ffc48b; }
	.author, summary time { font-size: 12px; }
	.author, .preview { grid-column: 1/-1; }
	.preview { display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; margin-top: 3px; color: #c3d2e7; }
	details[open] .preview { display: none; }
	details[open] .arrow { transform: rotate(90deg); }
	.compare { display: grid; gap: 5px; background: #0b131f; padding: 12px; border-radius: 8px; margin: 0 0 12px; }
	.compare h3 { font-weight: 500; font-size: 12px; }
	.compare .copy { font-size: 13px; margin-bottom: 6px; }
	.compare button { justify-self: start; }
	.empty { text-align: center; padding: 28px 10px; }
	.notice { border-left: 2px solid #ebb777; padding: 6px 12px; margin: 8px 0 14px; color: #ffcf92; }
	.notice .copy { margin: 10px 0; }
	.backdrop { position: fixed; inset: 0; z-index: 1001; background: #000a; width: 100%; }
	.confirm, .toast { position: fixed; box-shadow: 0 10px 45px #0006; font-size: 14px; color: #e9f1fe; width: min(420px, calc(100vw - 32px)); }
	.confirm { z-index: 1002; top: 50%; left: 50%; transform: translate(-50%, -50%); }
	.confirm .actions { margin-top: 18px; justify-content: flex-end; }
	.toast { right: 16px; bottom: 16px; z-index: 1000; }
	@container (max-width: 835px) {
		.workspace { grid-template-columns: minmax(0, 1fr); }
		.history ul { max-height: none; }
		.search { max-width: none; }
	}
</style>
