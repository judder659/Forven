<script lang="ts">
	import { createEventDispatcher, onMount } from 'svelte';
	import {
		getPromotionReadiness,
		getPaperLiveReadiness,
		runTimeframeSweep,
		type PromotionReadiness,
		type ReadinessStep,
		type TimeframeSweepResult,
	} from '$lib/api/lifecycle';
	import { addToast } from '$lib/stores/processTracker';
	import type { QuickScreenEvidenceRow } from '$lib/utils/quickScreenReadiness';

	export let strategyId: string;
	export let stage: string = 'gauntlet';
	export let quickScreenRows: QuickScreenEvidenceRow[] = [];

	const dispatch = createEventDispatcher();

	let readiness: PromotionReadiness | null = null;
	let loading = true;
	let error: string | null = null;
	let actionRunning: string | null = null;
	let requestId = 0;
	type SweepNote = { message: string; tone: 'success' | 'info' | 'error' };
	let sweepNote: SweepNote | null = null;

	$: isPaperStage = stage === 'paper' || stage === 'paper_trading';
	$: isGauntletStage = stage === 'gauntlet';
	$: isQuickScreen = stage === 'quick_screen';
	$: isLiveGraduated = stage === 'live_graduated';
	$: hasChecklist = isQuickScreen || isGauntletStage || isPaperStage;

	const stageTitle: Record<string, string> = {
		quick_screen: 'Quick Screen → Gauntlet',
		gauntlet: 'Gauntlet → Paper Trading',
		paper: 'Paper Trading → Probation',
		paper_trading: 'Paper Trading → Probation',
		live_graduated: 'Live Graduated',
	};

	function sweepOutcome(result: TimeframeSweepResult): SweepNote {
		if (!result.ok) {
			return { message: result.error || 'Sweep declined. Refresh the strategy and retry.', tone: 'error' };
		}
		if (!Array.isArray(result.submitted) || !Array.isArray(result.skipped)) {
			return { message: 'Sweep results are incomplete. Refresh the strategy before retrying.', tone: 'error' };
		}
		const pending = new Set(result.pending ?? []);
		const measured = result.skipped.filter((tf) => !pending.has(tf));
		const errors = result.errors ?? [];
		let message = `${result.submitted.length} submitted, ${measured.length} already measured`;
		if (pending.size) message += `, ${pending.size} in progress`;
		if (errors.length) {
			const labels = errors.map((item) => item.timeframe).filter((tf) => /^\d{1,5}[mhdw]$/i.test(tf));
			const detail = labels.length ? ` (${labels.join(', ')})` : '';
			return {
				message: `${message}, ${errors.length} failed${detail}. Check timeframe settings and market history, then retry.`,
				tone: 'error',
			};
		}
		return { message, tone: pending.size ? 'info' : 'success' };
	}

	async function loadReadiness() {
		const active = ++requestId;
		if (!hasChecklist) {
			loading = false;
			return;
		}
		if (isQuickScreen) {
			readiness = null;
			error = null;
			loading = false;
			return;
		}
		loading = true;
		error = null;
		try {
			const paper = stage === 'paper' || stage === 'paper_trading';
			const report = paper
				? await getPaperLiveReadiness(strategyId)
				: await getPromotionReadiness(strategyId);
			if (active === requestId) readiness = report;
		} catch (err) {
			if (active === requestId) error = err instanceof Error ? err.message : 'Failed to load readiness';
		} finally {
			if (active === requestId) loading = false;
		}
	}

	onMount(loadReadiness);

	let readinessKey = `${strategyId}::${stage}`;
	let prevReadinessKey = readinessKey;
	$: readinessKey = `${strategyId}::${stage}`;
	$: if (readinessKey !== prevReadinessKey) {
		prevReadinessKey = readinessKey;
		readiness = null;
		sweepNote = null;
		actionRunning = null;
		loadReadiness();
	}

	const stepLabels: Record<string, string> = {
		stage: 'Lifecycle Stage',
		multi_tf_sweep: 'Multi-Timeframe Gauntlet Sweep',
		validation_artifacts: 'Validation Suite (WFA, MC, Jitter, Cost, Regime)',
		promotion_gate: 'Gauntlet -> Paper Promotion Gate',
		live_gate: 'Paper evidence for probation',
		paper_duration: 'Paper Trading Duration',
		paper_trades: 'Paper Trade Count',
		paper_return: 'Paper Return',
		paper_drawdown: 'Paper Drawdown',
		optimization: 'Parameter Optimization',
		params_applied: 'Optimized Params Applied',
		confirmation_backtest: 'Confirmation Gauntlet',
	};

	const compactStepLabels: Record<string, string> = {
		stage: 'Lifecycle Stage',
		multi_tf_sweep: 'Multi-Timeframe Sweep',
		validation_artifacts: 'Validation Suite',
		promotion_gate: 'Promotion Gate',
		live_gate: 'Paper evidence for probation',
		paper_duration: 'Paper Trading Duration',
		paper_trades: 'Paper Trade Count',
		paper_return: 'Paper Return',
		paper_drawdown: 'Paper Drawdown',
		optimization: 'Parameter Optimization',
		params_applied: 'Optimized Params Applied',
		confirmation_backtest: 'Confirmation Gauntlet',
	};

	const actionLabels: Record<string, string> = {
		run_timeframe_sweep: 'Run timeframe sweep',
		run_optimization: 'Run Optimization',
		apply_best_params: 'Apply Best Params',
		run_confirmation_backtest: 'Run the Gauntlet',
		run_validation_suite: 'Run Validation',
		re_run_validation_suite: 'Re-run Validation',
	};

	// Numeric progress payload the paper checks attach (current/threshold/direction).
	// Older backends return no extra — the row degrades to detail text only.
	type ProgressExtra = { current: number; threshold: number; direction: string; unit?: string };

	function progressExtra(step: ReadinessStep): ProgressExtra | null {
		const extra = step.extra;
		if (!extra || typeof extra !== 'object' || Array.isArray(extra)) return null;
		const record = extra as Record<string, unknown>;
		const current = Number(record.current);
		const threshold = Number(record.threshold);
		const direction = String(record.direction ?? '').trim();
		if (!Number.isFinite(current) || !Number.isFinite(threshold) || !direction) return null;
		return {
			current,
			threshold,
			direction,
			unit: typeof record.unit === 'string' ? record.unit : undefined,
		};
	}

	function progressPct(info: ProgressExtra): number {
		if (info.threshold <= 0) return info.current > 0 ? 100 : 0;
		return Math.max(0, Math.min(100, (info.current / info.threshold) * 100));
	}

	function progressTone(info: ProgressExtra, status: string): string {
		if (info.direction === 'lt' || info.direction === 'lte') {
			// The bar shows usage of a LIMIT (e.g. drawdown): filling up is bad.
			const usage = progressPct(info);
			if (usage >= 100) return 'bg-red-500';
			if (usage >= 75) return 'bg-yellow-400';
			return 'bg-emerald-500';
		}
		return status === 'passed' ? 'bg-emerald-500' : 'bg-sc-ink';
	}

	function progressValueLabel(info: ProgressExtra): string {
		const unit = info.unit === '%' ? '%' : info.unit ? ` ${info.unit}` : '';
		return `${info.current}${unit}`;
	}

	function progressTargetLabel(info: ProgressExtra): string {
		const unit = info.unit === '%' ? '%' : info.unit ? ` ${info.unit}` : '';
		const word = info.direction === 'lt' || info.direction === 'lte' ? 'limit' : 'target';
		return `${word} ${info.threshold}${unit}`;
	}

	function statusLabel(status: string): string {
		switch (status) {
			case 'passed':
				return 'Passed';
			case 'warning':
				return 'Warning';
			case 'skipped':
				return 'Skipped';
			default:
				return 'Blocked';
		}
	}

	function statusTone(status: string): string {
		switch (status) {
			case 'passed':
				return 'border-emerald-800/40 bg-emerald-950/15';
			case 'warning':
				return 'border-yellow-800/40 bg-yellow-950/15';
			case 'skipped':
				return 'border-sc-line bg-sc-raise';
			default:
				return 'border-red-800/40 bg-red-950/15';
		}
	}

	function statusBadgeClass(status: string): string {
		switch (status) {
			case 'passed':
				return 'border border-emerald-700/50 bg-emerald-950/40 text-emerald-300';
			case 'warning':
				return 'border border-yellow-700/50 bg-yellow-950/40 text-yellow-200';
			case 'skipped':
				return 'border border-sc-line2 bg-sc-raise text-sc-ink2';
			default:
				return 'border border-red-700/50 bg-red-950/40 text-red-200';
		}
	}

	async function handleAction(step: ReadinessStep) {
		if (!step.actionable || actionRunning) return;
		const activeKey = readinessKey;
		actionRunning = step.actionable;

		try {
			switch (step.actionable) {
				case 'run_timeframe_sweep': {
					sweepNote = null;
					const result = await runTimeframeSweep(strategyId);
					if (activeKey !== readinessKey) return;
					sweepNote = sweepOutcome(result);
					addToast(sweepNote.message, sweepNote.tone);
					break;
				}
				case 'run_optimization':
				case 'run_confirmation_backtest':
				case 'run_validation_suite':
				case 're_run_validation_suite':
				case 'apply_best_params':
					dispatch('action', { action: step.actionable, strategyId });
					break;
			}
		} catch (err) {
			if (activeKey !== readinessKey) return;
			if (step.actionable === 'run_timeframe_sweep') {
				sweepNote = { message: 'Sweep unavailable. Check the connection, then retry.', tone: 'error' };
				addToast(sweepNote.message, sweepNote.tone);
			} else {
				addToast(err instanceof Error ? err.message : 'Action failed', 'error');
			}
		} finally {
			if (activeKey === readinessKey) {
				actionRunning = null;
				await loadReadiness();
			}
		}
	}
</script>

<div class="min-w-0 space-y-2 rounded-md border border-sc-line bg-sc-panel p-2.5">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<h3 class="text-[13px] font-semibold text-sc-ink2">
			{stageTitle[stage] || 'Promotion Requirements'}
		</h3>
		{#if hasChecklist && !isQuickScreen}
			<button
				on:click={loadReadiness}
				disabled={loading || Boolean(actionRunning)}
				class="text-[12px] text-sc-ink3 transition-colors hover:text-sc-ink"
			>
				{loading ? 'Loading...' : 'Refresh'}
			</button>
		{/if}
	</div>

	{#if sweepNote}
		<div
			data-testid="sweep-outcome"
			role={sweepNote.tone === 'error' ? 'alert' : 'status'}
			class="min-w-0 break-words rounded-md border border-sc-line px-2 py-1.5 text-xs leading-relaxed {sweepNote.tone === 'error' ? 'text-red-400' : 'text-sc-ink2'}"
		>
			{sweepNote.message}
		</div>
	{/if}

	{#if isQuickScreen}
		<div class="space-y-1.5">
			{#each quickScreenRows as step}
				<div
					data-testid={`readiness-row-qs-${step.key}`}
					class={`border px-2.5 py-2 ${statusTone(step.status)}`}
				>
					<div class="flex items-start justify-between gap-3">
						<div class="min-w-0 flex-1 space-y-1">
							<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink">
								{step.label}
							</div>
							<div
								data-testid={`readiness-detail-qs-${step.key}`}
								class="break-words text-xs leading-relaxed text-sc-ink2"
							>
								{step.detail}
							</div>
						</div>
						<span
							data-testid={`readiness-status-qs-${step.key}`}
							class={`shrink-0 px-2 py-0.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] ${statusBadgeClass(step.status)}`}
						>
							{statusLabel(step.status)}
						</span>
					</div>
				</div>
			{/each}
		</div>
	{:else if isLiveGraduated}
		<div class="space-y-1.5 text-xs leading-relaxed text-sc-ink2">
			<p>Review current exposure and order status on <a class="underline" href="/live-trades">Live Trades</a>.</p>
			<p>Open <a class="underline" href="/risk">Risk</a> to check the active position limits and drawdown controls.</p>
		</div>
	{:else if error}
		<div class="border border-red-900 bg-red-500/5 px-2 py-1.5 text-xs text-red-400">
			{error}
		</div>
	{:else if readiness}
		<div
			class="flex items-center gap-2 px-2 py-1.5 text-xs {readiness.ready ? 'border border-emerald-800/30 bg-emerald-950/20' : 'border border-red-800/30 bg-red-950/20'}"
		>
			<span class="font-bold {readiness.ready ? 'text-emerald-400' : 'text-red-400'}">
				{readiness.ready ? '+' : 'x'}
			</span>
			<span class="font-medium {readiness.ready ? 'text-emerald-300' : 'text-red-300'}">
				{readiness.ready
					? isPaperStage ? 'Paper evidence checks passed' : 'Ready for promotion'
					: 'Complete the checks below to continue.'}
			</span>
		</div>

		{#if isPaperStage}
			<p class="text-xs leading-relaxed text-sc-ink2">
				Review <a href="#probation" class="underline">probation eligibility and size limits</a> before confirming any live trading.
			</p>
		{/if}

		<div class="space-y-1.5">
			{#each readiness.steps as step}
				{@const progress = progressExtra(step)}
				<div
					data-testid={`readiness-row-${step.name}`}
					class={`border px-2.5 py-2 ${statusTone(step.status)}`}
				>
					<div class="flex flex-wrap items-start justify-between gap-2">
						<div class="min-w-0 flex-1 basis-48 space-y-1">
							<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink">
								{compactStepLabels[step.name] || stepLabels[step.name] || step.name}
							</div>
							<div
								data-testid={`readiness-detail-${step.name}`}
								class="break-words text-xs leading-relaxed text-sc-ink2"
							>
								{step.detail}
							</div>
							{#if progress}
								<div data-testid={`readiness-progress-${step.name}`}>
									<div class="h-1.5 w-full bg-sc-raise">
										<div
											class={`h-1.5 transition-all ${progressTone(progress, step.status)}`}
											style={`width: ${progressPct(progress)}%`}
										></div>
									</div>
									<div class="mt-0.5 flex justify-between text-[10px] text-sc-ink3">
										<span>{progressValueLabel(progress)}</span>
										<span>{progressTargetLabel(progress)}</span>
									</div>
								</div>
							{/if}
						</div>

						<div class="flex min-w-0 flex-wrap items-center gap-2">
							<span
								data-testid={`readiness-status-${step.name}`}
								class={`px-2 py-0.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] ${statusBadgeClass(step.status)}`}
							>
								{statusLabel(step.status)}
							</span>

							{#if step.actionable && step.status !== 'passed'}
								<button
									data-testid={`readiness-action-${step.name}`}
									on:click={() => handleAction(step)}
									disabled={Boolean(actionRunning)}
									class="max-w-full break-words rounded-md border border-sc-line2 bg-sc-raise px-2 py-1.5 text-[12px] font-medium text-sc-ink transition-colors hover:border-sc-ink4 disabled:cursor-not-allowed disabled:opacity-50"
								>
									{actionRunning === step.actionable
										? 'Running...'
										: actionLabels[step.actionable] || step.actionable}
								</button>
							{/if}
						</div>
					</div>
				</div>
			{/each}
		</div>
	{:else if loading}
		<div class="py-2 text-center text-xs text-sc-ink3">Loading readiness checks...</div>
	{/if}
</div>
