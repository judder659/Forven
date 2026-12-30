<script lang="ts">
	import { portfolioError, runRehearsal, type RecoveryStage, type Rehearsal } from '$lib/api/portfolio';
	import { label, usd, viewLink, width } from './display';

	const stages: Record<RecoveryStage, [string, string]> = {
		claimed: ['Order reserved', 'The full amount counts before submission.'],
		partial: ['Partial fill', 'Only the filled portion moves to open risk.'],
		rollback: ['Policy rolled back', 'New entries stop. The pending amount stays held.'],
		recovered: ['Session recovered', 'The repeated fill adds no risk.'],
		cancelled: ['Cancellation confirmed', 'Only the unfilled balance is released.'],
		protected_exit: ['Stop filled', 'The confirmed exit releases the remaining risk.']
	};
	let report: Rehearsal | null = null;
	let running = false;
	let error = '';

	async function run() {
		if (running) return;
		running = true;
		error = '';
		report = null;
		try {
			const result = await runRehearsal();
			if (result.schema_version !== 1 || result.provenance !== 'synthetic' || result.activation_allowed !== false
				|| !result.replay?.outcomes?.some(item => item.arm === 'strict')
				|| !result.replay.outcomes.some(item => item.arm === 'constrained')
				|| result.recovery.duplicate_counted || !result.target.fresh_approval_required
				|| result.recovery.steps.map(step => step.stage).join() !== Object.keys(stages).join()) {
				throw new Error('Invalid rehearsal');
			}
			report = result;
		} catch (err) {
			error = portfolioError(err);
		} finally {
			running = false;
		}
	}
</script>

<section aria-label="Recovery rehearsal" class="grid min-w-0 gap-4 p-3 sm:p-4">
	<div class="flex flex-wrap items-center justify-between gap-3">
		<div class="max-w-2xl">
			<h3 class="mb-1 text-[15px] font-semibold text-sc-ink">Where does the risk go after a partial fill?</h3>
			<p>Follow a synthetic order through a rollback and restart. This runs in memory with a simulated venue. Your account and settings stay unchanged.</p>
		</div>
		<button class="min-h-11 rounded border border-sc-line2 bg-sc-panel2 px-3 font-medium text-sc-ink hover:bg-sc-hover disabled:opacity-60"
			on:click={run} disabled={running}>{running ? 'Running…' : report ? 'Run again' : 'Run recovery rehearsal'}</button>
	</div>
	{#if error}<p role="alert" class="text-amber-300">{error}</p>{/if}
	{#if report}
		{@const recovery = report.recovery}
		{@const target = report.target}
		<div class="min-w-0 rounded-md border border-sc-line">
			<div class="flex flex-wrap items-center justify-between gap-2 border-b border-sc-line bg-sc-panel2 p-3">
				<div>
					<p role="status" class="font-semibold text-sc-ink">Simulation passed · {recovery.fill} of {recovery.quantity} units filled</p>
					<p class="mt-0.5">{usd(recovery.risk_per_unit_usd)} risk per unit · {usd(recovery.limit_usd)} risk limit</p>
				</div>
				<div class="flex flex-wrap items-center gap-3">
					<span><i aria-hidden="true" class="mr-1 inline-block h-2 w-2 rounded-sm bg-sc-accent"></i>Open</span>
					<span><i aria-hidden="true" class="mr-1 inline-block h-2 w-2 rounded-sm bg-amber-400"></i>Reserved</span>
				</div>
			</div>
			<ol class="divide-y divide-sc-line">
				{#each recovery.steps as step, index}
					<li class="grid gap-2 p-3 md:grid-cols-[minmax(14rem,1.3fr)_minmax(11rem,1fr)_minmax(11rem,0.7fr)] md:items-center md:gap-6">
						<div>
							<h5 class="font-medium text-sc-ink">{index + 1}. {stages[step.stage][0]}</h5>
							<p>{stages[step.stage][1]}</p>
						</div>
						<div>
							<div class="mb-1.5 flex flex-wrap justify-between gap-1 tabular-nums text-sc-ink">
								<span>{usd(step.open_usd)} open</span>
								<span>{usd(step.reserved_usd)} reserved</span>
							</div>
							<div aria-hidden="true" data-testid="risk-bar" class="flex h-2.5 overflow-hidden rounded-sm bg-sc-line">
								<div class="bg-sc-accent" style:width={width(step.open_usd, recovery.limit_usd)}></div>
								<div class="bg-amber-400" style:width={width(step.reserved_usd, recovery.limit_usd)}></div>
							</div>
						</div>
						<div class="flex flex-wrap gap-x-2 md:block">
							<p>{label(step.owner)} · {step.policy}</p>
							{#if step.protection}<span class="text-sc-ink">Stop verified</span>{:else}<span>No open position</span>{/if}
							{#if step.uncertain}<span class="text-amber-300"> · {step.uncertain} unresolved</span>{/if}
						</div>
					</li>
				{/each}
			</ol>
		</div>
		<div class="grid gap-3 md:grid-cols-2">
			<div class="rounded-md border border-sc-line p-3">
				<h4 class="mb-1 font-semibold text-sc-ink">Direction change · {label(target.state)}</h4>
				<p>Starting at +{target.initial_units} units, the simulated order closed {Math.abs(Number(target.order_units))} and left {target.after_fill_units} open.
					The remaining {target.remainder} units need fresh approval after reconnecting.</p>
			</div>
			<div class="rounded-md border border-sc-line p-3">
				<h4 class="mb-1 font-semibold text-sc-ink">Economic result · {label(report.comparison.result)}</h4>
				<table class="my-2 w-full table-fixed text-right text-xs tabular-nums">
					<caption class="mb-1 text-left">Synthetic net after fees across {report.replay.frames} scans</caption>
					<thead><tr><th class="w-[31%] text-left">Method</th><th class="w-[16%]">Fills</th>
						<th>{report.replay.fee_bps} bps</th><th>{report.replay.adverse_fee_bps} bps</th></tr></thead>
					<tbody>
						{#each report.replay.outcomes.filter(item => item.arm === 'strict' || item.arm === 'constrained') as item}
							<tr class="border-t border-sc-line [overflow-wrap:anywhere]">
								<th class="py-1.5 text-left font-medium text-sc-ink">{label(item.arm)}</th><td>{item.fills}</td>
								<td>{usd(item.net_usd)}</td><td>{usd(item.higher_fees_net_usd)}</td>
							</tr>
						{/each}
					</tbody>
				</table>
				<p>After operating costs, the constrained allocator averaged {usd(report.comparison.daily_gain_usd)} per day relative to strict sizing over {report.comparison.days} synthetic days.
					This exercise cannot authorize live trading.</p>
				<a href={viewLink('replay')} class="mt-1 inline-block text-sc-accent hover:underline">Compare allocation methods →</a>
			</div>
		</div>
		<p class="break-words text-xs">{report.engine} · {recovery.events} events · {recovery.calls.length} simulated calls · Report <span class="break-all font-mono">{report.report_id}</span></p>
	{/if}
</section>
