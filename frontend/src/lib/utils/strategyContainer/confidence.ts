import type { DeflatedSharpePolicy } from '$lib/api/lifecycle';
import { isNum } from './format';

/** Backtest and probation use different evidence. A recorded score alone cannot establish live eligibility. */
export function backtestConfidence(score: number | null, policy?: DeflatedSharpePolicy | null) {
	const measured = isNum(score) && score >= 0 && score <= 1;
	// Older installations without a policy field used 0.95 as a conventional reference.
	// Keep the advisory comparison explicit. Null means a current server could not read policy.
	const legacy = policy === undefined;
	const off = policy?.paper === 'off' && policy.probation === false;
	const minimum = legacy ? 0.95
		: policy?.probation && isNum(policy.minimum) && policy.minimum >= 0 && policy.minimum <= 1
			? policy.minimum : null;
	const enforced = policy?.paper === 'enforce' && minimum !== null;
	const below = measured && minimum !== null && score < minimum;
	const verdict = !measured ? 'NOT RUN'
		: minimum === null ? 'RECORDED'
			: below ? enforced ? 'FAIL' : 'LOW'
				: enforced ? 'PASS' : 'RECORDED';
	const rule = off ? 'Gate off'
		: minimum === null ? 'Threshold unavailable'
			: legacy ? `${minimum} reference · threshold unavailable`
				: enforced ? `≥ ${minimum} before paper and probation` : `≥ ${minimum} before probation · advisory for paper`;
	// Do not round a measured miss into an apparent tie with the displayed threshold.
	const rounded = measured ? Number(score.toFixed(3)) : null;
	const display = rounded === null ? '—'
		: minimum !== null && Math.sign(rounded - minimum) !== Math.sign(score! - minimum)
			? String(score) : String(rounded);
	return { minimum, rule, verdict, below, display, enforced };
}
