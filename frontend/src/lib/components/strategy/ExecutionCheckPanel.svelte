<script lang="ts">
	/**
	 * Why a paper or live strategy's new entries are refused, and the fixes that
	 * apply: accept a backtest of the current settings as the live baseline, or
	 * restore the validated settings. Paper points to the gauntlet. Renders nothing
	 * while the strategy can trade (unless showOk).
	 */
	import { createEventDispatcher } from 'svelte';
	import {
		acceptExecutionBacktest,
		getExecutionCheck,
		restoreValidatedParams,
		type ExecutionCheck,
		type ExecutionCandidate,
	} from '$lib/api/executionCheck';
	import { explainCheck, formatSetting, isLiveStage } from '$lib/utils/executionCheck';
	import EngineReviewLink from '$lib/components/lifecycle/EngineReviewLink.svelte';

	export let strategyId: string;
	/** Refetch whenever this changes (e.g. the stored params after a save). */
	export let refreshKey: unknown = null;
	/** Where to run a backtest or the gauntlet, when that is the next step. */
	export let forgeHref: string | null = null;
	export let showOk = false;

	const dispatch = createEventDispatcher<{ changed: ExecutionCheck }>();

	let check: ExecutionCheck | null = null;
	let loadError = '';
	let actionError = '';
	let busy = false;
	let step: 'idle' | 'restore' | 'accept' = 'idle';
	let reason = '';
	let selectedResultId = '';
	let sequence = 0;
	let loading = false;
	let confirmed = false;
	let actionSequence = 0;
	let loadedFor = '';

	$: void load(strategyId, refreshKey);

	function resetReview(): void {
		step = 'idle';
		reason = '';
		selectedResultId = '';
		confirmed = false;
		actionError = '';
	}

	async function load(id: string, _key: unknown): Promise<void> {
		const mine = ++sequence;
		if (id !== loadedFor) {
			loadedFor = id;
			actionSequence++;
			busy = false;
			check = null;
			loadError = '';
			resetReview();
		}
		loading = Boolean(id);
		if (!id) return;
		try {
			const next = await getExecutionCheck(id);
			if (mine !== sequence) return;
			if (next.strategy_id !== id) throw new Error('The response belongs to a different strategy.');
			if (JSON.stringify(next) !== JSON.stringify(check)) resetReview();
			check = next;
			loadError = '';
		} catch (error) {
			if (mine !== sequence) return;
			check = null;
			resetReview();
			loadError = error instanceof Error ? error.message : 'The execution check could not be loaded.';
		} finally {
			if (mine === sequence) loading = false;
		}
	}

	function begin(next: 'restore' | 'accept'): void {
		if (busy || loading || check?.strategy_id !== strategyId) return;
		resetReview();
		step = next;
		reason = next === 'restore' ? 'Undo a settings change' : 'Accept the new settings for live trading';
	}

	async function run(): Promise<void> {
		if (!check || check.strategy_id !== strategyId || !ready || step === 'idle') return;
		const id = strategyId;
		const mine = ++actionSequence;
		const review = selected?.review_id;
		const restore = check.restore_review_id;
		const message = reason.trim();
		const current = sequence;
		busy = true;
		actionError = '';
		try {
			// Older servers have no review ID. Never downgrade a versioned review.
			const next = step === 'restore'
				? await (restore ? restoreValidatedParams(id, message, restore) : restoreValidatedParams(id, message))
				: await (review ? acceptExecutionBacktest(id, selectedResultId, message, review) : acceptExecutionBacktest(id, selectedResultId, message));
			if (mine !== actionSequence || id !== strategyId) return;
			if (next.strategy_id !== id) throw new Error('The response belongs to a different strategy. Reload the check.');
			if (current !== sequence) {
				await load(id, refreshKey);
				if (mine !== actionSequence || id !== strategyId || !check) return;
			} else {
				check = next;
			}
			resetReview();
			dispatch('changed', check);
		} catch (error) {
			if (mine !== actionSequence || id !== strategyId) return;
			confirmed = false;
			actionError = error instanceof Error ? error.message : 'The request failed. Refresh the check before trying again.';
		} finally {
			if (mine === actionSequence) busy = false;
		}
	}

	const pct = (value: number | null, digits = 3) => (value == null || !Number.isFinite(value) ? '—' : `${Number((value * 100).toFixed(digits))}%`);
	const day = (value: string | null | undefined) => value?.slice(0, 10) || '—';
	const timeUTC = (value: string) => {
		const t = new Date(value);
		return Number.isFinite(t.getTime()) ? t.toISOString().slice(0, 16).replace('T', ' ') + ' UTC' : 'Time unavailable';
	};
	const validReview = (id?: string | null) => Boolean(id && /^[0-9a-f]{64}$/.test(id));
	function funding(c: ExecutionCandidate): string {
		if (!c.include_funding) return 'Excluded';
		if (!c.funding_complete) return 'Unverified';
		return c.funding_coverage_pct == null ? 'Complete' : `${c.funding_coverage_pct}% covered`;
	}
	function tradeMode(value?: string | null): string {
		return ({ long_only: 'Long only', short_only: 'Short only', both: 'Long and short' } as Record<string, string>)[value ?? ''] ?? value ?? '—';
	}

	$: live = isLiveStage(check?.stage);
	$: blocked = Boolean(check?.executing && check.executable === false);
	$: explanation = check && blocked ? explainCheck(check) : null;
	$: replay = !live && check?.paper_revalidation?.strategy_id === strategyId ? check.paper_revalidation : null;
	$: versioned = check?.engine_version != null || check?.kind === 'engine_changed';
	$: candidates = (check?.candidates ?? []).filter((c) => !versioned || (
		validReview(c.review_id) && c.engine_version != null && c.engine_version === check?.engine_version &&
		(!c.include_funding || c.funding_complete === true)
	));
	$: selected = candidates.find((c) => c.result_id === selectedResultId);
	$: canAccept = Boolean(live && check?.actions.accept_backtest && !check.pool_review && !check.candidate_block && candidates.length);
	$: canRestore = Boolean(check?.actions.restore && !check.restore_block && (!versioned || validReview(check.restore_review_id)));
	$: needsForge = Boolean(check && blocked && !check.pool_review && !canAccept && (live ? check.kind !== 'unavailable' : check.actions.gauntlet && !replay && check.kind !== 'engine_changed'));
	$: validatedLeverage = check?.accepted?.leverage ?? null;
	$: requiresConfirmation = versioned || Boolean(step === 'restore' ? check?.restore_review_id : selected?.review_id);
	$: ready = !busy && !loading && !loadError && Boolean(reason.trim()) && (!requiresConfirmation || confirmed) &&
		(step === 'restore' ? canRestore : step === 'accept' && canAccept && Boolean(selected));
</script>

{#if loadError && !check}
	<div class="flex flex-wrap items-center gap-2 text-[12px] text-sc-ink2" role="alert" data-testid="execution-check-error">
		<span>Execution check unavailable. {loadError}</span>
		<button type="button" class="underline" disabled={loading} on:click={() => load(strategyId, refreshKey)}>Retry check</button>
	</div>
{:else if loading && !check}
	<p class="text-[12px] text-sc-ink3" role="status">Checking execution settings…</p>
{:else if check && blocked && explanation}
	<section class="grid min-w-0 grid-cols-1 gap-2.5 break-words rounded-md border border-[#e7b24a]/40 bg-[#e7b24a]/[0.06] p-3" aria-label="Execution check" data-testid="execution-check">
		<div class="grid gap-0.5">
			<div class="flex flex-wrap items-center justify-between gap-1 text-[12px]">
				<span class="font-plex-cond font-semibold uppercase tracking-[0.08em] text-sc-ink2">Execution check · {strategyId}</span>
				<button class="text-sc-ink2 underline hover:text-sc-ink" type="button" disabled={loading || busy} on:click={() => load(strategyId, refreshKey)}>{loading ? 'Checking…' : 'Refresh check'}</button>
			</div>
			<h3 class="text-[13.5px] font-semibold text-sc-ink">{explanation.title}</h3>
			{#if check.engine_version != null && check.accepted?.engine_version != null && check.engine_version !== check.accepted.engine_version}
				<p class="text-[12px] text-sc-ink2">Validated on engine {check.accepted.engine_version} · current engine {check.engine_version}</p>
			{/if}
			{#if replay && replay.status !== 'passed'}
				<p class="text-[12px] text-sc-ink2" data-testid="execution-recheck-status">
					Paper recheck · {{ queued: 'Queued', running: 'Running', retry: 'Waiting to retry', held: 'Needs review' }[replay.status]}
					{#if !replay.automatic_paused && replay.next_attempt_at} · Next attempt {timeUTC(replay.next_attempt_at)}{/if}
				</p>
			{/if}
			<p class="text-[12.5px] leading-relaxed text-sc-ink2">{explanation.body}</p>
		</div>

		{#if check.changes.length}
			<div class="overflow-x-auto">
				<table class="w-full border-collapse text-[12px]" data-testid="execution-check-changes">
					<thead>
						<tr class="font-plex-cond text-[11px] uppercase tracking-[0.06em] text-sc-ink3">
							<th class="py-1 pr-3 text-left font-medium">Setting</th>
							<th class="py-1 pr-3 text-right font-medium">Validated</th>
							<th class="py-1 text-right font-medium">Now</th>
						</tr>
					</thead>
					<tbody class="font-plex-mono tabular-nums">
						{#each check.changes as change (change.key)}
							<tr class="border-t border-sc-line">
								<td class="py-1 pr-3 text-left font-sans text-sc-ink2">{change.key}</td>
								<td class="py-1 pr-3 text-right text-sc-ink3">{formatSetting(change.validated)}</td>
								<td class="py-1 text-right text-sc-ink">{formatSetting(change.current)}</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{/if}

		{#if check.candidate_block}<p class="text-[12px] text-sc-ink2">{check.candidate_block}</p>{/if}
		{#if check.pool_review}<EngineReviewLink />{/if}
		{#if check.restore_block}<p class="text-[12px] text-sc-ink2">{check.restore_block}</p>{/if}
		{#if explanation.fix && !check.candidate_block && !check.restore_block}
			<p class="text-[12px] text-sc-ink2">{explanation.fix}</p>
		{/if}
		{#if replay && replay.status !== 'passed'}
			<a href="/pipeline#paper-rechecks" class="w-fit text-[12px] text-sc-accent underline">View the revalidation queue</a>
		{/if}

		{#if step === 'idle'}
			<div class="flex flex-wrap gap-2">
				{#if canAccept}
					<button type="button" class="rounded-md border border-sc-line2 bg-sc-panel2 px-3 py-1.5 text-[12.5px] font-medium text-sc-ink hover:border-sc-ink4" disabled={loading || busy} on:click={() => begin('accept')} data-testid="execution-check-accept">Accept a backtest as the live baseline</button>
				{/if}
				{#if canRestore}
					<button type="button" class="rounded-md border border-sc-line2 bg-sc-panel2 px-3 py-1.5 text-[12.5px] font-medium text-sc-ink hover:border-sc-ink4" disabled={loading || busy} on:click={() => begin('restore')} data-testid="execution-check-restore">Restore validated settings</button>
				{/if}
				{#if needsForge && forgeHref}
					<a class="rounded-md border border-sc-line2 px-3 py-1.5 text-[12.5px] text-sc-ink2 no-underline hover:text-sc-ink" href={forgeHref}>{check.actions.gauntlet ? 'Open the Forge to move it back to Gauntlet' : 'Open the Forge to run a backtest'}</a>
				{/if}
			</div>
		{:else if step === 'restore'}
			<div class="grid gap-2 rounded-md border border-sc-line bg-sc-panel p-2.5" data-testid="execution-check-restore-confirm">
				<p class="text-[12.5px] text-sc-ink2">
					Put back the exact settings it was validated with{check.changes.length ? `, undoing ${check.changes.length} change${check.changes.length === 1 ? '' : 's'}` : ''}. If the remaining checks pass, new entries can resume at the validated settings{validatedLeverage !== null ? `, including ${validatedLeverage}× leverage` : ''}.
				</p>
				<label class="grid gap-1 text-[12px] text-sc-ink3">Reason (recorded)
					<input class="rounded border border-sc-line2 bg-sc-panel2 px-2 py-1 text-[12.5px] text-sc-ink focus:border-sc-ink3 focus:outline-none" bind:value={reason} maxlength="500" disabled={busy || loading} />
				</label>
				{#if requiresConfirmation}
					<label class="flex items-start gap-2 text-[12px] text-sc-ink">
						<input type="checkbox" class="mt-0.5" bind:checked={confirmed} disabled={busy || loading} />
						<span>I reviewed {strategyId} and understand this can resume {live ? 'live orders' : 'paper entries'}.</span>
					</label>
				{/if}
				<div class="flex flex-wrap gap-2">
					<button type="button" class="rounded-md border border-sc-ink4 bg-sc-raise px-3 py-1.5 text-[12.5px] font-medium text-sc-ink disabled:opacity-50" disabled={!ready} on:click={run}>{busy ? 'Restoring…' : 'Restore'}</button>
					<button type="button" class="rounded-md border border-sc-line2 px-3 py-1.5 text-[12.5px] text-sc-ink2" disabled={busy} on:click={resetReview}>Cancel</button>
				</div>
			</div>
		{:else}
			<div class="grid gap-2 rounded-md border border-sc-line bg-sc-panel p-2.5" data-testid="execution-check-accept-confirm">
				<p class="text-[12.5px] text-sc-ink2">
					Choose the report for {strategyId}. Accepting it can resume real orders at these settings when all other checks pass. Forven records your reason and does not re-run the research gates.
				</p>
				<div class="grid gap-1" role="radiogroup" aria-label="Backtests of the current settings">
					{#each candidates as candidate (candidate.result_id)}
						<label class={`grid cursor-pointer grid-cols-[16px_minmax(0,1fr)] items-start gap-2 rounded border px-2 py-1.5 text-[12px] ${selectedResultId === candidate.result_id ? 'border-sc-ink4 bg-sc-panel2' : 'border-sc-line'}`}>
							<input type="radio" class="mt-0.5" name={`candidate-${strategyId}`} value={candidate.result_id} bind:group={selectedResultId} disabled={busy || loading} on:change={() => (confirmed = false)} />
							<span class="grid min-w-0 gap-1 text-sc-ink2">
								<span class="break-all font-plex-mono text-sc-ink">{candidate.result_id}</span>
								<span class="text-sc-ink3">Run {day(candidate.created_at)} · Data {day(candidate.start_date)} → {day(candidate.end_date)}</span>
								{#if candidate.evaluation_start && candidate.evaluation_end}
									<span class="font-medium text-sc-ink">
										{candidate.scored_window === 'split' ? 'Held-out' : candidate.scored_window === 'whole' ? 'Full evaluated' : 'Evaluated'} period
										{day(candidate.evaluation_start)} → {day(candidate.evaluation_end)}
									</span>
								{:else if versioned}
									<span>Scored dates unavailable</span>
								{/if}
								<span class="tabular-nums">{candidate.trades} trades · Return {pct(candidate.total_return_pct)} · Max drawdown {pct(candidate.max_drawdown_pct)} · Win rate {pct(candidate.win_rate, 1)}</span>
								{#if candidate.engine_version != null}
									<span class="tabular-nums">Engine {candidate.engine_version} · {tradeMode(candidate.trade_mode)} · {candidate.leverage ?? '—'}× leverage · Starting capital {candidate.initial_capital?.toLocaleString('en-US') ?? '—'}</span>
									<span class="tabular-nums">Fee {candidate.fee_bps ?? '—'} bps · Slippage {candidate.slippage_bps ?? '—'} bps · Funding {funding(candidate)}</span>
								{:else if candidate.leverage != null}
									<span>{candidate.leverage}× leverage</span>
								{/if}
							</span>
						</label>
					{/each}
				</div>
				<label class="grid gap-1 text-[12px] text-sc-ink3">Reason (recorded)
					<input class="rounded border border-sc-line2 bg-sc-panel2 px-2 py-1 text-[12.5px] text-sc-ink focus:border-sc-ink3 focus:outline-none" bind:value={reason} maxlength="500" disabled={busy || loading} />
				</label>
				{#if requiresConfirmation}
					<label class="flex items-start gap-2 text-[12px] text-sc-ink">
						<input type="checkbox" class="mt-0.5" bind:checked={confirmed} disabled={busy || loading || !selected} />
						<span>I reviewed {strategyId} and understand this can resume {live ? 'live orders' : 'paper entries'}.</span>
					</label>
				{/if}
				<div class="flex flex-wrap gap-2">
					<button type="button" class="rounded-md border border-sc-ink4 bg-sc-raise px-3 py-1.5 text-[12.5px] font-medium text-sc-ink disabled:opacity-50" disabled={!ready} on:click={run}>{busy ? 'Accepting…' : 'Accept as live baseline'}</button>
					<button type="button" class="rounded-md border border-sc-line2 px-3 py-1.5 text-[12.5px] text-sc-ink2" disabled={busy} on:click={resetReview}>Cancel</button>
				</div>
			</div>
		{/if}

		{#if actionError}<p class="text-[12px] text-[#f3a39d]" role="alert">{actionError}</p>{/if}
		{#if check.reason && check.reason !== explanation.body}<p class="font-plex-mono text-[11px] text-sc-ink4" title="The check's own words">{check.reason}</p>{/if}
	</section>
{:else if check && showOk && check.executing && check.executable}
	<p class="text-[12px] text-sc-ink3" data-testid="execution-check-ok">Execution check: trading at its validated settings{check.accepted?.result_id ? ` (evidence ${check.accepted.result_id})` : ''}.</p>
{/if}
