<script lang="ts" context="module">
	// No local storage. An uncertain response survives navigation within this
	// tab, but never becomes a persisted copy of an operator's research.
	let pending: { idea: string; url: string; marketsRaw: string; timeframesRaw: string; notes: string;
		submission: { body: string; id: string }; errorMsg: string } | undefined;
</script>

<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import { taskHref } from '$lib/utils/navigationLinks';
	import { dialogFocus } from '$lib/utils/dialogFocus';
	import { getSymbols } from '$lib/api/data';
	import { previewIdeaUrl, submitIdea, type IdeaUrlPreview } from '$lib/api/ideas';

	export let open = false;

	const dispatch = createEventDispatcher<{ submitted: { taskId: number | null }; close: void }>();

	let idea = '';
	let url = '';
	let marketsRaw = '';
	let timeframesRaw = '';
	let notes = '';
	let submitting = false;
	let previewing = false;
	let previewVersion = 0;
	let preview: IdeaUrlPreview | null = null;
	let errorMsg: string | null = null;
	let queuedTaskId: number | null | undefined = undefined;
	let submission: { body: string; id: string } | undefined;
	let reused = false;
	let uncertain = false;
	if (pending) {
		({ idea, url, marketsRaw, timeframesRaw, notes, submission, errorMsg } = pending);
		uncertain = true;
	}
	let marketOptions: string[] = [];
	let scopeLoaded = false;
	$: if (open && !scopeLoaded) {
		scopeLoaded = true;
		void getSymbols()
			.then((values) => (marketOptions = values))
			.catch(() => {});
	}

	$: canSubmit = !submitting && (idea.trim().length > 0 || url.trim().length > 0);

	function splitList(raw: string): string[] {
		return raw
			.split(/[,\n]/)
			.map((item) => item.trim())
			.filter((item) => item.length > 0);
	}

	function reset(): void {
		pending = undefined;
		idea = '';
		url = '';
		marketsRaw = '';
		timeframesRaw = '';
		notes = '';
		clearPreview();
		errorMsg = null;
		queuedTaskId = undefined;
		submission = undefined;
		reused = false;
		uncertain = false;
	}

	function close(): void {
		if (submitting) return;
		if (!uncertain) reset();
		dispatch('close');
	}

	function clearPreview(): void {
		previewVersion += 1;
		previewing = false;
		preview = null;
	}

	async function handlePreview(): Promise<void> {
		if (!url.trim() || previewing || submitting) return;
		const version = ++previewVersion;
		previewing = true;
		errorMsg = null;
		try {
			const response = await previewIdeaUrl(url.trim());
			if (version === previewVersion) preview = response;
		} catch (err) {
			if (version === previewVersion) {
				preview = { ok: false, error: err instanceof Error ? err.message : 'Preview failed.' };
			}
		} finally {
			if (version === previewVersion) previewing = false;
		}
	}

	async function handleSubmit(): Promise<void> {
		if (submitting || !canSubmit) return;
		submitting = true;
		errorMsg = null;
		try {
			const markets = splitList(marketsRaw);
			const timeframes = splitList(timeframesRaw);
			const payload = {
				text: idea.trim() || undefined,
				url: url.trim() || undefined,
				target_assets: markets.length ? markets : undefined,
				target_timeframes: timeframes.length ? timeframes : undefined,
				notes: notes.trim() || undefined,
			};
			// Keep the same key after an ambiguous response, until the intent changes.
			const body = JSON.stringify(payload);
			if (submission?.body !== body) {
				const id = crypto.randomUUID?.() ??
					Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
				submission = { body, id };
			}
			const res = await submitIdea({ ...payload, submission_id: submission.id });
			uncertain = false;
			pending = undefined;
			if (res.ok) {
				clearPreview();
				queuedTaskId = res.task_id;
				reused = res.disposition === 'reused';
				dispatch('submitted', { taskId: res.task_id });
			} else {
				errorMsg = res.error;
			}
		} catch (err) {
			uncertain = Boolean(submission);
			errorMsg = err instanceof Error ? err.message : 'Submit failed.';
			if (submission) pending = { idea, url, marketsRaw, timeframesRaw, notes, submission, errorMsg };
		} finally {
			submitting = false;
		}
	}

	function onBackdropClick(event: MouseEvent): void {
		if (event.target === event.currentTarget) close();
	}
</script>

{#if open}
	<div
		class="fixed inset-0 z-50 flex items-start justify-center bg-sc-bg/80 px-4 py-4 sm:py-6"
		on:click={onBackdropClick}
		on:keydown={(e) => e.key === 'Escape' && close()}
		role="presentation"
	>
		<div
			use:dialogFocus
			class="rounded-md flex max-h-[calc(100dvh-3rem)] w-full max-w-2xl flex-col border border-sc-line bg-sc-panel text-sc-ink"
			role="dialog"
			aria-modal="true"
			aria-labelledby="submit-idea-title"
		>
			<header class="flex shrink-0 items-center justify-between border-b border-sc-line px-4 py-2">
				<h2 id="submit-idea-title" class="text-[14px] font-semibold text-sc-ink2">
					Submit an idea
				</h2>
				<button
					type="button"
					class="text-sc-ink3 hover:text-sc-ink"
					aria-label="Close"
					disabled={submitting}
					on:click={close}
				>
					✕
				</button>
			</header>

			{#if queuedTaskId !== undefined}
				<div class="space-y-3 px-5 py-5 text-sm text-sc-ink">
					<p>
						{#if reused}
							Already received as task T{queuedTaskId}. No new task was created.
						{:else}
							Queued as task T{queuedTaskId}. Registered strategies will appear in The Forge.
						{/if}
					</p>
					<div class="flex flex-wrap justify-end gap-2">
						{#if queuedTaskId}<a class="terminal-button text-[12px]" href={taskHref({ id: queuedTaskId }, '/lab')}>View task</a>{/if}
						<button type="button" class="terminal-button text-[12px]" on:click={reset}>Submit another</button>
						<button type="button" class="terminal-button-primary text-[12px]" on:click={close}>Done</button>
					</div>
				</div>
			{:else}
				<div class="min-h-0 space-y-4 overflow-y-auto px-5 py-5">
					{#if errorMsg}
						<div role="alert" class="border border-red-900 bg-red-500/5 px-3 py-2 text-xs text-red-400">{errorMsg}</div>
					{/if}

					<label class="block font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
						Idea
						<textarea
							bind:value={idea}
							disabled={submitting || uncertain}
							rows="5"
							placeholder="What the market does, and why you think it's tradable."
							class="terminal-input mt-2 w-full"
						></textarea>
					</label>

					<div>
						<label class="block font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
							Source URL (optional)
							<div class="mt-2 flex gap-2">
								<input
									bind:value={url}
									disabled={submitting || uncertain}
									placeholder="Article, post, video or repo"
									class="terminal-input w-full"
									on:input={clearPreview}
								/>
								<button
									type="button"
									class="terminal-button shrink-0 text-[12px]"
									disabled={submitting || uncertain || !url.trim() || previewing}
									on:click={handlePreview}
								>
									{previewing ? 'Reading…' : 'Preview'}
								</button>
							</div>
						</label>
						{#if preview}
							{#if preview.ok}
								<div class="mt-2 border border-sc-line p-3 text-xs text-sc-ink2">
									<div class="font-bold text-sc-ink">{preview.title || preview.url}</div>
									<p class="mt-1 line-clamp-4 whitespace-pre-line">{preview.content_preview}</p>
								</div>
							{:else}
								<div class="mt-2 text-xs text-red-400">{preview.error}</div>
							{/if}
						{/if}
					</div>

					<datalist id="idea-timeframe-options">
						{#each ['1m', '5m', '15m', '30m', '1h', '4h', '1d'] as tf}<option value={tf}></option>{/each}
					</datalist>
					<datalist id="idea-market-options">
						{#each marketOptions as market}<option value={market}></option>{/each}
					</datalist>
					<div class="grid grid-cols-2 gap-3">
						<label class="block font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
							Markets (optional)
							<input
								bind:value={marketsRaw}
								disabled={submitting || uncertain}
								placeholder="BTC/USDT, ETH/USDT"
								list="idea-market-options"
								class="terminal-input mt-2 w-full"
							/>
						</label>
						<label class="block font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
							Timeframes (optional)
							<input
								bind:value={timeframesRaw}
								disabled={submitting || uncertain}
								placeholder="1h, 4h"
								list="idea-timeframe-options"
								class="terminal-input mt-2 w-full"
							/>
						</label>
					</div>

					<label class="block font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
						Notes (optional)
						<textarea
							bind:value={notes}
							disabled={submitting || uncertain}
							rows="2"
							placeholder="Anything else the agent should know."
							class="terminal-input mt-2 w-full"
						></textarea>
					</label>

					<p class="text-[11px] text-sc-ink3">
						The strategy-developer writes the idea up (what it exploits, why, and what would prove it wrong) and
						builds strategies from it. This runs in every system mode.
					</p>
				</div>
				{#if uncertain}
					<p class="px-5 pb-2 text-xs text-yellow-400">Receipt unknown. Retry uses the same submission ID. Discard to start a different idea.</p>
				{/if}
				<div class="flex shrink-0 flex-wrap justify-end gap-2 border-t border-sc-line bg-sc-panel px-5 py-3">
					<button type="button" class="terminal-button text-[12px]" disabled={submitting} on:click={() => uncertain ? reset() : close()}>{uncertain ? 'Discard draft' : 'Cancel'}</button>
					<button
						type="button"
						class="terminal-button-primary text-[12px] disabled:opacity-50"
						on:click={handleSubmit}
						disabled={!canSubmit}
					>
						{submitting ? 'Submitting…' : uncertain ? 'Retry same submission' : 'Submit idea'}
					</button>
				</div>
			{/if}
		</div>
	</div>
{/if}
