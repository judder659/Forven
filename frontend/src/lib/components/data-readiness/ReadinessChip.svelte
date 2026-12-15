<script lang="ts">
	// Is the data this strategy needs stored, fit and current? One verdict chip,
	// expanding to the requirements behind it, each with a fix link to Get data.
	// A slow or failed request must never leave a stale green verdict on screen.
	import { onDestroy } from 'svelte';
	import { checkReadiness, getStrategyReadiness, readinessFixHref, type ReadinessQuery } from '$lib/api/dataReadiness';
	import type { ReadinessReport, ReadinessRequirement } from '$lib/api/dataManagerTypes';

	/** A registered strategy; checked on its own symbol and timeframe. Wins over `query`. */
	export let strategyId: string | null = null;
	/** A strategy being written. */
	export let query: ReadinessQuery | null = null;
	export let debounceMs = 600;
	/** Which edge of the chip the requirement panel lines up with. */
	export let align: 'left' | 'right' = 'left';

	const VERDICT = {
		ready: { word: 'Data ready', chip: 'border-emerald-900 text-emerald-400', dot: 'bg-emerald-400' },
		needs_data: { word: 'Needs data', chip: 'border-amber-900 text-amber-400', dot: 'bg-amber-400' },
		blocked: { word: 'Data blocked', chip: 'border-red-900 text-red-400', dot: 'bg-red-400' },
	} as const;
	const STATUS: Record<ReadinessRequirement['status'], { word: string; tone: string }> = {
		ok: { word: 'OK', tone: 'border-emerald-900 text-emerald-400' },
		warn: { word: 'Warn', tone: 'border-amber-900 text-amber-400' },
		missing: { word: 'Missing', tone: 'border-sc-line2 text-sc-ink2' },
		blocked: { word: 'Blocked', tone: 'border-red-900 text-red-400' },
	};

	let report: ReadinessReport | null = null;
	let loading = false;
	let failed = false;
	let open = false;
	let chip: HTMLButtonElement;
	let root: HTMLDivElement;
	let seq = 0;
	let lastKey = '';
	let timer: ReturnType<typeof setTimeout> | undefined;
	onDestroy(() => { ++seq; clearTimeout(timer); });

	$: key = strategyId
		? `id:${strategyId}`
		: query && query.symbol?.trim() && query.timeframe
			? `q:${JSON.stringify(query)}`
			: '';
	$: schedule(key);

	function schedule(next: string) {
		if (next === lastKey) return;
		lastKey = next;
		clearTimeout(timer);
		open = false;
		failed = false;
		const id = ++seq;
		if (!next) {
			report = null;
			loading = false;
			return;
		}
		loading = true;
		timer = setTimeout(() => void load(id), debounceMs);
	}

	function retry() {
		if (loading || !key) return;
		failed = false;
		open = false;
		loading = true;
		void load(++seq);
	}

	async function load(id: number) {
		try {
			const result = strategyId
				? await getStrategyReadiness(strategyId)
				: await checkReadiness({ ...(query as ReadinessQuery), symbol: (query as ReadinessQuery).symbol.trim() });
			if (id === seq) report = result;
		} catch (error) {
			if (id !== seq) return;
			report = null;
			// Older API versions have no optional readiness endpoint. A manual
			// historical check must still make this limitation explicit.
			const unavailable = (error as { status?: number })?.status === 404
				|| (error instanceof Error && /^404\b/.test(error.message));
			failed = !unavailable || Boolean(query?.start_date);
		} finally {
			if (id === seq) loading = false;
		}
	}

	$: tone = report ? VERDICT[report.verdict] : null;
	$: counted = !report
		? ''
		: report.verdict === 'blocked'
			? countOf('blocked', 'issue')
			: report.verdict === 'needs_data'
				? countOf('missing', 'fix')
				: countOf('warn', 'warning');

	function countOf(status: ReadinessRequirement['status'], noun: string): string {
		const n = report?.requirements.filter((r) => r.status === status).length ?? 0;
		return n ? `${n} ${noun}${n === 1 ? '' : 's'}` : '';
	}
</script>

<svelte:window
	on:keydown={(e) => { if (open && e.key === 'Escape') { open = false; chip?.focus(); } }}
	on:pointerdown={(e) => { if (open && !root?.contains(e.target as Node)) open = false; }}
/>

{#if report && tone}
	<div class="relative inline-block text-left" data-testid="readiness" bind:this={root}>
		<button type="button" on:click={() => (open = !open)} aria-expanded={open} title={loading ? undefined : report.summary}
			bind:this={chip} disabled={loading} aria-busy={loading}
			data-testid="readiness-chip" data-verdict={loading ? undefined : report.verdict}
			class="rounded-md inline-flex min-h-7 items-center gap-1.5 border bg-sc-bg px-2 py-0.5 text-[12px] transition-opacity {loading ? 'opacity-60 text-sc-ink2 border-sc-line' : tone.chip}">
			{#if loading}
				Checking data…
			{:else}
				<span class="h-1.5 w-1.5 rounded-full {tone.dot}" aria-hidden="true"></span>
				<span>{tone.word}</span>
				{#if counted}<span class="normal-case tracking-normal text-sc-ink2">· {counted}</span>{/if}
			{/if}
		</button>
		{#if open}
			<div class="fixed inset-x-3 bottom-3 z-50 max-h-[70dvh] overflow-y-auto overscroll-contain rounded-md border border-sc-line bg-sc-panel shadow-xl sm:absolute sm:inset-x-auto sm:bottom-auto sm:top-full sm:mt-1 sm:w-[28rem] sm:max-w-[90vw] {align === 'right' ? 'sm:right-0' : 'sm:left-0'}"
				role="region" aria-label="Data readiness" data-testid="readiness-panel">
				<div class="flex flex-wrap items-center gap-2 border-b border-sc-line px-3 py-1.5">
					<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Data</span>
					<span class="font-mono text-[11px] text-sc-ink">{report.subject.symbol} · {report.subject.timeframe}</span>
					<button type="button" class="terminal-button ml-auto" on:click={retry}>Recheck</button>
					<button type="button" class="terminal-button" on:click={() => { open = false; chip.focus(); }}>Close</button>
				</div>
				<p class="px-3 py-1.5 text-[11px] text-sc-ink" data-testid="readiness-summary">{report.summary}</p>
				<ul>
					{#each report.requirements as req (req.key)}
						{@const href = req.status === 'ok' ? null : readinessFixHref(req.fix)}
						<li class="border-t border-sc-line px-3 py-1.5 text-[11px]" data-testid="readiness-requirement" data-status={req.status}>
							<div class="flex items-baseline gap-2">
								<span class="w-[4.5rem] shrink-0 border px-1 text-center font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] {STATUS[req.status].tone}">{STATUS[req.status].word}</span>
								<span class="text-sc-ink">{req.label}</span>
							</div>
							<div class="mt-1 text-xs leading-relaxed text-sc-ink2 sm:pl-[5.25rem]">{req.detail}</div>
							{#if href && req.fix}
								<a {href} class="mt-1 block py-1 text-xs text-sc-ink underline decoration-sc-line2 hover:decoration-sc-ink3 sm:pl-[5.25rem]">{req.fix.label} →</a>
							{/if}
						</li>
					{/each}
				</ul>
			</div>
		{/if}
	</div>
{:else if loading}
	<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink4" data-testid="readiness-loading">Checking data…</span>
{:else if failed}
	<button type="button" class="terminal-button text-xs text-amber-400" data-testid="readiness-retry" on:click={retry}>
		Data check unavailable · Retry
	</button>
{/if}
