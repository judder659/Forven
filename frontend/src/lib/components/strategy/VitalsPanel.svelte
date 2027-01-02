<script lang="ts">
	// The preview's numbers split the way Run Backtest splits the window: the
	// in-sample part that shaped the rule and the out-of-sample part it is scored
	// on, plus the deflated Sharpe for the variants tried and the traps found.
	import type { PreviewVitals, SampleStats } from '$lib/api';

	export let vitals: PreviewVitals | null = null;

	const pct = (value: number, digits = 1, signed = true) =>
		`${signed && value > 0 ? '+' : ''}${(value * 100).toFixed(digits)}%`;
	const day = (iso: string | null) => (iso ? iso.slice(0, 10) : '—');

	const COLUMNS: Array<{ label: string; title: string; cell: (s: SampleStats) => string; tone?: (s: SampleStats) => string }> = [
		{ label: 'Trades', title: 'Closed trades', cell: (s) => String(s.trades) },
		{ label: 'Return', title: 'Net return, compounded on closed trades', cell: (s) => pct(s.net_return),
			tone: (s) => (s.net_return > 0 ? 'text-emerald-400' : s.net_return < 0 ? 'text-red-400' : 'text-sc-ink2') },
		{ label: 'Win rate', title: 'Winning trades', cell: (s) => (s.trades ? pct(s.win_rate, 0, false) : '—') },
		{ label: 'PF', title: 'Profit factor: gross wins ÷ gross losses', cell: (s) => (!s.trades ? '—' : s.profit_factor_is_infinite ? '∞' : s.profit_factor?.toFixed(2) ?? '—') },
		{ label: 'Max DD', title: 'Deepest fall from a closed-trade equity peak', cell: (s) => pct(-Math.abs(s.max_drawdown), 1, false) },
		{ label: 'Avg trade', title: 'Average trade', cell: (s) => (s.trades ? pct(s.avg_trade, 2) : '—') },
		{ label: 'Exposure', title: 'Share of bars in a trade', cell: (s) => pct(s.exposure, 0, false) },
	];

	$: rows = vitals
		? [
			{ label: 'In-sample', stats: vitals.in_sample, note: 'Used to shape the rule.', scored: false },
			{ label: 'Out-of-sample', stats: vitals.out_of_sample, note: 'What Run Backtest scores.', scored: true },
		]
		: [];
	$: dsr = vitals?.deflated_sharpe ?? null;
</script>

{#if vitals}
	<section data-testid="vitals" aria-label="Preview performance">
		<header>
			<h2>Sample comparison</h2>
			<span>Run Backtest scores the out-of-sample period.</span>
		</header>
		<table>
			<thead>
				<tr>
					<th scope="col">Sample</th>
					{#each COLUMNS as col}<th scope="col" title={col.title}>{col.label}</th>{/each}
				</tr>
			</thead>
			<tbody>
				{#each rows as row (row.label)}
					<tr class:scored={row.scored}>
						<th scope="row" title={row.note}>
							{row.label}
							<small>{day(row.stats.start)} → {day(row.stats.end)}</small>
						</th>
						{#each COLUMNS as col}
							<td class={col.tone?.(row.stats)} title={col.title}>
								<span aria-hidden="true">{col.label}</span>{col.cell(row.stats)}
							</td>
						{/each}
					</tr>
				{/each}
			</tbody>
		</table>
		<div class="confidence" data-testid="deflated-sharpe">
			<strong>Deflated Sharpe</strong>
			{#if dsr && Number.isFinite(dsr.probability) && dsr.probability >= 0 && dsr.probability <= 1}
				<strong>{Number(dsr.probability.toFixed(3))}</strong>
				<span>Preview confidence adjusted for {dsr.trials} trial{dsr.trials === 1 ? '' : 's'} this session. The Gauntlet evaluates promotion separately.</span>
			{:else}
				<span>{vitals.out_of_sample.trades < 5 ? 'Preview needs at least 5 out-of-sample trades.' : 'Preview confidence unavailable. Check the variation in out-of-sample returns.'}</span>
			{/if}
		</div>
		{#if vitals.traps.length}
			<ul data-testid="traps">
				{#each vitals.traps as trap (trap.code)}
					<li class:warning={trap.level === 'warn'}>{trap.text}</li>
				{/each}
			</ul>
		{/if}
	</section>
{/if}

<style>
	section { container: vitals / inline-size; background: #101824; border: 1px solid #253146; border-radius: 14px; font-size: 13px; }
	header, .confidence, ul { font-size: 12px; padding: 12px 16px; color: #a4b5cc; }
	header, .confidence { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 10px; }
	h2, strong { color: #e9f1fe; font-weight: 550; }
	h2 { font-size: 15px; margin-right: auto; }
	table { width: 100%; font-variant-numeric: tabular-nums; }
	tr, .confidence, ul { border-top: 1px solid #253146; }
	td, th { padding: 9px 5px; text-align: right; }
	th { font-weight: 500; }
	th:first-child { text-align: left; padding-left: 16px; }
	th:last-child, td:last-child { padding-right: 16px; }
	small { display: block; margin-top: 2px; font-size: 11px; color: #a4b5cc; }
	thead { background: #0e1622; font-size: 12px; color: #a4b5cc; }
	td span { display: none; }
	.scored { background: #142033; }
	.scored th { color: #9ecaff; }
	.warning { color: #f2c37f; }
	@container vitals (max-width: 615px) {
		table, tbody { display: block; }
		thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
		tbody tr { display: grid; grid-template-columns: repeat(auto-fit, minmax(96px, 1fr)); gap: 8px; padding: 12px 16px; }
		th:first-child, td, td:last-child { padding: 0; text-align: left; }
		th:first-child { grid-column: 1 / -1; display: flex; justify-content: space-between; flex-wrap: wrap; }
		td span { display: block; font-size: 12px; color: #a4b5cc; }
	}
</style>
