<script lang="ts">
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { cancelJob, getJob } from '$lib/api/backtesting';
	import {
		getComparison, getExample, listReplays, portfolioError, startReplay, type Comparison, type ReplayJob
	} from '$lib/api/portfolio';
	import { getPoolExample } from '$lib/api/pool';
	import TrialPanel from './TrialPanel.svelte';
	import ResearchScorecard from './ResearchScorecard.svelte';
	import { label, stamp, viewLink } from './display';

	export let runId: string;
	let history: Awaited<ReturnType<typeof listReplays>> | null = null;
	let result: Comparison | null = null;
	let job: ReplayJob | null = null;
	let timer: ReturnType<typeof setTimeout> | undefined;
	let busy = true;
	let error = '';
	let cancelled = false;
	let mounted = false;
	let selected: File | null = null;

	const running = (job: ReplayJob) => ['queued', 'running', 'pending'].includes(job.status);
	$: blocked = !history || busy || !!(job && running(job));
	const style = 'min-h-10 rounded border border-sc-line2 bg-sc-panel2 px-3 font-medium text-sc-ink hover:bg-sc-hover disabled:opacity-50';

	onMount(() => {
		mounted = true;
		void refresh();
		return () => { mounted = false; clearTimeout(timer); };
	});
	async function refresh() {
		busy = true;
		error = '';
		try {
			const list = await listReplays();
			if (!mounted) return;
			history = list;
			if (!job && !runId) {
				const active = list.jobs.find(running);
				if (active) {
					watch(active);
					return;
				}
			}
			const id = runId || history.items[0]?.run_id;
			if (id) result = await getComparison(id);
		} catch (err) { error = portfolioError(err); }
		finally { busy = false; }
	}
	function watch(next: ReplayJob) {
		if (!mounted) return;
		clearTimeout(timer);
		job = next;
		if (running(next)) {
			busy = false;
			timer = setTimeout(async () => {
				try {
					watch(await getJob(next.id));
				} catch (err) {
					error = portfolioError(err);
				}
			}, 1000);
		} else if (job.status === 'succeeded' && job.result_id && job.result_id !== runId) {
			// The new run mounts a fresh panel. Keep this one locked until it takes over.
			busy = true;
			void goto(viewLink('replay', { run: job.result_id }), { noScroll: true, keepFocus: true })
				.catch(err => { error = portfolioError(err); })
				.finally(() => { busy = false; });
		} else void refresh();
	}
	function retryRead() {
		if (busy) return;
		error = '';
		if (job && running(job)) watch(job);
		else void refresh();
	}
	async function launch(file?: File | null, pool = false, reservation = false) {
		if (busy || blocked) return;
		busy = true;
		error = '';
		cancelled = false;
		try {
			let payload: Record<string, unknown> | undefined = pool ? await getPoolExample(reservation) : undefined;
			if (file) {
				if (file.size > 12_000_000) throw new SyntaxError('File too large');
				const parsed = JSON.parse(await file.text());
				if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.frames)) throw new SyntaxError();
				payload = parsed;
			}
			if (!mounted) return;
			const submitted = await startReplay(payload);
			result = null;
			watch(submitted);
		} catch (err) {
			error = err instanceof SyntaxError ? 'Choose a valid simulation JSON file up to 12 MB.' : portfolioError(err);
			busy = false;
		}
	}
	async function stop() {
		if (!job || cancelled) return;
		cancelled = true;
		try { await cancelJob(job.id); } catch (err) { error = portfolioError(err); cancelled = false; }
	}
	async function download() {
		try {
			const data = await getExample();
			const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: 'application/json'}));
			const link = document.createElement('a');
			link.href = url;
			link.download = 'forven-synthetic-portfolio.json';
			link.click();
			setTimeout(() => URL.revokeObjectURL(url), 1000);
		} catch (err) { error = portfolioError(err); }
	}
</script>
<section class="grid min-w-0 gap-3 p-3 text-xs text-sc-ink2 md:p-4" aria-label="Replay and shadow" data-testid="portfolio-replay">
	<header class="flex flex-wrap items-center justify-between gap-3">
		<div>
			<h3 class="text-[15px] font-semibold text-sc-ink">Replay and shadow · Simulation only</h3>
			<p>Local inputs only. No venue access or live orders.</p>
		</div>
		<div class="flex flex-wrap gap-2">
			<button class={style} disabled={blocked} on:click={() => launch(null,true)}>Run shared pool example</button>
			<button class={style} disabled={blocked} on:click={() => launch(null,true,true)}>Compare a temporary reservation</button>
			<button class={style} disabled={blocked} on:click={() => launch()}>Run synthetic example</button>
		</div>
	</header>
	{#if !history && busy}<p role="status">Checking for simulations in progress…</p>{/if}
	<TrialPanel />
	<details>
		<summary class="min-h-8 cursor-pointer text-sc-accent">Import a local simulation</summary>
		<p>Choose a JSON file with time-ordered frames and simulated wallet aliases. Use development data or observations set aside for this comparison. Keep credentials and reserved holdouts out of the file.</p>
		<div class="mt-2 flex flex-wrap items-center gap-2">
			<button class={style} on:click={download}>Download example JSON</button>
			<input aria-label="Simulation file" class="max-w-full" type="file" accept="application/json,.json" on:change={e => selected = e.currentTarget.files?.[0] ?? null} />
			<button class={style} disabled={!selected || blocked} on:click={() => launch(selected)}>Run selected file</button>
		</div>
	</details>
	{#if error}
		<p role="alert">{error} <button class="min-h-9 text-sc-accent underline" disabled={busy} on:click={retryRead}>Retry read</button></p>
	{/if}
	{#if job}
		<div role="status" class="flex flex-wrap items-center gap-3">
			<b class="text-sc-ink">{label(job.status)}</b> {job.progress ?? ''} {job.error ?? ''}
			{#if running(job)}
				<button class={style} disabled={cancelled} on:click={stop}>{cancelled ? 'Cancellation requested' : 'Cancel simulation'}</button>
			{/if}
		</div>
	{/if}
	{#if history?.items.length}
		<label class="grid min-w-0 gap-1">Saved comparisons
			<select value={runId || history.items[0].run_id} class="min-h-10 w-full min-w-0 rounded border border-sc-line bg-sc-panel2 px-2 text-sc-ink"
				on:change={e => goto(viewLink('replay', {run: e.currentTarget.value}), {noScroll: true, keepFocus: true})}>
				{#each history.items as item}
					<option value={item.run_id}>{stamp(item.created_ms)} · {item.provenance} · {item.mode} · {item.frames} frames · {item.run_id.slice(0, 8)}</option>
				{/each}
			</select>
		</label>
	{:else if history && !job && !error}
		<p>No saved comparisons. Run the four-session example to inspect sizing, partial fills and cost sensitivity.</p>
	{/if}
	{#if result && !blocked}<ResearchScorecard report={result} />{/if}
</section>
