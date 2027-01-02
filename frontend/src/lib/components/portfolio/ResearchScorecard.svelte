<script lang="ts">
	import type { Comparison, DecimalValue, ResearchArm } from '$lib/api/portfolio';
	import { count, label, stamp, utcStamp, usd, viewLink, width } from './display';
	import ReturnHistory from './ReturnHistory.svelte';

	export let report: Comparison;
	const names: Record<string, string> = {
		cash: 'Cash', pool: 'Shared pool', strict: 'Strict sizing', reference: 'New reference', equal: 'Equal risk',
		constrained: 'Constrained', ranked: 'Evidence ranked', drawdown: 'Drawdown scaled'
	};
	const pct = (n: DecimalValue) => n == null ? 'Unknown' : (Number(n) * 100).toFixed(2) + '%';
	const value = (arm: ResearchArm) => Math.abs(Number(arm.net_usd));
	$: comparison = report.comparison;
	$: retired = report.retired_minimum;
	$: peak = Math.max(0, ...report.arms.map(value));
	$: metrics = [
		['Daily difference', usd(comparison.daily_gain_usd)], ['95% lower bound', usd(comparison.lower_95_usd)],
		['With higher fees', usd(comparison.adverse_daily_gain_usd)], ['Complete blocks', comparison.effective_blocks == null ? 'Unknown' : String(comparison.effective_blocks)]
	];
	let chosen = '';
	$: arm = report.arms.find(a => a.arm === chosen) ?? report.arms.find(a => a.arm === comparison.primary) ?? report.arms[0];
	$: stressed = report.adverse.find(a => a.arm === arm.arm);
</script>

<section class="grid min-w-0 gap-4 border-t border-sc-line pt-3" aria-label="Comparison results" data-testid="research-scorecard">
	<div class="flex flex-wrap items-start justify-between gap-2">
		<div>
			<h4 class="text-[15px] font-semibold text-sc-ink">{names[comparison.primary]} vs {names[comparison.benchmark]}</h4>
			<p>{label(report.provenance)} · {label(report.mode)} · {stamp(report.from_ms)} – {stamp(report.to_ms)}</p>
		</div>
		<b class="rounded border border-sc-line2 bg-sc-raise px-2 py-1 text-sc-ink">{label(comparison.result)}</b>
	</div>
	<dl class="grid grid-cols-2 gap-3 md:grid-cols-4">
		{#each metrics as [name, amount]}
			<div><dt>{name}</dt><dd class="mt-1 text-[16px] font-medium tabular-nums text-sc-ink">{amount}</dd></div>
		{/each}
	</dl>
	<div class="border-l-2 border-sc-accent pl-3 leading-5">
		{#if report.signal_basis === 'raw_triggers'}
			<p>Each method applies its position rules to the same raw triggers.</p>
		{:else}
			<p class="text-amber-300">Recorded signals · Some position rules are unknown. These results cannot establish how often each strategy would have traded.</p>
		{/if}
		<p>{comparison.days} days · {comparison.missing_days.length} days missing · {comparison.block_days}-day blocks · {comparison.regimes} regimes · Fees {report.fee_bps} vs {report.adverse_fee_bps} bps</p>
		{#if comparison.received_scans != null}
			{#if comparison.expected_scans == null}
				<p>{comparison.received_scans} scans · Schedule unknown. Gaps cannot be measured.</p>
			{:else}
				<p>{comparison.received_scans} scans · {comparison.expected_scans} expected · {comparison.missing_scans?.length ?? 'Unknown'} missing · {comparison.unexpected_scans?.length ?? 'Unknown'} outside schedule</p>
			{/if}
		{/if}
		{#if comparison.reasons.length}<p>{comparison.reasons.map(label).join(' · ')}</p>{/if}
		{#if comparison.daily_gain_usd == null}<p class="text-amber-300">The methods lack comparable evidence for the full window. The totals below cover the available inputs only.</p>{/if}
		{#if report.provenance === 'prospective'}
			{#if report.registration?.trial_id}
				<p>Plan {report.registration.trial_id.slice(0, 12)} · Registered {utcStamp(report.registration.registered_ms)}
					· Data received {utcStamp(report.registration.received_ms)}</p>
				{#if report.registration.overlapping_plans != null}
					<p>{report.registration.overlapping_plans} overlapping plans for this simulated account</p>
				{/if}
			{:else}
				<p>No advance registration matched this file.</p>
			{/if}
			<p>Local registration establishes timing only. The source of the uploaded data is unverified.</p>
		{/if}
		<p>Daily differences include operating costs. The cash baseline earns $0. Simulated results cannot activate trading.</p>
	</div>
	{#if comparison.control_superiority_tested === false}
		<p class="rounded border border-amber-500/60 p-3 text-amber-300">
			{comparison.flat_control_observed ? 'The incumbent had no fills. Its cost rates are unknown.' : 'A direct comparison to the incumbent is unavailable.'}
			{comparison.benchmark==='cash' ? 'The predeclared comparison uses cash. It cannot establish an improvement over the incumbent.' : ''}
		</p>
	{/if}
	{#if comparison.reservation}
		{@const r=comparison.reservation}
		<section aria-label="Temporary reservation" class="grid min-w-0 gap-3 rounded border border-sc-line2 bg-sc-panel2 p-3">
			<header class="flex flex-wrap items-center justify-between gap-2">
				<h4 class="text-sm font-semibold text-sc-ink">Reserve {usd(r.cap_usd)} for {r.beneficiary} vs {usd(r.default_usd)}</h4>
				<strong class="text-sc-ink">{r.outcome==='keep_zero'?'Keep reservations off':r.outcome==='review_only'?'Review required':'No reservation'}</strong>
			</header>
			{#if r.base && r.adverse}
				<p>Released {stamp(r.base.released_ms)} · {r.base.reason==='expiry'?'Expired':'First signal'} · {(r.base.idle_ms / 3600000).toLocaleString('en-US',{maximumFractionDigits:2})} hours idle</p>
				<div class="grid min-w-0 gap-3 sm:grid-cols-2">
					{#each [r.base,r.adverse] as path,i}
						<div class="grid min-w-0 gap-1">
							<h5 class="font-semibold text-sc-ink">{i?'Higher fees':'Modeled fees'}</h5>
							{#each [[path.gained.length+' added trades',path.gained_pnl_usd],[path.displaced.length+' displaced trades',path.displaced_pnl_usd],[path.changed.length+' changed trades',path.changed_pnl_usd],['Idle cost',path.idle_cost_usd]] as [name,amount]}
								<div class="flex flex-wrap justify-between gap-1"><span>{name}</span><span>{usd(amount)}</span></div>
							{/each}
							<div class="flex flex-wrap justify-between gap-1 border-t border-sc-line2 pt-1 font-semibold text-sc-ink">
								<span>Net change</span><span>{usd(path.delta_net_usd)}</span>
							</div>
							<details><summary class="cursor-pointer text-sc-accent">Changed signals and costs</summary>
								<p>Fee difference {usd(path.delta_fees_usd)} · Funding difference {usd(path.delta_funding_usd)}</p>
								{#each ['gained','displaced','changed'] as category}
									{#each path[category as 'gained'|'displaced'|'changed'] as key}
										<p class="break-all">{label(category)} · {key}</p>
									{/each}
								{/each}
							</details>
						</div>
					{/each}
				</div>
				<p>Net change includes displaced gains or losses, fees, funding and idle cost once. The daily 95% lower bound is {usd(r.lower_95_usd)}.</p>
			{/if}
			{#if r.reasons.length}<p>{r.reasons.map(label).join(' · ')}</p>{/if}
		</section>
	{/if}
	{#if comparison.family_sensitivity?.length}
		<details>
			<summary class="cursor-pointer text-sc-accent">Results without each strategy family</summary>
			{#each comparison.family_sensitivity as row}
				<p>Without {row.family} · {usd(row.excluding_family_usd)} net difference over the window</p>
			{/each}
		</details>
	{/if}
	{#if comparison.diagnostics?.length}
		<details data-testid="paired-diagnostics">
			<summary class="min-h-8 cursor-pointer text-sc-accent">Compare the same days and exclude the best day</summary>
			<p class="mb-2 max-w-4xl leading-5">Each row shows how much {names[comparison.primary]} gained or lost per day against that alternative, after operating costs. The last column removes its single strongest day relative to that alternative. Only {names[comparison.benchmark]} is the primary comparison.</p>
			<table class="w-full table-fixed text-right tabular-nums">
				<thead><tr class="text-sc-ink2 [overflow-wrap:anywhere]">
					<th class="text-left">Against</th><th class="hidden md:table-cell">Ahead / tied / behind</th>
					<th class="hidden lg:table-cell">Worst day</th><th>Daily gap</th><th>Higher fees</th><th>Excl. best</th>
				</tr></thead>
				<tbody>
					{#each comparison.diagnostics as delta}
						<tr class="border-t border-sc-line [overflow-wrap:anywhere]">
							<th scope="row" class="py-2 text-left font-medium text-sc-ink">{names[delta.benchmark]}</th>
							{#if delta.available}
								<td class="hidden md:table-cell">{delta.ahead} / {delta.tied} / {delta.behind}</td>
								<td class="hidden lg:table-cell">{usd(delta.worst_usd)}</td>
								<td>{usd(delta.daily_usd)}</td><td>{usd(delta.adverse_daily_usd)}</td>
								<td class="font-medium text-sc-ink">{usd(delta.excluding_best_usd)}</td>
							{:else}
								<td class="hidden md:table-cell">Unknown</td><td class="hidden lg:table-cell">Unknown</td>
								<td colspan="3">Incomplete evidence</td>
							{/if}
						</tr>
					{/each}
				</tbody>
			</table>
		</details>
	{/if}
	<ReturnHistory {report} selected={arm.arm} {names} />
	{#if retired && retired.events}
		<details class="min-w-0 border-y border-sc-line py-2" data-testid="retired-minimum">
			<summary class="min-h-8 cursor-pointer font-medium text-sc-accent">
				Retired minimum rule · {retired.increased} increases in {retired.events - retired.missing} measurable requests
			</summary>
			<p class="leading-5">This checks the old 5% buffer against each original probation request before portfolio decisions. It cannot place orders or establish what would have filled.</p>
			<p class="my-2 leading-5">{retired.events} distinct requests · {retired.missing} unknown · {retired.repeated} repeats excluded · {retired.unchanged} unchanged · {retired.cap_refusals} over the old risk cap</p>
			{#if retired.increased}
				<p class="mb-2 text-sc-ink">Mean stop loss on the increases · {usd(retired.requested_mean_usd)} requested → {usd(retired.retired_mean_usd)} under the old rule · {retired.above_full} above full size</p>
				<table class="w-full table-fixed text-right tabular-nums">
					<caption class="mb-2 text-left font-semibold">Largest increases in initial stop loss</caption>
					<thead><tr><th class="w-[36%] text-left">Trigger</th><th>Stage</th><th>Old rule</th><th>Added</th></tr></thead>
					<tbody>
						{#each retired.largest_increases as row}
							<tr class="border-t border-sc-line [overflow-wrap:anywhere]">
								<th scope="row" class="py-1.5 text-left font-normal">{row.strategy_id} · {row.asset}
									<span class="block">{utcStamp(row.at_ms)}</span>
									{#if row.above_full}<span class="text-amber-300">Above full size</span>{/if}
								</th>
								<td>{usd(row.requested_usd)}</td><td>{usd(row.retired_usd)}</td>
								<td class="text-amber-300">{usd(row.difference_usd)}</td>
							</tr>
						{/each}
					</tbody>
				</table>
			{/if}
		</details>
	{/if}
	<div class="grid min-w-0 gap-4 xl:grid-cols-[minmax(0,1.6fr)_minmax(17rem,1fr)]">
		<div class="min-w-0">
			<table class="w-full table-fixed text-right text-xs tabular-nums">
				<caption class="mb-2 text-left font-semibold text-sc-ink">Net after fees and funding · Select a method for details</caption>
				<thead><tr><th class="w-[30%] py-2 text-left">Method</th><th class="hidden md:table-cell">Loss / gain</th><th class="md:w-[18%]">Net</th><th class="md:w-[18%]">Fills / eligible</th><th class="md:w-[16%]">Drawdown</th></tr></thead>
				<tbody>
					{#each report.arms as result}
						<tr class="border-t border-sc-line [overflow-wrap:anywhere] {arm.arm === result.arm ? 'bg-sc-raise' : ''}">
							<th scope="row" class="text-left font-medium">
								<button class="min-h-11 w-full text-left text-sc-accent hover:underline" on:click={() => chosen = result.arm} aria-pressed={result.arm === arm.arm}>{names[result.arm]}</button>
							</th>
							<td class="hidden px-2 md:table-cell">
								<div class="grid grid-cols-2" aria-hidden="true">
									<div class="flex justify-end border-r border-sc-ink3"><i class="h-2.5 bg-amber-400" style:width={width(Math.max(0, -Number(result.net_usd)), peak)}></i></div>
									<div class="flex"><i class="h-2.5 bg-sc-accent" style:width={width(Math.max(0, Number(result.net_usd)), peak)}></i></div>
								</div>
							</td>
							<td class="font-medium text-sc-ink">{usd(result.net_usd)}</td>
							<td>{result.fills} / {result.eligible}</td><td>{pct(result.max_drawdown)}</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
		<div class="min-w-0 rounded border border-sc-line bg-sc-panel2 p-3">
			<div class="mb-2 flex flex-wrap items-center justify-between gap-2">
				<h4 class="text-[14px] font-semibold text-sc-ink">{names[arm.arm]}</h4>
				<a class="inline-flex min-h-8 items-center text-sc-accent hover:underline" href={viewLink('decisions', { mode: report.mode, run_id: arm.run_id })}>View decisions →</a>
			</div>
			{#if arm.profile_sized}<p class="mb-1">Sizing recalculated from {arm.profile_sized} strategy requests</p>{/if}
			{#if report.signal_basis === 'raw_triggers' && arm.entry_signals != null && arm.suppressed}
				<p class="mt-2 leading-5">{arm.candidates} raw triggers · {arm.entry_signals} entry signals · {count(arm.suppressed)} suppressed before sizing</p>
			{:else}
				<p>{arm.candidates} recorded candidates</p>
			{/if}
			{#if arm.funnel}
				<div class="my-3 grid gap-1.5 rounded border border-sc-line p-2" aria-label="Signal outcomes">
					<h5 class="text-sc-ink">From signal to close</h5>
					{#each [['Recorded signals',arm.funnel.candidates], ['Passed entry gates',arm.funnel.ungated],
						['Size fits',arm.funnel.size_feasible],['Admitted',arm.funnel.proposed], ['Attempted',arm.funnel.attempts],
						['Filled',arm.funnel.fills], ['Closed',arm.funnel.closes]] as [name, amount]}
						<div class="grid grid-cols-[minmax(0,1fr)_2fr_2rem] items-center gap-2">
							<span>{name}</span>
							<div aria-hidden="true" class="h-1.5 rounded bg-sc-line"><div class="h-full rounded bg-sc-accent" style:width={width(Number(amount),arm.funnel.candidates)}></div></div>
							<span class="text-right tabular-nums">{amount}</span>
						</div>
					{/each}
					<p>Entry cost measured on {arm.funnel.costed_fills} of {arm.funnel.fills} fills</p>
					<p>Peak exit margin {usd(arm.peak_exit_margin_usd)} · Peak stressed loss {usd(arm.peak_pool_stress_usd)}</p>
					<p>Oldest signal at decision {arm.max_signal_age_ms == null ? 'Unknown' : arm.max_signal_age_ms+' ms'}</p>
				</div>
			{/if}
			<p>{arm.proposed} proposed · {arm.attempts} attempted · {arm.fills} filled · {arm.partials} partial · {arm.closes} closed</p>
			<p class="mt-1">{arm.skipped} skipped · {arm.held} held · {arm.refusals} refused · {arm.remaining_positions} still open</p>
			{#if arm.exit_triggers && count(arm.exit_triggers)}
				<div class="mt-2 flex flex-wrap gap-x-3">
					<span>Exit triggers</span>
					{#each Object.entries(arm.exit_triggers) as [reason, amount]}
						<span class="text-sc-ink">{label(reason)} · {amount}</span>
					{/each}
				</div>
			{/if}
			<dl class="mt-3 grid grid-cols-2 gap-2.5 border-t border-sc-line pt-3">
				{#each [
					['Turnover', usd(arm.turnover_usd)], ['Tail loss', usd(arm.tail_loss_usd)],
					['Fees', usd(arm.fees_usd)], ['Funding cost', usd(arm.funding_usd)],
					['Higher fee net', usd(stressed?.net_usd)], ['Time invested', pct(arm.invested_fraction)],
					['Peak gross', usd(arm.peak_gross_usd)], ['Peak net by asset', usd(arm.peak_signed_usd)],
					['Entry shortfall', usd(arm.shortfall_usd)], ['Tighter IOC', usd(arm.tight_shortfall_usd)],
					['Fill participation', pct(arm.participation)], ['Risk spread across orders', usd(arm.risk_range_usd)],
					['Break-even fee', arm.break_even_cost_bps == null ? 'Unknown' : Number(arm.break_even_cost_bps).toFixed(2) + ' bps'],
					['Shortfall rate', arm.shortfall_bps == null ? 'Unknown' : Number(arm.shortfall_bps).toFixed(2) + ' bps'],
					['Markout', usd(arm.markout_usd)], ['95th percentile latency', arm.p95_latency_ms == null ? 'Unknown' : arm.p95_latency_ms + ' ms']
				] as [name, amount]}
					<div><dt>{name}</dt><dd class="font-semibold tabular-nums text-sc-ink">{amount}</dd></div>
				{/each}
			</dl>
			{#if count(arm.reasons)}
				<div class="mt-3 flex flex-wrap gap-x-3 border-t border-sc-line pt-2">
					{#each Object.entries(arm.reasons).sort((a, b) => b[1] - a[1]) as [reason, amount]}
						<a class="inline-flex min-h-8 items-center text-sc-accent hover:underline" href={viewLink('decisions', {mode: report.mode, run_id: arm.run_id, reason})}>{label(reason)} · {amount}</a>
					{/each}
				</div>
			{/if}
			<p class="mt-3">{count(arm.gaps)} evidence gaps · {count(arm.safety_incidents)} safety incidents</p>
			{#each [...Object.entries(arm.gaps), ...Object.entries(arm.safety_incidents)] as [key, n]}<p>{label(key)} · {n}</p>{/each}
		</div>
	</div>
	<details>
		<summary class="min-h-8 cursor-pointer text-sc-accent">Method and predeclared criteria</summary>
		<p class="mb-2 leading-5">Each method maintains its own positions, exits, funding and remaining limits. A trigger suppressed by an open position, exit or cooldown stays visible as a held decision. It does not count toward eligible orders. The tighter immediate-or-cancel comparison reuses approved entries. Shortfall includes missed fills and is reported separately from net returns.</p>
		<dl class="grid gap-1">
			{#each Object.entries(report.standards ?? {}) as [name, value]}
				<div class="flex flex-wrap justify-between gap-2 border-t border-sc-line py-1"><dt>{label(name)}</dt><dd class="text-sc-ink">{value == null ? 'Unknown' : ['declared_ms','development_end_ms','evaluation_ms','end_ms'].includes(name)
						? stamp(Number(value)) : name.endsWith('_ms') ? value + ' ms' : value}</dd></div>
			{:else}<p>No predeclared standards. Results are exploratory.</p>{/each}
		</dl>
	</details>
</section>
