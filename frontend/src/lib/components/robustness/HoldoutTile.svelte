<script lang="ts">
	import { onMount } from 'svelte';

	import { getHoldoutSummary, submitHoldout, type HoldoutSummary } from '$lib/api/backtesting';

	export let strategyId: string;

	let summary: HoldoutSummary | null = null;
	let error = '';
	let submitting = false;
	let active = false;
	let currentId = '';
	let request = 0;
	let poll: ReturnType<typeof setTimeout> | undefined;

	const LABELS: Record<HoldoutSummary['state'], string> = {
		pass: 'PASSED',
		fail: 'FAILED',
		running: 'RUNNING',
		review: 'OPERATOR REVIEW',
		configuration_hold: 'CHECK SETTINGS',
		read_only: 'SEALED',
		missing: 'NOT RUN YET',
		exempt: 'EXEMPT',
		budget_exhausted: 'FAMILY LIMIT REACHED',
		errored: 'ERRORED',
		off: 'OFF',
	};

	async function load(id: string): Promise<void> {
		const ticket = ++request;
		clearTimeout(poll);
		if (id !== currentId) {
			currentId = id;
			summary = null;
			error = '';
		}
		try {
			const next = await getHoldoutSummary(id);
			if (!active || id !== strategyId || ticket !== request) return;
			summary = next;
			error = '';
			if (next?.state === 'running') poll = setTimeout(() => void load(id), 5000);
		} catch (err) {
			if (!active || id !== strategyId || ticket !== request) return;
			summary = null;
			error = err instanceof Error ? err.message : String(err);
		}
	}

	async function runTest(): Promise<void> {
		if (submitting || currentId !== strategyId || summary?.state !== 'missing') return;
		const id = strategyId;
		submitting = true;
		try {
			await submitHoldout(id);
			if (active && id === strategyId) await load(id);
		} catch (err) {
			if (!active || id !== strategyId) return;
			summary = null;
			error = err instanceof Error ? err.message : String(err);
		} finally {
			submitting = false;
		}
	}

	function badge(state: string): string {
		if (state === 'pass') return 'border-emerald-900 bg-emerald-500/10 text-emerald-400';
		if (state === 'review' || state === 'configuration_hold') return 'border-amber-700/60 bg-amber-500/10 text-amber-400';
		if (state === 'fail') return 'border-red-900 bg-red-500/10 text-red-400';
		return 'border-sc-line2 text-sc-ink2';
	}

	function day(value: string | null | undefined): string {
		return value ? value.slice(0, 10) : '—';
	}

	function fractionPct(value: number | undefined): string {
		const pct = Number(value ?? 0) * 100;
		return `${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%`;
	}

	onMount(() => {
		active = true;
		return () => {
			active = false;
			clearTimeout(poll);
		};
	});

	$: if (active && strategyId) void load(strategyId);
	$: stage = summary?.holdout_stage === 'live' ? 'live trading' : summary?.holdout_stage === 'paper' ? 'paper trading' : 'promotion';
	$: result = summary?.state === 'pass' || summary?.state === 'fail' ? summary.latest?.result : undefined;
	$: oos = result?.out_of_sample;
	$: hurdle = result?.baseline_hurdle;
</script>

{#if summary?.enabled}
	<div class="mb-3 terminal-card px-4 py-3" data-testid="holdout-tile">
		<div class="flex flex-wrap items-center gap-2">
			<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink2">Held-back test</span>
			<span class={`border px-1.5 py-0.5 text-[10px] font-bold ${badge(summary.state)}`}>{LABELS[summary.state] ?? summary.state}</span>
			<span class="text-[10px] text-sc-ink3">
				{#if summary.state === 'configuration_hold'}
					Research reads and held-back tests are paused.
				{:else}
					research data ends {day(summary.cutoff)} · one shot per config ·
					{summary.paper_mode === 'enforce' ? `a pass is required before ${stage}` : `holdout mode ${summary.paper_mode}`}
				{/if}
			</span>
		</div>

		{#if result && oos}
			<div class="mt-2 grid grid-cols-2 gap-3 sm:grid-cols-4">
				<div>
					<div class="text-[10px] text-sc-ink3">Held back</div>
					<div class="mt-1 font-mono text-sm text-sc-ink2">{day(result.held_back?.start)} → {day(result.held_back?.end)}</div>
				</div>
				<div>
					<div class="text-[10px] text-sc-ink3">Net return</div>
					<div class="mt-1 font-mono text-sm {Number(oos.total_return_pct ?? 0) > 0 ? 'text-emerald-400' : 'text-red-400'}">
						{fractionPct(oos.total_return_pct)}
					</div>
				</div>
				<div>
					<div class="text-[10px] text-sc-ink3">Trades</div>
					<div class="mt-1 font-mono text-sm text-sc-ink2">{oos.total_trades ?? oos.trades ?? 0}</div>
				</div>
				<div>
					<div class="text-[10px] text-sc-ink3">Alpha / yr vs baselines</div>
					<div class="mt-1 font-mono text-sm text-sc-ink2">
						{hurdle?.alpha_pct != null ? `${hurdle.alpha_pct >= 0 ? '+' : ''}${Number(hurdle.alpha_pct).toFixed(1)}%` : '—'}
					</div>
				</div>
			</div>
			{#if result.family}
				<div class="mt-2 text-[10px] text-sc-ink3">
					'{result.family}' family shot {result.family_shot ?? '?'}{summary.max_family_shots ? ` of ${summary.max_family_shots}` : ''} for this cutoff
				</div>
			{/if}
			{#if result.verdict_reasons?.length}
				<ul class="mt-2 list-disc space-y-0.5 pl-4 text-[11px] text-red-400" data-testid="holdout-reasons">
					{#each result.verdict_reasons as reason}<li>{reason}</li>{/each}
				</ul>
			{/if}
		{:else if summary.state === 'configuration_hold'}
			<p class="mt-2 text-xs text-amber-400">{summary.reason ?? 'Check the cutoff in Research settings.'}</p>
		{:else if summary.state === 'read_only'}
			<p class="mt-2 text-xs text-sc-ink2">
				This supervised paper session keeps the test period sealed. Check prior usage in the original profile.
			</p>
		{:else if summary.state === 'review'}
			<p class="mt-2 break-words text-xs text-sc-ink2">
				{summary.reason ?? 'The original held-back result could not be verified.'}
				Check the original record{summary.result_id ? ` (${summary.result_id})` : ''} or restore its backup.
				These parameters cannot use the held-back period again.
			</p>
		{:else if summary.state === 'exempt'}
			<p class="mt-1 text-[11px] text-sc-ink2">{summary.reason ?? 'Created before the holdout'}; judged on forward results instead.</p>
		{:else if summary.state === 'budget_exhausted'}
			<p class="mt-1 text-[11px] text-sc-ink2">
				The '{summary.family}' family has used its {summary.limit} held-back tests for this cutoff.
			</p>
		{:else if summary.state === 'errored'}
			<p class="mt-1 text-[11px] text-red-400">The evaluation errored {summary.attempts} times.</p>
		{:else if summary.state === 'missing'}
			<p class="mt-1 text-[11px] text-sc-ink2">
				Runs automatically when the other checks for {stage} pass.
				<button
					type="button"
					class="rounded-md ml-1 border border-sc-line2 px-2 py-0.5 text-[12px] text-sc-ink2 hover:bg-sc-panel2 disabled:opacity-50"
					title="Spends this candidate's one shot and one of its family's held-back tests for this cutoff"
					disabled={submitting}
					on:click={runTest}
					data-testid="holdout-run"
				>
					Run the one-shot test now
				</button>
			</p>
		{/if}
	</div>
{:else if error}
	<div role="alert" class="mb-3 break-words rounded-md border border-sc-line2 px-4 py-3 text-xs text-sc-ink2">
		Could not verify the held-back test. {error}
		<button type="button" class="ml-2 underline" on:click={() => load(strategyId)}>Refresh status</button>
	</div>
{/if}
