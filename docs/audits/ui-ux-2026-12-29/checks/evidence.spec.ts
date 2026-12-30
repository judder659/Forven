import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { test, expect } from 'playwright/test';
import { runnerImport } from 'vite';
import type { HoldoutSummary } from '../src/lib/api/backtesting';
import { readSlice } from '../src/lib/utils/strategyContainer/metrics';
import { record } from './helpers';

// Resolve SvelteKit's $lib alias and import.meta.env in memory. Only call the
// display functions, never a network loader or a held-back test.
const lib = fileURLToPath(new URL('../src/lib', import.meta.url));
const options = { resolve: { alias: { $lib: lib } } };
const source = (name: string) => join(lib, 'utils/strategyContainer', name + '.ts');
type Evidence = typeof import('../src/lib/utils/strategyContainer/evidence');
type Verdict = typeof import('../src/lib/utils/strategyContainer/verdict');

function sample(state: HoldoutSummary['state']): HoldoutSummary {
	return { enabled: true, cutoff: '2026-01-01', state, holdout_stage: 'paper' };
}

test('16a · distinguish held-back review and configuration holds from measured verdicts', async () => {
	const { module: model } = await runnerImport<Evidence>(source('evidence'), options);
	function label(state: HoldoutSummary['state']): string {
		const holdout = sample(state);
		const row = model.buildStressRows({ ...model.EMPTY_EVIDENCE, holdout }).find(r => r.key === 'held_back');
		if (!row) throw Error('Missing held-back row for ' + state);
		return model.stressVerdictText(row);
	}
	expect(label('pass')).toBe('Pass');
	expect(label('fail')).toBe('Fail');
	const review = label('review');
	const config = label('configuration_hold');
	await record('16a', `Review → ${review}, configuration hold → ${config}, pass and fail controls correct`,
		[review, config].some(text => /\bpass(?:ed)?\b/i.test(text)));
});

test('16b · a positive out-of-sample return alone cannot establish complete coverage', async () => {
	const { module: model } = await runnerImport<Evidence>(source('evidence'), options);
	const { module: verdict } = await runnerImport<Verdict>(source('verdict'), options);
	const cases = [sample('missing'), sample('errored'), null].map(holdout => {
		const stressRows = model.buildStressRows({ ...model.EMPTY_EVIDENCE, holdout });
		expect(stressRows.filter(row => row.testKey && row.verdict === 'NOT RUN')).toHaveLength(5);
		const findings = verdict.buildFindings({
			inSample: null, outOfSample: readSlice({ total_return_pct: 0.03, sharpe: 1, total_trades: 40 }),
			heldBack: model.readHeldBack(holdout), walkForward: null, stressRows, dsr: null,
			concentration: null, exits: [], tradeCount: 40, stage: 'quick_screen', gate: null,
			paperNeed: { days: null, trades: null },
		});
		const summary = verdict.summarizeVerdict(findings);
		return `${holdout?.state ?? 'unavailable'} → ${summary.label} / ${summary.headline}`;
	});
	await record('16b', '0 of 5 run. ' + cases.join(' | '), cases.some(text => /every check passed/i.test(text)));
});
