<script lang="ts">
	import { createEventDispatcher, onDestroy, onMount, tick } from 'svelte';
	import {
		getGauntletStatus,
		type DeflatedSharpeInfo,
		type GauntletStatus,
		type GauntletTestEntry,
		type GauntletTestKey,
	} from '$lib/api/lifecycle';
	import { getApprovals } from '$lib/api/forven';
	import { ApiOutcomeUnknownError } from '$lib/api/core';
	import { retryGauntletStep } from '$lib/api/gauntlet';
	import { fmtFraction } from '$lib/utils/strategyContainer/format';
	import { paperCheckDetail, paperVerdict, peerCoverage } from '$lib/utils/strategyContainer/paperChecks';
	import { backtestConfidence } from '$lib/utils/strategyContainer/confidence';

	export let strategyId: string;
	export let stage: string | null | undefined = null;
	export let pollIntervalMs = 10_000;
	export let selectedTestKey: GauntletTestKey | null = null;
	export let testOverrides: Partial<Record<GauntletTestKey, GauntletTestEntry>> = {};

	const dispatch = createEventDispatcher<{
		refresh: { status: GauntletStatus };
		promote: { status: GauntletStatus };
		selectTest: { key: GauntletTestKey };
	}>();

	const TEST_LABELS: Record<GauntletTestKey, string> = {
		walk_forward: 'Walk-Forward',
		monte_carlo: 'Monte Carlo',
		parameter_jitter: 'Param Jitter',
		cost_stress: 'Cost Stress',
		regime_split: 'Regime Split',
	};

	const TEST_ORDER: GauntletTestKey[] = [
		'walk_forward',
		'monte_carlo',
		'parameter_jitter',
		'cost_stress',
		'regime_split',
	];
	const EMPTY_TESTS: Record<GauntletTestKey, GauntletTestEntry | null> = {
		walk_forward: null,
		monte_carlo: null,
		parameter_jitter: null,
		cost_stress: null,
		regime_split: null,
	};

	let status: GauntletStatus | null = null;
	let loading = true;
	let error: string | null = null;
	let pendingApprovalId: number | null = null;
	let approvalUnavailable = false;
	let requestingReview = false;
	let generation = 0;
	let pollHandle: ReturnType<typeof setTimeout> | null = null;
	let destroyed = false;

	$: isGauntlet = (stage ?? '').toLowerCase() === 'gauntlet';
	$: displayTests = status ? ({ ...status.tests, ...testOverrides } as Record<GauntletTestKey, GauntletTestEntry | null>) : EMPTY_TESTS;
	$: displayTestsCompleted = status ? TEST_ORDER.filter((key) => isCompleted(displayTests[key])).length : 0;
	$: displayTestsPassed = status ? TEST_ORDER.filter((key) => isPassed(displayTests[key])).length : 0;
	$: displayMissingRequired = status
		? status.required_tests.filter((key) => !isPassed(displayTests[key]))
		: [];
	$: hasInFlight = !!status && TEST_ORDER.some((k) => {
		const s = (displayTests[k]?.status ?? '').toLowerCase();
		return s === 'submitted' || s === 'running' || s === 'queued' || s === 'pending';
	});
	$: staleTests = status ? TEST_ORDER.filter((k) => isStale(displayTests[k])) : [];

	function cancelPoll() {
		if (pollHandle) {
			clearTimeout(pollHandle);
			pollHandle = null;
		}
	}

	function schedulePoll() {
		cancelPoll();
		const checkingGate = status?.current_step === 'paper_promotion_gate' &&
			(status.workflow_status === 'pending' || status.workflow_status === 'running');
		if (destroyed || requestingReview || (!hasInFlight && !checkingGate) || pollIntervalMs <= 0) return;
		pollHandle = setTimeout(() => {
			void load({ silent: true });
		}, pollIntervalMs);
	}

	async function paperApproval(next: GauntletStatus, id: string): Promise<number | null> {
		if (next.pending_paper_approval_id !== undefined) {
			if (next.pending_paper_approval_id === null) return null;
			if (!Number.isSafeInteger(next.pending_paper_approval_id) || next.pending_paper_approval_id <= 0) {
				throw new Error('Invalid paper approval ID');
			}
			return next.pending_paper_approval_id;
		}
		// During an upgrade an older API may omit the queue projection.
		if (!next.ok || (next.stage ?? stage)?.toLowerCase() !== 'gauntlet') return null;
		const rows = await getApprovals({
			status: 'pending_approval',
			approval_type: 'strategy_promotion_approval',
			target_type: 'strategy',
			target_id: id,
		});
		const request = rows.find((row) => row.target_id === id && row.requested_status === 'paper');
		if (!request) return null;
		if (!Number.isSafeInteger(request.id) || request.id <= 0) throw new Error('Invalid paper approval ID');
		return request.id;
	}

	async function load(opts: { silent?: boolean } = {}) {
		if (requestingReview) return;
		const id = strategyId;
		const request = ++generation;
		const current = () => !destroyed && generation === request && strategyId === id;
		cancelPoll();
		if (!opts.silent) loading = true;
		error = null;
		try {
			const next = await getGauntletStatus(id);
			if (!current()) return;
			if (next.strategy_id !== id) throw new Error('The response belongs to another strategy. Refresh to retry.');
			let approvalId: number | null = null;
			let unavailable = false;
			try {
				approvalId = await paperApproval(next, id);
			} catch {
				unavailable = true;
			}
			if (!current()) return;
			pendingApprovalId = approvalId;
			approvalUnavailable = unavailable;
			status = approvalId !== null || unavailable ? { ...next, ready_for_paper: false } : next;
			dispatch('refresh', { status });
		} catch (err) {
			if (current()) error = err instanceof Error ? err.message : 'Failed to load Gauntlet status. Refresh to retry.';
		} finally {
			if (current()) {
				loading = false;
				// Let the new test entries update hasInFlight, including on first load.
				await tick();
				if (current()) schedulePoll();
			}
		}
	}

	export async function refresh() {
		await load();
	}

	async function retryHeldStep() {
		const recovery = status?.operator_recovery;
		const retry = status?.paper_review_retry ?? (recovery?.action ? recovery : null);
		const id = strategyId;
		if (!retry?.step_id || status?.strategy_id !== id || requestingReview || loading ||
			pendingApprovalId !== null || approvalUnavailable) return;
		const request = ++generation;
		cancelPoll();
		requestingReview = true;
		const current = () => !destroyed && generation === request && strategyId === id;
		try {
			const result = retry.updated_at
				? await retryGauntletStep(retry.step_id, retry.updated_at)
				: await retryGauntletStep(retry.step_id);
			if (result.ok !== true) throw new Error('The gate could not be queued. Refresh to check its status.');
			if (current()) {
				requestingReview = false;
				await load();
			}
		} catch (err) {
			if (!current()) return;
			requestingReview = false;
			if (err instanceof ApiOutcomeUnknownError) {
				// The operator already requested a retry. Check the durable state once
				// before offering another action, including any approval now pending.
				const refreshGeneration = generation + 1;
				await load();
				const held = status?.paper_review_retry ?? status?.operator_recovery;
				if (!destroyed && generation === refreshGeneration && strategyId === id && !error &&
					pendingApprovalId === null && held?.step_id === retry.step_id && held.updated_at === retry.updated_at) {
					error = 'Could not verify the retry. Refresh to check the current review.';
				}
			} else {
				error = err instanceof Error ? err.message : 'Refresh to check the current review.';
			}
		}
	}

	onMount(() => {
		void load();
	});

	onDestroy(() => {
		destroyed = true;
		cancelPoll();
	});

	let lastStrategyId = strategyId;
	$: if (strategyId !== lastStrategyId) {
		lastStrategyId = strategyId;
		status = null;
		pendingApprovalId = null;
		approvalUnavailable = false;
		requestingReview = false;
		void load();
	}

	function formatScore(n: number | null | undefined): string {
		if (n == null || Number.isNaN(Number(n))) return '--';
		const v = Number(n);
		return v >= 100 ? '100' : v.toFixed(1);
	}

	function isStale(entry: GauntletTestEntry | null | undefined): boolean {
		return !!(entry?.stale || entry?.stale_engine || entry?.stale_source || entry?.stale_data);
	}

	function staleReason(entry: GauntletTestEntry | null | undefined): string {
		if (entry?.stale_engine) return 'The backtest engine changed';
		if (entry?.stale_source) return 'The strategy code changed';
		if (entry?.stale_data) return 'The market data may have changed';
		return 'Params changed';
	}

	function dsrTone(verdict: string): string {
		if (verdict === 'PASS') return 'border-emerald-900 bg-emerald-500/10 text-emerald-400';
		if (verdict === 'LOW') return 'border-yellow-900 bg-yellow-500/10 text-yellow-400';
		if (verdict === 'FAIL') return 'border-red-900 bg-red-500/10 text-red-400';
		return 'border-sc-line text-sc-ink2';
	}

	function dsrTrialsLine(info: DeflatedSharpeInfo): string {
		if (info.n_trials == null) return '';
		const swarm = info.swarm_cluster_attempts ?? 0;
		const discarded = Math.max(0, (info.discovery_trials ?? 0) - 1);
		const previews = info.preview_trials ?? 0;
		const profiles = info.execution_profile_trials ?? 0;
		if ((swarm > 0 || discarded > 0 || previews > 0 || profiles > 0) && info.n_trials_base != null) {
			const multiplier = swarm ? ` × ${swarm + 1} swarm` : '';
			const research = discarded ? ` + ${discarded} discovery` : '';
			const preview = previews ? ` + ${previews} preview trial${previews === 1 ? '' : 's'}` : '';
			const sizing = profiles ? ` + ${profiles} profile${profiles === 1 ? '' : 's'}` : '';
			const source = info.trials_source?.startsWith('default') ? 'default' : 'opt';
			return `${info.n_trials} trials · ${info.n_trials_base} ${source}${multiplier}${research}${preview}${sizing}`;
		}
		return `${info.n_trials} trials`;
	}

	function dsrTitle(info: DeflatedSharpeInfo): string {
		const swarm = info.swarm_cluster_attempts ?? 0;
		let base =
			'Backtest confidence adjusted for selection bias' +
			(info.n_trials == null ? '.' : ` across ${info.n_trials} trials.`);
		if ((info.discovery_trials ?? 0) > 1) {
			base += ` The initial screen compared ${info.discovery_trials} conditions. Each alternative to the chosen condition counts once.`;
		}
		if ((info.preview_trials ?? 0) > 0) {
			const unit = info.preview_trials === 1 ? 'trial' : 'trials';
			base += ` Earlier previews contributed ${info.preview_trials} ${unit}. Exact repeats count once. This estimates search effort and can include correlated results.`;
		}
		if ((info.execution_profile_trials ?? 0) > 0) {
			base += ' Each alternative sizing or stop profile tested before confirmation counts once. The reference profile is already included.';
		}
		if (swarm > 0) {
			return (
				base +
				` Swarm selection contributes ${info.n_trials_base ?? '?'} base trials x ` +
				`${swarm + 1} attempts in this idea-cluster (${swarm} sibling strategies already failed).`
			);
		}
		return base;
	}

	function pillTone(entry: GauntletTestEntry | null | undefined): string {
		const s = (entry?.status ?? 'not_started').toLowerCase();
		const v = (entry?.verdict ?? '').toUpperCase();
		if (isStale(entry) || ((s === 'succeeded' || s === 'passed') && (!v || entry?.error))) {
			return 'border-amber-900 bg-amber-500/10 text-amber-400';
		}
		if ((s === 'succeeded' || s === 'passed') && entry?.rescued_by_fold_pass_rate) {
			// Fold-rescued: passed the workflow on the fold floor, not on the raw
			// WFA verdict — amber so it reads differently from an outright pass.
			return 'border-amber-900 bg-amber-500/10 text-amber-400';
		}
		if (isPassed(entry)) {
			return 'border-emerald-900 bg-emerald-500/10 text-emerald-400';
		}
		if ((s === 'succeeded' || s === 'passed' || s === 'failed_gate') && v === 'FAIL') {
			return 'border-red-900 bg-red-500/10 text-red-400';
		}
		if (s === 'failed' || s === 'error' || s === 'failed_gate' || s === 'blocked_runtime' || s === 'blocked_data' || s === 'blocked_operator') {
			return 'border-red-900 bg-red-500/10 text-red-400';
		}
		if (s === 'running' || s === 'submitted' || s === 'queued' || s === 'pending') {
			return 'border-yellow-900 bg-yellow-500/10 text-yellow-400 animate-pulse';
		}
		return 'border-sc-line2 text-sc-ink2';
	}

	function pillLabel(entry: GauntletTestEntry | null | undefined): string {
		const s = (entry?.status ?? 'not_started').toLowerCase();
		const v = (entry?.verdict ?? '').toUpperCase();
		if ((s === 'succeeded' || s === 'passed') && (!v || entry?.error)) return 'RETRY';
		if (isPassed(entry) && entry?.rescued_by_fold_pass_rate) return 'PASS*';
		if ((s === 'succeeded' || s === 'passed') && v) return v;
		if (s === 'running' || s === 'submitted') return 'RUN';
		if (s === 'queued' || s === 'pending') return 'QUEUED';
		if (s === 'failed_gate') return 'FAIL';
		if (s === 'blocked_runtime' || s === 'blocked_data' || s === 'blocked_operator') return 'BLOCK';
		if (s === 'failed' || s === 'error') return 'ERR';
		if (s === 'skipped') return 'SKIP';
		if (s === 'cancelled') return 'CXL';
		if (s === 'not_started') return 'OFF';
		return s.toUpperCase().slice(0, 6);
	}

	function rescueTitle(key: GauntletTestKey, entry: GauntletTestEntry): string {
		const raw = (entry.verdict_raw ?? 'FAIL').toUpperCase();
		const r = entry.fold_pass_rate;
		const folds = typeof r === 'number' && r >= 0 && r <= 1 ? ` (${Math.round(r * 100)}% of periods had positive out-of-sample Sharpe)` : '';
		return `${TEST_LABELS[key]} returned ${raw}. The fold pass rate cleared the threshold for paper review${folds}. Probation still requires a full walk-forward pass.`;
	}

	function isCompleted(entry: GauntletTestEntry | null | undefined): boolean {
		const s = (entry?.status ?? '').toLowerCase();
		// All TERMINAL statuses count as completed (mirrors the backend's
		// STEP_TERMINAL_STATUSES) so blocked/skipped/cancelled steps aren't undercounted.
		return (
			s === 'succeeded' || s === 'passed' || s === 'failed_gate' || s === 'failed' || s === 'error' ||
			s === 'blocked_runtime' || s === 'blocked_data' || s === 'blocked_operator' ||
			s === 'skipped' || s === 'cancelled'
		);
	}

	function isPassed(entry: GauntletTestEntry | null | undefined): boolean {
		const s = (entry?.status ?? '').toLowerCase();
		const v = (entry?.verdict ?? '').toUpperCase();
		return (s === 'succeeded' || s === 'passed') && v === 'PASS' && !entry?.error && !isStale(entry);
	}

	function tileTone(key: GauntletTestKey): string {
		if (selectedTestKey === key) {
			return 'border-sc-line2 bg-sc-raise text-sc-ink';
		}
		return 'border-sc-line bg-sc-panel2 text-sc-ink2 hover:border-sc-ink4 hover:text-sc-ink2';
	}
</script>

<div
	data-testid="gauntlet-status-card"
	class="terminal-card space-y-3 p-3"
>
	<div class="flex items-center justify-between gap-3">
		<div class="flex items-center gap-2">
			<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink2">Gauntlet Status</span>
			{#if hasInFlight}
				<span class="border border-yellow-900 bg-yellow-500/10 px-1.5 py-px font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-yellow-400 animate-pulse">Running</span>
			{/if}
		</div>
		<button
			type="button"
			data-testid="gauntlet-status-refresh"
			on:click={() => void load()}
			disabled={loading || requestingReview}
			class="rounded-md border border-sc-line2 bg-sc-panel2 text-sc-ink transition hover:border-sc-ink4 px-2 py-0.5 text-[12px]"
		>
			{loading ? 'Loading...' : 'Refresh'}
		</button>
	</div>

	{#if error}
		<div class="border border-red-900 bg-red-500/5 px-2.5 py-2 text-[11px] text-red-400">
			{error}
		</div>
	{:else if !status && loading}
		<div class="py-2 text-center text-[11px] text-sc-ink3">Loading gauntlet status...</div>
	{:else if status && !status.ok}
		<div class="border border-yellow-900 bg-yellow-500/5 px-2.5 py-2 text-[11px] text-yellow-400">
			{status.error ?? 'Gauntlet status unavailable'}
		</div>
	{:else if status}
		<div class="flex flex-wrap items-center gap-3">
			<div
				data-testid="gauntlet-composite-score"
				class="border border-sc-line2 bg-sc-panel2 px-3 py-2 text-sc-ink2"
				title="Used to rank strategies. Promotion checks the share of required tests passed after all results are in."
			>
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-80">Weighted score</div>
				<div class="text-lg font-bold leading-tight">{formatScore(status.composite_robustness_score)}</div>
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-70">
					/ 100 · ranking only
				</div>
			</div>
			{#if status.deflated_sharpe?.dsr != null}
				{@const dsrInfo = status.deflated_sharpe}
				{@const confidence = backtestConfidence(dsrInfo.dsr ?? null, status.deflated_sharpe_policy)}
				<div
					data-testid="gauntlet-dsr"
					class={`border px-3 py-2 ${dsrTone(confidence.verdict)}`}
					title={dsrTitle(dsrInfo)}
				>
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-80">Deflated Sharpe</div>
					<div class="text-lg font-bold leading-tight">{confidence.display}</div>
					<div class="text-xs">{confidence.rule}</div>
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-70">{dsrTrialsLine(dsrInfo)}</div>
				</div>
			{/if}
			{#if status.cost_coverage?.coverage != null}
				{@const cc = status.cost_coverage}
				{@const ccVerdict = paperVerdict(cc)}
				<div
					data-testid="gauntlet-cost-coverage"
					class={`border px-3 py-2 ${
						ccVerdict === 'PASS'
							? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
							: ccVerdict === 'FAIL'
								? 'border-red-500/40 bg-red-500/10 text-red-300'
								: 'border-amber-500/40 bg-amber-500/10 text-amber-300'
					}`}
					title={`Gross average trade covers ${Number(cc.coverage).toFixed(2)}x the ${((cc.round_trip_cost ?? 0.0013) * 100).toFixed(2)}% reference cost (${cc.enforced !== false ? 'required at paper door' : 'advisory'}).`}
				>
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-80">Gross cost coverage</div>
					<div class="text-lg font-bold leading-tight">{Number(cc.coverage).toFixed(2)}×</div>
					<div class="text-xs">
						{#if cc.avg_trade_pct != null}
							{fmtFraction(cc.avg_trade_pct, 2)} net/trade
						{/if}
					</div>
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-70">
						≥ {(cc.min_coverage ?? 2.0).toFixed(1)}× · {cc.enforced !== false ? 'paper gate' : 'advisory'}
					</div>
				</div>
			{:else if status.cost_coverage}
				<div data-testid="gauntlet-cost-coverage" class="border border-amber-500/40 px-3 py-2 text-xs text-amber-300">
					<div class="font-medium">Gross cost coverage unavailable</div>
					{paperCheckDetail(status.cost_coverage)}
				</div>
			{/if}
			{#if status.portfolio_fit?.max_peer_corr != null}
				{@const pf = status.portfolio_fit}
				{@const pfVerdict = paperVerdict(pf)}
				<div
					data-testid="gauntlet-portfolio-fit"
					class={`border px-3 py-2 ${
						pfVerdict === 'PASS' || pfVerdict === 'REPLACE'
							? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
							: pfVerdict === 'FAIL'
								? 'border-red-500/40 bg-red-500/10 text-red-300'
								: 'border-amber-500/40 bg-amber-500/10 text-amber-300'
					}`}
					title={pf.detail ?? `Max daily return correlation ${Number(pf.max_peer_corr).toFixed(2)} vs ${pf.peer_id ?? 'active cohort'} (limit ${(pf.max_corr_limit ?? 0.6).toFixed(2)}).`}
				>
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-80">Portfolio fit</div>
					<div class="text-lg font-bold leading-tight">ρ {Number(pf.max_peer_corr).toFixed(2)}</div>
					<div class="text-xs">
						{#if pfVerdict === 'UNAVAILABLE'}
							{paperCheckDetail(pf)}
						{:else if pf.replacement_candidate}
							Replacement review for {pf.peer_id ?? 'peer'}
						{:else if pf.peer_id}
							vs {pf.peer_id} ({pf.peer_asset ?? ''})
						{:else}
							Distinct cohort
						{/if}
					</div>
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-70">
						{peerCoverage(pf)} ·
						&lt; {(pf.max_corr_limit ?? 0.6).toFixed(2)} · {pf.enforced !== false ? 'paper gate' : 'advisory'}
					</div>
				</div>
			{:else if status.portfolio_fit}
				<div data-testid="gauntlet-portfolio-fit" class="border border-sc-line px-3 py-2 text-xs text-sc-ink2">
					<div class="font-medium">Portfolio fit</div>
					{paperCheckDetail(status.portfolio_fit)}
				</div>
			{/if}
			{#if status.portfolio_fit?.side_expectancy?.bidirectional && status.portfolio_fit.side_expectancy.verdict}
				{@const se = status.portfolio_fit.side_expectancy}
				{@const seVerdict = paperVerdict(se)}
				<div
					data-testid="gauntlet-side-balance"
					class={`border px-3 py-2 ${
						seVerdict === 'PASS'
							? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
							: 'border-red-500/40 bg-red-500/10 text-red-300'
					}`}
					title={se.detail ?? 'Measured long and short trade performance.'}
				>
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-80">Side balance</div>
					<div class="text-lg font-bold leading-tight">{seVerdict === 'PASS' ? 'Pass' : seVerdict === 'FAIL' ? 'Losing side' : 'Unavailable'}</div>
					<div class="text-xs">
						L {se.long?.trades ?? '—'}t {fmtFraction(se.long?.return_pct)} · S {se.short?.trades ?? '—'}t {fmtFraction(se.short?.return_pct)}
					</div>
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] opacity-70">
						{se.enforced !== false ? 'paper gate' : 'advisory'}
					</div>
				</div>
			{:else if status.portfolio_fit?.side_expectancy}
				<div data-testid="gauntlet-side-balance" class="border border-sc-line px-3 py-2 text-xs text-sc-ink2">
					<div class="font-medium">Side balance</div>
					{paperCheckDetail(status.portfolio_fit.side_expectancy)}
				</div>
			{/if}
			<div class="flex flex-col gap-0.5 text-[11px]">
				<div class="text-sc-ink2">
					<span class="text-sc-ink font-medium">{displayTestsPassed}</span> / {status.tests_total} passed in Gauntlet
					<span class="text-sc-ink3">·</span>
					<span class="text-sc-ink font-medium">{displayTestsCompleted}</span> / {status.tests_total} completed
				</div>
				{#if status.required_tests.length}
					<div class="text-[10px] text-sc-ink3">
						Gauntlet requirements
						{#each status.required_tests as rt, i}
							{@const reqMissing = displayMissingRequired.includes(rt)}
							{@const paperOnly = !reqMissing && displayTests[rt]?.rescued_by_fold_pass_rate}
							<span
								class={reqMissing ? 'text-red-400' : paperOnly ? 'text-yellow-400' : 'text-emerald-400'}
								aria-label={`${TEST_LABELS[rt] ?? rt} ${reqMissing ? 'pending' : paperOnly ? 'paper review only' : 'passed'}`}
							>
								<span aria-hidden="true">{reqMissing ? '✗' : paperOnly ? '*' : '✓'}</span>
								{TEST_LABELS[rt] ?? rt}{i < status.required_tests.length - 1 ? ',' : ''}
							</span>
							{' '}
						{/each}
					</div>
				{/if}
			</div>
		</div>

		<div class="grid grid-cols-[repeat(auto-fit,minmax(8rem,1fr))] gap-1.5">
			{#each TEST_ORDER as key}
				{@const entry = displayTests[key] ?? null}
				<button
					type="button"
					data-testid={`gauntlet-test-${key}`}
					aria-pressed={selectedTestKey === key}
					on:click={() => dispatch('selectTest', { key })}
					class={`rounded-md border px-2 py-1.5 text-left transition-colors focus:outline-none focus:border-sc-ink3 ${tileTone(key)}`}
					title={isStale(entry)
						? `${staleReason(entry)} since this test ran. Re-run ${TEST_LABELS[key]} to verify it.`
						: entry?.rescued_by_fold_pass_rate
							? rescueTitle(key, entry)
							: entry?.error
								? `${TEST_LABELS[key]}: ${entry.error}`
								: TEST_LABELS[key]}
				>
					<div class="truncate font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-current opacity-70">{TEST_LABELS[key]}</div>
					<div class="mt-0.5 flex flex-wrap items-center gap-1">
						<span
							data-testid={`gauntlet-test-verdict-${key}`}
							class={`inline-block border px-1.5 py-px font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] ${pillTone(entry)}`}
						>
							{pillLabel(entry)}
						</span>
						{#if isStale(entry)}
							<span
								data-testid={`gauntlet-test-stale-${key}`}
								class="inline-block border border-yellow-900 bg-yellow-500/10 px-1.5 py-px font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-yellow-400"
							>
								Stale
							</span>
						{/if}
					</div>
				</button>
			{/each}
		</div>

		{#if displayTests.walk_forward?.rescued_by_fold_pass_rate && isPassed(displayTests.walk_forward)}
			<p class="text-[11px] text-yellow-400" data-testid="gauntlet-paper-only">
				PASS* · {rescueTitle('walk_forward', displayTests.walk_forward)}
			</p>
		{/if}

		{#if staleTests.length > 0}
			<div data-testid="gauntlet-stale-warning" class="border border-yellow-900 bg-yellow-500/5 px-2.5 py-2 text-[11px] text-yellow-400">
				{#each staleTests as key}
					<div>{staleReason(displayTests[key])} since {TEST_LABELS[key]} ran. Re-run this test to verify the current strategy.</div>
				{/each}
			</div>
		{/if}

		{#if displayMissingRequired.length > 0 && isGauntlet}
			<div class="border border-yellow-900 bg-yellow-500/5 px-2.5 py-2 text-[11px] text-yellow-400">
				Missing required: {displayMissingRequired.map((k) => TEST_LABELS[k] ?? k).join(', ')}
			</div>
		{/if}

		{#if approvalUnavailable}
			<div role="status" class="rounded-md border border-sc-line2 bg-sc-panel px-2.5 py-2 text-[12px] text-sc-ink2">
				Could not check paper approvals. Refresh before submitting a promotion.
			</div>
		{:else if pendingApprovalId != null}
			<div
				data-testid="gauntlet-approval-pending"
				class="rounded-md flex items-center justify-between gap-2 border border-sc-line2 bg-sc-panel px-2.5 py-2 text-[11px] text-sc-ink2"
			>
				<span>Operator approval pending (#{pendingApprovalId}) — promotion is queued for review.</span>
				<a
					href={`/agents?decision=${pendingApprovalId}#decisions`}
					class="rounded-md border border-sc-line2 bg-sc-panel2 text-sc-ink transition hover:border-sc-ink4 px-2 py-0.5 text-[10px]"
				>
					Review
				</a>
			</div>
		{:else if status.paper_review_retry && status.stage === 'gauntlet'}
			<div class="rounded-md flex flex-wrap items-center justify-between gap-2 border border-sc-line2 bg-sc-panel px-2.5 py-2 text-[12px] text-sc-ink2">
				<span>{status.promotion_reason}</span>
				<button
					type="button"
					disabled={loading || requestingReview || hasInFlight || staleTests.length > 0}
					on:click={retryHeldStep}
					class="rounded-md border border-sc-line2 bg-sc-panel2 text-sc-ink transition hover:border-sc-ink4 px-2 py-1 disabled:opacity-50"
				>
					{requestingReview ? 'Queueing review…' : 'Request new paper review'}
				</button>
			</div>
		{:else if status.operator_recovery && (status.stage === 'gauntlet' || status.stage === 'quick_screen')}
			<div data-testid="gauntlet-recovery" class="rounded-md flex flex-wrap items-center justify-between gap-2 border border-sc-line2 bg-sc-panel px-2.5 py-2 text-[12px] text-sc-ink2">
				<span>{status.operator_recovery.action === 'retry_gate'
					? 'The missing validation is available again. The gate will check the evidence and approvals.'
					: status.operator_recovery.message}</span>
				{#if status.operator_recovery.action}
					<button
						type="button"
						disabled={loading || requestingReview}
						on:click={retryHeldStep}
						class="rounded-md border border-sc-line2 bg-sc-panel2 text-sc-ink transition hover:border-sc-ink4 px-2 py-1 disabled:opacity-50"
					>
						{requestingReview ? 'Queueing…' : status.operator_recovery.action === 'restart_screen'
							? 'Restart with fresh history' : 'Recheck paper gate'}
					</button>
				{/if}
			</div>
		{:else if status.ready_for_paper && (status.stage ?? stage)?.toLowerCase() === 'gauntlet' && !hasInFlight && staleTests.length === 0}
			<div
				data-testid="gauntlet-ready-for-paper"
				class="flex items-center justify-between gap-2 border border-emerald-900 bg-emerald-500/5 px-2.5 py-2 text-[11px] text-emerald-400"
			>
				<span>Backend promotion gate passed — submit the stage change.</span>
				<button
					type="button"
					disabled={loading}
					on:click={() => status && dispatch('promote', { status })}
					class="rounded-md border border-emerald-900 bg-emerald-500/10 px-2 py-0.5 text-[12px] font-medium text-emerald-400 transition-colors hover:bg-emerald-500/20"
				>
					Promote
				</button>
			</div>
		{:else if isGauntlet && status.promotion_reason}
			<div data-testid="gauntlet-promotion-blocked" class="border border-yellow-900 bg-yellow-500/5 px-2.5 py-2 text-[11px] text-yellow-400">
				Paper promotion is waiting. {status.promotion_reason}
			</div>
		{/if}
	{/if}
</div>
