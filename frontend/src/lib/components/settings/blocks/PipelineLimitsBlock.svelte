<script lang="ts">
	import type { PipelineOccupancy } from '$lib/api/lifecycle';
	import { markField, originalValues, pendingValues, savingSettings } from '$lib/settings/dirty';
	import { readByPath } from '$lib/settings/values';

	let { settings }: { settings: Record<string, unknown> } = $props();
	let counts = $state<PipelineOccupancy | null>(null);
	let loading = $state(false);
	let error = $state(false);

	type Change = [path: string, rule: 'cap' | 'minimum' | 'maximum' | 'require', target: number | true];
	type Edit = { id: string; value: number | boolean };

	function current(path: string): unknown {
		const id = 'pipeline.' + path;
		return $pendingValues[id] ?? $originalValues[id] ?? readByPath(settings, path);
	}

	// A missing setting can indicate an older server. Never fill the gap
	// with an assumed limit. Only stage tighter values in the normal save bar.
	function edits(changes: Change[]): Edit[] | null {
		const out: Edit[] = [];
		for (const [path, rule, target] of changes) {
			const id = 'pipeline.' + path;
			const value = current(path);
			if (readByPath(settings, path) == null) return null;
			if (rule === 'require') {
				if (typeof value !== 'boolean') return null;
				if (!value) out.push({ id, value: true });
				continue;
			}
			if (typeof value !== 'number' || !Number.isFinite(value) || value < 0 || target === true) return null;
			const next = rule === 'minimum' ? Math.max(value, target)
				: rule === 'cap' && value === 0 ? target : Math.min(value, target);
			if (next !== value) out.push({ id, value: next });
		}
		return out;
	}

	const floorSection = $derived(current('paper_door.mode') === 'strict' ? 'gauntlet' : 'paper_door');
	const intake = $derived(edits([
		['paper_pool.auto_port_max', 'maximum', 1],
		[floorSection + '.min_trades', 'minimum', 30],
		[floorSection + '.min_oos_profit_factor', 'minimum', 1.1],
	]));
	const capacity = $derived(edits([
		['paper_pool.max_strategies', 'cap', 200],
		['paper_pool.max_per_market', 'cap', 15],
	]));
	const walkForwardRequired = $derived(readByPath(settings, 'probation.require_walk_forward') === true);
	const progression = $derived(edits([
		['probation.confirm_trades', 'minimum', 10],
		['probation.slow_confirm_trades', 'minimum', 5],
		['probation.slow_confirm_days', 'minimum', 30],
		['probation.min_cost_coverage', 'minimum', 2],
		['probation.require_cost_stress', 'require', true],
		['probation.require_param_jitter', 'require', true],
		['probation.require_monte_carlo', 'require', true],
		['probation.step_trades', 'minimum', 10],
		['probation.graduate_trades', 'minimum', Math.max(20, Number(current('probation.step_trades')))],
		['paper_trading.live_require_breadth', 'require', true],
		['robustness_thresholds.deflated_sharpe_gate_enabled', 'require', true],
	]));

	function stage(changes: Edit[] | null): void {
		for (const { id, value } of changes ?? []) markField(id, value);
	}

	function occupancy(name: string, count: number, path: string, changes: Edit[] | null): string {
		const proposed = changes?.find((change) => change.id === 'pipeline.' + path)?.value ?? current(path);
		if (readByPath(settings, path) == null || typeof proposed !== 'number' || !Number.isFinite(proposed) || proposed < 0) {
			return `${name} has ${count} strategies. Its limit is unavailable.`;
		}
		const cap = proposed;
		if (!cap) return `${name} has ${count} strategies with no overall limit.`;
		const needed = count - cap + 1;
		return `${name} has ${count} strategies. With a cap of ${cap}, ` + (needed > 0
			? `${needed} must leave before the next admission.`
			: `up to ${cap - count} more can fit.`);
	}

	async function review(): Promise<void> {
		loading = true;
		error = false;
		counts = null;
		try {
			const { getPipelineOccupancy } = await import('$lib/api/lifecycle');
			counts = await getPipelineOccupancy();
		} catch {
			error = true;
		} finally {
			loading = false;
		}
	}
</script>

{#if intake || capacity || progression}
	<section class="mb-3 space-y-3 rounded border border-sc-line p-3 text-xs leading-relaxed" aria-label="Review pipeline limits">
		<div class="flex flex-wrap items-center justify-between gap-2">
			<h3 class="text-sm font-medium text-sc-ink">Review paper capacity and promotion checks</h3>
			<button type="button" class="terminal-button" onclick={review} disabled={loading}>
				{loading ? 'Reading counts…' : 'Preview current counts'}
			</button>
		</div>
		<p class="text-sc-ink2">
			These suggestions preserve tighter settings. Review staged edits before saving.
			Existing strategies and open positions stay in place. Each button stages only its own changes.
		</p>
		<div aria-live="polite">
			{#if error}
				<p class="text-amber-300">Pool counts are unavailable. Retry to check the impact.</p>
			{:else if counts}
				{#if capacity}<p>{occupancy('Paper', counts.in_paper, 'paper_pool.max_strategies', capacity)} {counts.waiting} waiting.</p>{/if}
				{#if progression}
					{#if counts.shared_pool_active && counts.admission_count != null}
						<p>{occupancy('The live admission register', counts.admission_count, 'probation.max_strategies', progression)}</p>
					{:else}
						<p>{occupancy('Probation', counts.in_probation, 'probation.max_strategies', progression)}</p>
					{/if}
				{/if}
			{/if}
		</div>
		{#if intake}
			<div class="space-y-2 border-t border-sc-line pt-3">
				<h4 class="font-medium text-sc-ink">Gauntlet to paper</h4>
				<p class="text-sc-ink2">
					Require at least 30 backtest trades and a 1.10 out-of-sample profit factor. Limit automatic
					copies to one other market. Keep the number of available paper places unchanged.
				</p>
				<button type="button" class="terminal-button" disabled={!intake.length || $savingSettings} onclick={() => stage(intake)}>
					{intake.length ? 'Stage paper checks' : 'Paper checks met'}
				</button>
			</div>
		{/if}
		{#if capacity}
			<div class="space-y-2 border-t border-sc-line pt-3">
				<h4 class="font-medium text-sc-ink">Optional paper capacity</h4>
				<p class="text-sc-ink2">
					Up to 200 total and 15 per market. Leave the family limit unchanged. At capacity,
					new admissions wait in the Gauntlet. A long queue can pause new research.
				</p>
				<button type="button" class="terminal-button" disabled={!capacity.length || $savingSettings} onclick={() => stage(capacity)}>
					{capacity.length ? 'Stage paper limits' : 'Paper limits met'}
				</button>
			</div>
		{/if}
		{#if progression}
			<div class="space-y-2 border-t border-sc-line pt-3">
				<h4 class="font-medium text-sc-ink">Live admission checks</h4>
				<p class="text-sc-ink2">
					Shared Pool uses its paper policy and first live check. The following size ladder applies only to slot sizing. Require 10 matching paper trades,
					or 5 and 30 days for slow strategies. Require twice the trading costs in gross edge,
					Deflated Sharpe, cost stress, parameter jitter and Monte Carlo.
					Walk-forward must already pass before probation. The market-regime setting stays unchanged.
					Review the next size after 10 verified live trades and full size after 20 with evidence
					on other markets. Keep strategy counts, position sizes and automation switches unchanged.
					With netting, each open position uses its share of a slot. A strategy waiting for a signal uses none.
				</p>
				{#if walkForwardRequired}
					<button type="button" class="terminal-button" disabled={!progression.length || $savingSettings} onclick={() => stage(progression)}>
						{progression.length ? 'Stage progression limits' : 'Progression limits met'}
					</button>
				{:else}
					<p class="text-amber-300" role="status">
						The server has not confirmed the walk-forward requirement. Check the backend version and refresh Settings.
					</p>
				{/if}
			</div>
		{/if}
	</section>
{/if}
