// The Summary verdict: written rules over the container's evidence, each finding
// linked to the tab that holds its proof, and a headline composed from the findings.

import type { Baseline, HeldBack, StressRow, WalkForwardEvidence } from './evidence';
import { ALPHA_T_BAR } from './evidence';
import type { BookStats } from './ladder';
import { fmtEtaRates, fmtEtaWindow, type GateEta } from './lifecycle';
import type { Concentration, ExitGroup, Slice } from './metrics';
import { fmtFraction, fmtMonthYear, fmtNum, fmtPct, fmtUsd, isNum, toNumber } from './format';

export type FindingTone = 'ok' | 'caution' | 'fail' | 'info';

export interface Finding {
	key: string;
	tone: FindingTone;
	title: string;
	body: string;
	/** Lower-case clause for the headline. */
	short: string;
	/** The rule, shown with the finding. */
	rule: string;
	/** Tab and optional element id holding the evidence. */
	target: { tab: string; anchor?: string };
}

export interface FindingsInput {
	inSample: Slice | null;
	outOfSample: Slice | null;
	heldBack: HeldBack | null;
	walkForward: WalkForwardEvidence | null;
	stressRows: StressRow[];
	dsr: number | null;
	concentration: Concentration | null;
	exits: ExitGroup[];
	tradeCount: number;
	stage: string;
	gate: GateEta | null;
	paperNeed: { days: number | null; trades: number | null };
	/** Closed trades by book (never summed). */
	paper?: BookStats | null;
	live?: BookStats | null;
}

/** A held-back Sharpe below this share of the OOS Sharpe reads as decay. */
export const DECAY_RATIO = 0.6;
/** Top-5 trades making more than this share of net profit reads as concentrated. */
export const CONCENTRATION_SHARE = 50;
/** Closed forward trades before a book's sign says much. */
export const FORWARD_MIN_TRADES = 20;

export function buildFindings(input: FindingsInput): Finding[] {
	const out: Finding[] = [];
	const oos = input.outOfSample;
	const held = input.heldBack;
	const heldSharpe = toNumber(held?.metrics.sharpe);
	const heldReturn = toNumber(held?.metrics.total_return_pct);
	const heldBaseline: Baseline | null = held?.baseline ?? null;
	const wfBaseline: Baseline | null = input.walkForward?.baseline ?? null;

	if (held?.state === 'configuration_hold') {
		out.push({
			key: 'held-configuration', tone: 'caution', title: 'Check the held-back period in Research settings.',
			body: held.guidance, short: 'verify the research cutoff', rule: 'valid protected period',
			target: { tab: 'robustness', anchor: 'rb-holdout' },
		});
	} else if (held?.state === 'review') {
		out.push({
			key: 'held-review', tone: 'caution', title: 'Held-back result needs review.',
			body: held.guidance, short: 'review the sealed result', rule: 'verified held-back evidence',
			target: { tab: 'robustness', anchor: 'rb-holdout' },
		});
	}
	// 1. Unseen data: out-of-sample and the held-back test.
	if (oos && isNum(oos.totalReturn)) {
		if (oos.totalReturn <= 0) {
			out.push({
				key: 'oos-loss', tone: 'fail', title: 'Loses money out of sample.',
				body: `The out-of-sample slice returned ${fmtFraction(oos.totalReturn)} (Sharpe ${fmtNum(oos.sharpe)}).`,
				short: 'it loses money out of sample', rule: 'out-of-sample return > 0', target: { tab: 'runs', anchor: 'run-report' },
			});
		} else if (held?.verdict === 'FAIL') {
			out.push({
				key: 'held-fail', tone: 'fail', title: 'Failed the held-back test.',
				body: `Profitable out of sample (${fmtFraction(oos.totalReturn)}), but the one-shot test on sealed data failed${isNum(heldReturn) ? ` at ${fmtFraction(heldReturn)}` : ''}.`,
				short: 'it failed the held-back test', rule: 'held-back test PASS', target: { tab: 'robustness', anchor: 'rb-holdout' },
			});
		} else {
			const heldText = held?.verdict === 'PASS' && isNum(heldReturn)
				? ` Held-back ${fmtFraction(heldReturn)} (Sharpe ${fmtNum(heldSharpe)})${heldBaseline && isNum(heldBaseline.returns.buyHold) ? ` while buy & hold made ${fmtPct(heldBaseline.returns.buyHold)}` : ''}.`
				: '';
			out.push({
				key: 'unseen', tone: 'ok', title: 'Profitable on data it was not built on.',
				body: `Out-of-sample ${fmtFraction(oos.totalReturn)} (Sharpe ${fmtNum(oos.sharpe)}, ${fmtMonthYear(oos.start)}–${fmtMonthYear(oos.end)}).${heldText}`,
				short: held?.verdict === 'PASS' ? 'profitable out of sample and on held-back data' : 'profitable out of sample',
				rule: 'out-of-sample return > 0 and held-back test not failed', target: { tab: 'robustness', anchor: 'rb-holdout' },
			});
		}
	}

	// 2. Forward evidence: what paper and live have actually done, live first.
	for (const book of [input.live ?? null, input.paper ?? null]) {
		if (!book || book.count === 0) continue;
		const name = book.book === 'live' ? 'Live' : 'Paper';
		const enough = book.count >= FORWARD_MIN_TRADES;
		const losing = book.pnl < 0;
		const result = book.book === 'live' ? `${fmtUsd(book.pnl)} realized` : `${fmtFraction(book.totalReturn)} on the $10k book`;
		out.push({
			key: `forward-${book.book}`,
			tone: !enough ? 'info' : losing ? 'caution' : 'ok',
			title: !enough ? `${name}: too few trades to judge yet.` : losing ? `${name} trading is losing money.` : `${name} trading is profitable.`,
			body: `${book.count} closed trade${book.count === 1 ? '' : 's'}, ${result}, ${book.wins} win${book.wins === 1 ? '' : 's'}${book.profitFactor === null ? '' : `, profit factor ${fmtNum(book.profitFactor)}`}.${enough ? '' : ` About ${FORWARD_MIN_TRADES} are needed before the sign means much.`}`,
			short: !enough ? '' : losing ? `${name.toLowerCase()} trading is losing money` : `${name.toLowerCase()} trading is profitable`,
			rule: `${FORWARD_MIN_TRADES}+ closed ${book.book} trades; the sign of realized PnL`,
			target: { tab: 'execution' },
		});
	}

	// 3. Statistical confidence.
	const wfT = wfBaseline?.alphaT ?? null;
	const heldT = heldBaseline?.alphaT ?? null;
	const confidence = input.stressRows.find(row => row.key === 'deflated_sharpe');
	const weakAlpha = isNum(wfT) && wfT < ALPHA_T_BAR;
	if (confidence?.weak || weakAlpha) {
		const parts = [
			confidence?.weak ? `Backtest Deflated Sharpe was ${confidence.value}. Threshold ${confidence.thresholdText}.` : null,
			weakAlpha ? `Alpha over buy & hold and trend has t = ${fmtNum(wfT)} walk-forward${isNum(heldT) ? ` and ${fmtNum(heldT)} held-back` : ''} (about ${ALPHA_T_BAR} is significant).` : null,
		].filter(Boolean);
		out.push({
			key: 'confidence', tone: confidence?.verdict === 'FAIL' ? 'fail' : 'caution', title: 'The edge is not statistically confirmed.',
			body: parts.join(' '), short: 'the edge is not statistically confirmed',
			rule: [confidence?.weak ? `Deflated Sharpe < ${confidence.bullet?.threshold}` : null, weakAlpha ? `alpha t < ${ALPHA_T_BAR}` : null].filter(Boolean).join(' or '),
			target: { tab: 'robustness', anchor: confidence?.weak ? 'rb-dsr' : 'rb-wfa' },
		});
	}

	// 4. Decay from the best window to the held-back data.
	if (oos && isNum(oos.sharpe) && oos.sharpe > 0 && isNum(heldSharpe) && heldSharpe < DECAY_RATIO * oos.sharpe) {
		const is = input.inSample;
		out.push({
			key: 'decay', tone: 'caution', title: 'Sharpe falls outside its best window.',
			body: `${is && isNum(is.sharpe) ? `${fmtNum(is.sharpe)} in-sample (${fmtMonthYear(is.start)}–${fmtMonthYear(is.end)}) → ` : ''}${fmtNum(oos.sharpe)} out-of-sample → ${fmtNum(heldSharpe)} on the held-back data. Plan paper expectations around the held-back figure.`,
			short: 'its Sharpe falls outside its best window',
			rule: `held-back Sharpe < ${Math.round(DECAY_RATIO * 100)}% of the out-of-sample Sharpe`, target: { tab: 'summary', anchor: 'evidence-ladder' },
		});
	}

	// 5. Profit concentration.
	if (input.concentration && input.concentration.share > CONCENTRATION_SHARE) {
		const c = input.concentration;
		const stops = input.exits.find((group) => group.reason === 'stop_loss');
		out.push({
			key: 'concentration', tone: 'caution', title: 'Profit rides on a few trades.',
			body: `The ${c.top} best of ${input.tradeCount} out-of-sample trades made ${fmtPct(c.share, 0, false)} of net profit (${fmtUsd(c.topSum, 0, false)} of ${fmtUsd(c.net, 0, false)}).${stops && stops.pnl < 0 ? ` ${stops.count} stop-outs cost ${fmtUsd(Math.abs(stops.pnl), 0, false)}.` : ''} Expect long flat stretches between winners.`,
			short: `${Math.round(c.share)}% of the profit came from ${c.top} trades`,
			rule: `top ${c.top} trades > ${CONCENTRATION_SHARE}% of net profit`, target: { tab: 'runs', anchor: 'attribution' },
		});
	}

	// 6. Evidence quality behind passing verdicts: stated once for stale tests, then per thin test.
	const questioned = input.stressRows.filter((row) => (row.weak || row.stale) && row.key !== 'deflated_sharpe' && row.key !== 'baseline' && row.verdict !== 'FAIL');
	if (questioned.length) {
		const stale = questioned.filter((row) => row.stale);
		const weak = questioned.filter((row) => row.weak);
		const name = (row: StressRow) => (row.label === 'Monte Carlo' ? row.label : row.label.toLowerCase());
		const parts = [
			stale.length ? `Parameters changed after ${joinClauses(stale.map(name))} ran, so ${stale.length === 1 ? 'that verdict describes' : 'those verdicts describe'} an older version of the strategy.` : null,
			...weak.map((row) => `${row.label}: ${row.basis}.`),
		].filter(Boolean);
		out.push({
			key: 'thin', tone: 'caution',
			title: stale.length && weak.length ? 'Some robustness verdicts rest on little or stale evidence.' : stale.length ? 'Some robustness verdicts are stale.' : 'Some robustness verdicts rest on little evidence.',
			body: parts.join(' '),
			short: stale.length && !weak.length ? 'some robustness verdicts are stale' : 'some robustness verdicts rest on little evidence',
			rule: 'passed on < 10 jitter reruns, folds under 20 trades, a fold rescue, or stale parameters', target: { tab: 'robustness', anchor: 'stress-matrix' },
		});
	}

	// 7. Other failed gates. Held-back and confidence already have dedicated findings.
	for (const row of input.stressRows.filter((item) => item.tone === 'fail' && item.key !== 'held_back' && item.key !== 'deflated_sharpe')) {
		out.push({
			key: `fail-${row.key}`, tone: 'fail', title: `${row.label} failed.`,
			body: `${row.value}${row.thresholdText ? ` against ${row.thresholdText}` : ''}. ${row.evidence}.`,
			short: `it fails ${row.label.toLowerCase()}`, rule: `${row.label} gate`, target: { tab: 'robustness', anchor: 'stress-matrix' },
		});
	}

	// 8. Costs: the runner's floor on the stressed Sharpe, and the guide on the share lost
	// (information only: probation's own cost check is the edge-covers-costs test).
	const cost = input.stressRows.find((row) => row.key === 'cost_stress');
	if (cost && cost.verdict.startsWith('PASS')) {
		const d = cost.detail ?? {};
		const multiplier = isNum(d.multiplier) ? `${fmtNum(d.multiplier, 0)}×` : 'higher';
		const overCap = isNum(d.degradationPct) && isNum(d.maxDegradationPct) && d.degradationPct > d.maxDegradationPct;
		const body = [
			`At ${multiplier} fees and slippage the Sharpe ${isNum(d.degradationPct) ? `drops ${fmtPct(d.degradationPct, 1, false)}` : 'changes'}${isNum(d.stressedSharpe) ? ` to ${fmtNum(d.stressedSharpe)}` : ''}${isNum(d.minSharpe) ? `; the test needs at least ${fmtNum(d.minSharpe)}` : ''}.`,
			isNum(d.maxDegradationPct) ? `The guide is at most ${fmtPct(d.maxDegradationPct, 0, false)} of the Sharpe lost${overCap ? ', and this strategy loses more.' : '.'}` : null,
		].filter(Boolean).join(' ');
		out.push(
			overCap
				? {
						key: 'costs', tone: 'caution', title: 'Higher costs take much of its edge.', body,
						short: 'higher costs take much of its edge', rule: 'stressed Sharpe ≥ floor; Sharpe lost ≤ guide', target: { tab: 'robustness', anchor: 'rb-cost' },
					}
				: {
						key: 'costs', tone: 'ok', title: 'Survives higher costs.', body,
						short: 'it survives higher costs', rule: 'stressed Sharpe ≥ floor (cost stress PASS)', target: { tab: 'robustness', anchor: 'rb-cost' },
					},
		);
	}

	// Count only the named robustness tests on the current parameters. A
	// sealed sample is a separate requirement and must never be inferred.
	const checks = input.stressRows.filter(row => row.testKey);
	const measured = checks.filter(row => !row.stale && ['PASS', 'PASS*', 'FAIL'].includes(row.verdict));
	const pendingHeld = !held?.verdict && !['off', 'exempt', 'review', 'configuration_hold'].includes(held?.state ?? '');
	if (checks.length && (measured.length < checks.length || pendingHeld)) {
		const coverage = `${measured.length} of ${checks.length} checks have current results`;
		const hold = `held-back test · ${held?.label.toLowerCase() ?? 'unavailable'}`;
		out.push({
			key: 'coverage', tone: 'caution', title: 'Incomplete evidence.',
			body: `${capitalize(coverage)}. ${pendingHeld ? capitalize(hold) + '. ' + (held?.guidance ?? '') : ''}`.trim(),
			short: measured.length < checks.length ? coverage : hold,
			rule: 'current results for required tests', target: { tab: 'robustness', anchor: 'stress-matrix' },
		});
	}

	// 9. How far probation is: matched paper trades at the backtest's pace.
	if (input.stage === 'paper' && input.gate && input.gate.remainingTrades > 0) {
		const days = isNum(input.paperNeed.days) && input.paperNeed.days > 0 ? ` over at least ${input.paperNeed.days} days` : '';
		out.push({
			key: 'gate', tone: 'info', title: 'Probation needs more paper trades.',
			body: `It needs ${input.paperNeed.trades ?? '—'} paper trades that match the backtest${days} (${input.gate.remainingTrades} to go). At ${fmtEtaRates(input.gate)} trades a month the earliest is ${fmtEtaWindow(input.gate)}.`,
			short: '', rule: 'probation confirm trades ÷ the backtest trade rate', target: { tab: 'summary', anchor: 'gate-card' },
		});
	}

	return out;
}

export interface Verdict {
	tone: 'ok' | 'caution' | 'fail' | 'idle';
	label: string;
	headline: string;
}

function capitalize(text: string): string {
	return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
}

function joinClauses(clauses: string[]): string {
	if (clauses.length <= 1) return clauses.join('');
	return `${clauses.slice(0, -1).join(', ')} and ${clauses[clauses.length - 1]}`;
}

/** The label and a one-sentence headline composed from the findings. */
export function summarizeVerdict(findings: Finding[]): Verdict {
	const fails = findings.filter((f) => f.tone === 'fail');
	const cautions = findings.filter((f) => f.tone === 'caution');
	const positives = findings.filter((f) => f.tone === 'ok');
	if (fails.length) {
		return { tone: 'fail', label: 'Weak backtest', headline: `${capitalize(joinClauses(fails.slice(0, 2).map((f) => f.short)))}.` };
	}
	if (!positives.length && !cautions.length) {
		return { tone: 'idle', label: 'Not enough evidence', headline: 'Run a backtest and the robustness suite to judge this strategy.' };
	}
	const lead = positives[0]?.short;
	const worries = cautions.slice(0, 2).map((f) => f.short);
	if (!cautions.length) {
		return { tone: 'ok', label: 'Strong backtest', headline: `${capitalize(lead ?? 'positive results')}.` };
	}
	const headline = lead ? `${capitalize(lead)}, but ${joinClauses(worries)}.` : `${capitalize(joinClauses(worries))}.`;
	return { tone: 'caution', label: 'Mixed backtest', headline };
}
