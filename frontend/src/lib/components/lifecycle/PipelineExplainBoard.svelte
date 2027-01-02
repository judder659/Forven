<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import {
		explainPipeline,
		type PipelineExplainResponse,
		type PipelineExplainStrategy,
	} from '$lib/api/lifecycle';
	import { createRealtimeRefresh } from '$lib/utils/realtime';
	import GateMeasurements from './GateMeasurements.svelte';

	export let shared: PipelineExplainResponse | null | undefined = undefined;
	export let sharedError: string | null = null;
	let data: PipelineExplainResponse | null = null;
	$: if (shared !== undefined) {
		data = shared;
		error = sharedError;
		loading = !shared && !sharedError;
	}
	let loading = true;
	let error: string | null = null;
	let expanded: Record<string, boolean> = {};

	const STAGE_ORDER = ['quick_screen', 'gauntlet', 'paper', 'probation', 'live_graduated'] as const;
	$: sharedPool = data?.gates?.paper_pool?.shared_pool_active === true;
	let STAGE_TITLES: Record<string, string>;
	$: STAGE_TITLES = {
		quick_screen: 'Quick Screen',
		gauntlet: 'Gauntlet',
		paper: 'Paper',
		probation: sharedPool ? 'Live checks & pauses' : 'Probation',
		live_graduated: 'Live',
	};

	const STATUS_META: Record<string, { label: string; cls: string; pulse?: boolean }> = {
		queued: { label: 'QUEUED', cls: 'text-sc-ink2 border-sc-line2 bg-sc-panel2' },
		collecting: { label: 'RESULT PENDING', cls: 'text-sc-ink border-sc-line2 bg-sc-panel2' },
		ready: { label: 'READY', cls: 'text-emerald-400 border-emerald-900 bg-emerald-500/10' },
		in_flight: { label: 'RUNNING', cls: 'text-yellow-400 border-yellow-900 bg-yellow-500/10', pulse: true },
		waiting_evidence: { label: 'WAITING ON EVIDENCE', cls: 'text-amber-300 border-amber-900 bg-amber-500/10' },
		blocked_merit: { label: 'FAILED GATE', cls: 'text-red-400 border-red-900 bg-red-500/10' },
		slot_contention: { label: 'SLOT CONTENTION', cls: 'text-orange-400 border-orange-900 bg-orange-500/10' },
		awaiting_operator: { label: 'NEEDS YOU', cls: 'text-purple-400 border-purple-900 bg-purple-500/10' },
		probation: { label: 'PROBATION', cls: 'text-amber-200 border-amber-700 bg-amber-500/10' },
		live: { label: 'LIVE', cls: 'text-emerald-400 border-emerald-900 bg-emerald-500/10' },
		unknown: { label: 'UNKNOWN', cls: 'text-sc-ink2 border-sc-line2 bg-sc-panel2' },
	};

	function statusMeta(status: string, pool: boolean) {
		if (status === 'probation' && pool) return { ...STATUS_META.probation, label: 'LIVE CHECK' };
		return STATUS_META[status] ?? STATUS_META.unknown;
	}

	function fmtDays(days: number | null | undefined): string {
		if (days == null) return '?';
		if (days < 1) return '<1d';
		return `${Math.round(days)}d`;
	}

	function toggle(id: string) {
		expanded = { ...expanded, [id]: !expanded[id] };
	}

	let pending = false;
	let disposed = false;

	async function load(fresh = false) {
		if (pending || disposed) return;
		pending = true;
		try {
			const next = await explainPipeline(fresh ? { fresh: true } : undefined);
			if (disposed) return;
			if (!next?.ok) throw new Error('The latest gate reports are unavailable.');
			data = next;
			error = null;
		} catch (e) {
			error = e instanceof Error ? e.message : 'Failed to load pipeline explanation';
		} finally {
			pending = false;
			loading = false;
		}
	}

	const realtime = createRealtimeRefresh(load, {
		seeded: true,
		fallbackMs: 30_000,
		pollWhenWsOfflineOnly: false,
	});

	onMount(() => {
		if (shared === undefined) {
			void load();
			realtime.start();
		}
	});

	onDestroy(() => {
		disposed = true;
		realtime.stop();
	});

	$: statusCounts = data?.counts?.by_status ?? {};
	$: shown = data?.counts?.shown ?? data?.strategies.length ?? 0;
	$: total = data?.counts?.total ?? shown;
	$: grouped = (data?.strategies ?? []).reduce<Record<string, PipelineExplainStrategy[]>>((acc, s) => {
		(acc[s.pipeline_stage ?? s.stage] ??= []).push(s);
		return acc;
	}, {});
</script>

<div class="space-y-4" data-testid="pipeline-explain-board">
	{#if error}
		<div role="alert" class="rounded-md border border-sc-line2 bg-sc-panel px-4 py-3 text-xs text-sc-ink" data-testid="explain-error">
			{error} {data ? 'Showing the last known gate reports.' : ''}
			<button type="button" class="ml-1 underline" on:click={() => load(true)} disabled={pending}>Retry</button>
		</div>
	{/if}
	{#if loading && !data}
		<div class="text-sc-ink3 text-xs animate-pulse" data-testid="explain-loading">Loading strategy pipeline...</div>
	{:else if data}
		<div class="flex flex-wrap items-baseline justify-between gap-2">
			<h2 class="text-[14px] font-semibold text-sc-ink">Strategy progress</h2>
			<div class="flex flex-wrap items-center gap-3 text-xs text-sc-ink3">
				<span>{shown === total ? `${total} active` : `${shown} reports of ${total} active`}</span>
				{#if data.cache?.stale || data.cache?.refreshing}
					<span data-testid="explain-stale">Cached {Math.round(data.cache.age_seconds)}s ago{data.cache.refreshing ? ' · refreshing' : ''}</span>
				{:else if data.generated_at}
					<span>Checked {new Date(data.generated_at).toLocaleTimeString()}</span>
				{/if}
				{#if shared === undefined && !error}
					<button type="button" class="text-sc-ink2 underline underline-offset-2 hover:text-sc-ink" disabled={pending} on:click={() => load(true)}>Refresh gates</button>
				{/if}
			</div>
		</div>
		{#if !total && !data.errors?.length && !error}
			<div class="rounded-md border border-sc-line bg-sc-panel px-4 py-4 text-[12px] text-sc-ink2" data-testid="explain-first-run">
				<h3 class="mb-1 text-sm font-semibold text-sc-ink">Start with a strategy</h3>
				<p>Quick Screen checks the backtest. Gauntlet tests whether the result holds up. Paper uses simulated trades. Live trading risks real money from the first order.</p>
				<div class="mt-3 flex flex-wrap gap-4">
					<a href="/backtest/new" class="font-medium text-sc-ink underline">Run a manual backtest</a>
					<a href="/strategy-creator" class="font-medium text-sc-ink underline">Create a strategy</a>
				</div>
			</div>
		{/if}
		<!-- Summary counts refer to the loaded cards only. -->
		<div class="flex flex-wrap items-center gap-2 text-[11px]" data-testid="explain-summary">
			{#if shown < total}<span class="text-sc-ink3">Visible reports</span>{/if}
			{#each Object.entries(statusCounts) as [status, count]}
				{@const meta = statusMeta(status, sharedPool)}
				<span class="px-2 py-1 border font-bold uppercase tracking-wider {meta.cls}">
					{meta.label}: {count}
				</span>
			{/each}
			<span class="ml-auto text-sc-ink3">
				preset: <span class="text-sc-ink2 uppercase">{data.pipeline_preset}</span>
				{#if data.truncated}<a href="/lab" class="ml-2 underline">Find another strategy in The Forge</a>{/if}
			</span>
		</div>

		<!--
			explain_pipeline() drops any strategy whose row build raised and reports
			it in data.errors rather than blanking the fleet. Without this the card
			just vanishes and every count above silently under-reports — a board
			that quietly shows you less than the truth is worse than one that admits
			it is incomplete.
		-->
		{#if data.errors?.length}
			<div
				class="border border-red-900 bg-red-500/5 px-3 py-2 text-[11px] text-red-400"
				data-testid="explain-errors"
			>
				<span class="font-bold uppercase tracking-wider">Incomplete view</span> —
				{data.errors.length}
				{data.errors.length === 1 ? 'strategy' : 'strategies'} could not be explained and
				{data.errors.length === 1 ? 'is' : 'are'} missing from the board and from the counts above:
				<span class="text-red-300">{data.errors.map((e) => e.id ?? '?').join(', ')}</span>
			</div>
		{/if}

		<!-- Stage columns -->
		<div class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-5">
			{#each STAGE_ORDER as stage}
				{@const items = grouped[stage] ?? []}
				{@const stageTotal = data.counts.by_pipeline_stage?.[stage] ?? items.length}
				<section class="min-w-0 rounded-md border border-sc-line bg-sc-panel overflow-hidden [overflow-wrap:anywhere]" data-testid="explain-column-{stage}">
					<div class="px-3 py-2.5 border-b border-sc-line flex justify-between items-center">
						<h3 class="text-[13px] font-semibold text-sc-ink">{STAGE_TITLES[stage]}</h3>
						<span class="text-xs text-sc-ink2 tabular-nums">{items.length < stageTotal ? `${items.length} of ${stageTotal}` : stageTotal}</span>
					</div>
					{#if items.length === 0}
						<div class="px-3 py-6 text-center text-sc-ink3 text-[11px]">{stageTotal ? 'No reports in this view' : 'No strategies'}</div>
					{:else}
						<div class="divide-y divide-sc-line">
							{#each items as s (s.id)}
								{@const meta = statusMeta(s.status, sharedPool)}
								<article class="px-3 py-2.5" data-testid="explain-card-{s.id}">
									<div class="flex flex-wrap items-start justify-between gap-2">
										<div class="min-w-0">
											<a href="/lab/strategy/{encodeURIComponent(s.id)}?returnTo={encodeURIComponent(shared === undefined ? '/pipeline' : '/lab')}" class="text-xs text-sc-ink hover:underline truncate block" title={s.name}>
												{s.display_id || s.id}<span class="text-sc-ink3"> · {s.name}</span>
											</a>
											<div class="text-[11px] text-sc-ink3 mt-0.5">
												{s.symbol || '—'}{s.timeframe ? ` ${s.timeframe}` : ''}
												<span class="text-sc-ink3"> · in stage {fmtDays(s.days_in_stage)}</span>
												{#if s.rejections_in_stage > 0}
													<span class="text-sc-ink3"> · {s.rejections_in_stage} rejection{s.rejections_in_stage === 1 ? '' : 's'}</span>
												{/if}
											</div>
										</div>
										<span
											class="max-w-full rounded border px-1.5 py-0.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.04em] {meta.cls} {meta.pulse ? 'animate-pulse' : ''}"
											data-testid="explain-status-{s.id}"
										>{meta.label}</span>
									</div>

									{#if s.blockers.length > 0}
										<div class="mt-1.5 text-[11px] text-sc-ink2 leading-snug" data-testid="explain-blocker-{s.id}" title={s.blockers[0].reason}>
											{s.blockers[0].reason}
										</div>
									{/if}

									{#if s.next_action}
										<div class="mt-1 text-[11px] text-sc-ink2" data-testid="explain-action-{s.id}">
											{#if s.next_action.key === 'wait'}
												{s.next_action.label}
											{:else}
												<a class="underline underline-offset-2 hover:text-sc-ink" href={s.pending_approval
													? `/agents?decision=${s.pending_approval.id}#decisions`
													: `/lab/strategy/${encodeURIComponent(s.id)}?returnTo=${encodeURIComponent(shared === undefined ? '/pipeline' : '/lab')}#gate-card`}>
													{s.next_action.label} →
												</a>
											{/if}
										</div>
									{/if}

									<button
										type="button"
										class="mt-1.5 text-[11px] text-sc-ink3 hover:text-sc-ink2"
										aria-expanded={Boolean(expanded[s.id])}
										on:click={() => toggle(s.id)}
										data-testid="explain-toggle-{s.id}"
									>
										{expanded[s.id] ? '▾ less' : '▸ details'}
									</button>

									{#if expanded[s.id]}
										<div class="mt-2 space-y-2 border-t border-sc-line pt-2" data-testid="explain-detail-{s.id}">
											<GateMeasurements comparisons={s.comparisons ?? []} />
											{#if s.blockers[0]?.validation_steps?.length}
												<p class="text-xs text-sc-ink2">Affected tests · {s.blockers[0].validation_steps.map((key) => key.replaceAll('_', ' ')).join(', ')}</p>
											{/if}
											{#if s.next_transition}
												<div class="text-[11px]">
													<span class="text-sc-ink3 uppercase">Next:</span>
													<span class="text-sc-ink2"> {s.next_transition.label}</span>
													{#if s.next_transition.trigger}
														<div class="text-sc-ink3 mt-0.5">{s.next_transition.trigger}</div>
													{/if}
												</div>
											{/if}

											{#if s.blockers.length > 1}
												<div class="text-[11px] space-y-1">
													<div class="text-sc-ink3 uppercase">All blockers</div>
													{#each s.blockers as b}
														<div class="text-sc-ink2">
															<span class="text-sc-ink3">[{b.kind}]</span> {b.reason}
															{#if b.extra && b.extra.current != null && b.extra.threshold != null}
																<span class="text-sc-ink3"> ({b.extra.current}/{b.extra.threshold} {b.extra.unit || ''})</span>
															{/if}
														</div>
													{/each}
												</div>
											{/if}

											{#if s.evidence.validation_tests && Object.keys(s.evidence.validation_tests).length > 0}
												<div class="text-[11px]">
													<div class="text-sc-ink3 uppercase mb-1">Validation evidence</div>
													<div class="flex flex-wrap gap-1">
														{#each Object.entries(s.evidence.validation_tests) as [key, t]}
															<span class="px-1.5 py-0.5 border border-sc-line2 text-[10px] {t.verdict === 'PASS' ? 'text-emerald-400' : t.verdict === 'FAIL' ? 'text-red-400' : 'text-sc-ink3'}">
																{key}
																{#if t.age_days != null}<span class="text-sc-ink3"> {fmtDays(t.age_days)}</span>{/if}
																{#if t.stale}<span class="text-yellow-400"> STALE</span>{/if}
															</span>
														{/each}
													</div>
												</div>
											{/if}

											{#if s.evidence.last_backtest_age_days != null || s.evidence.last_optimization_age_days != null}
												<div class="text-[11px] text-sc-ink3">
													{#if s.evidence.last_backtest_age_days != null}Last backtest {fmtDays(s.evidence.last_backtest_age_days)} ago.{/if}
													{#if s.evidence.last_optimization_age_days != null} Last optimization {fmtDays(s.evidence.last_optimization_age_days)} ago.{/if}
												</div>
											{/if}

											{#if s.evidence.paper}
												<div class="text-[11px] text-sc-ink2 space-y-0.5">
													{#if s.evidence.probation?.need_trades}
														<div>Matched paper trades: <span class="tabular-nums">{s.evidence.probation.matched ?? '—'}/{s.evidence.probation.need_trades}</span></div>
													{/if}
													{#if s.evidence.paper.last_trade_age_days != null}
														<div>Last paper trade {fmtDays(s.evidence.paper.last_trade_age_days)} ago</div>
													{/if}
												</div>
											{/if}

											{#if s.pending_approval}
												<a
													href="/agents?decision={s.pending_approval.id}#decisions"
													class="block text-[11px] text-purple-300 hover:underline"
													data-testid="explain-approval-{s.id}"
												>
													Pending approval #{s.pending_approval.id} ({s.pending_approval.approval_type || 'approval'}) — review
												</a>
											{/if}

											{#if s.last_rejection}
												<div class="text-[11px] text-sc-ink3" title={s.last_rejection.reason_text || ''}>
													Last rejection at the {s.last_rejection.gate} gate {fmtDays(s.last_rejection.age_days)} ago
													<span class="text-sc-ink3">({s.last_rejection.reason_code})</span>
												</div>
											{/if}
										</div>
									{/if}
								</article>
							{/each}
						</div>
					{/if}
				</section>
			{/each}
		</div>
	{/if}
</div>
