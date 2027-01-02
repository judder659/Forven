import type { PoolSnapshot, Preview, Draft, PoolDecision, Size } from '$lib/api/pool';
import { label, usd } from './display';

export function pct(value: string | number) {
	return String(value).trim() && Number.isFinite(Number(value)) ? (Number(value) * 100).toLocaleString('en-US',{maximumFractionDigits:5})+'%' : 'Unknown';
}

export function validSnapshot(data: PoolSnapshot, scope: string, previous: Pick<PoolSnapshot,'revision'|'as_of_ms'> | null, parentMs = 0) {
	return data?.version === 1 && data.activation_allowed === false && data.scope_id === scope &&
		!!data.scope?.wallet && !!data.limits && !!data.policy && !!data.presets && !!data.budget &&
		Array.isArray(data.reasons) && !!data.week?.groups && !!data.comparison?.gaps &&
		data.as_of_ms >= parentMs &&
		Number.isSafeInteger(data.as_of_ms) && Number.isSafeInteger(data.revision) && data.revision >= 0 &&
		Array.isArray(data.coins) && Array.isArray(data.evidence?.rows) && !!data.week && !!data.comparison &&
		(!previous ||
			(data.as_of_ms >= previous.as_of_ms && data.revision >= previous.revision));
}

export function matches(preview: Preview, draft: Draft, current: PoolSnapshot, now: number) {
	return preview?.version === 1 && preview.network === 'simulation' && preview.activation_allowed === false &&
		preview.scope_id === current.scope_id && preview.scope_id === draft.scope_id &&
		preview.revision === current.revision && !!preview.digest && !!preview.after?.decision &&
		preview.scenario?.side === draft.scenario.side &&
		Number(preview.scenario.equity) === Number(draft.scenario.equity) &&
		Number(preview.scenario.fraction) === Number(draft.scenario.fraction) &&
		Number.isSafeInteger(preview.effective_ms) && Number.isSafeInteger(preview.expires_ms) &&
		preview.expires_ms - preview.effective_ms <= 120000 &&
		preview.effective_ms <= now && now < preview.expires_ms;
}

export function eligibleRule(row: {pace: string|null}) {
	const rate = Number(row.pace);
	if (!Number.isFinite(rate) || rate <= 0) return null;
	return rate >= 12 ? 'fast' : rate >= 3 ? 'regular' : 'slow';
}

const captions: Record<string, string> = {
	order_size:'Below minimum', capacity:'Capacity limit', unverified:'Evidence incomplete',
	market:'Market data or depth', filled:'Filled', partial_recovery_unverified:'Partial fill recovery unverified',
	depth_consumed:'Earlier orders used the available depth', pinned_tier_unavailable:'The trial size no longer fits',
	reversal_unverified:'Position reversal unverified', missing_strategy_authority:'Current approval missing',
	pending:'Awaiting outcome', authority:'Approval or deadline', evidence:'Eligibility hold',
	paper_only:'Paper only', current:'Current reference', unknown:'Unknown',
	revalidate_in_gauntlet:'Revalidate in Gauntlet', inspect_remaining_gates:'Check remaining gates',
	pool_inputs_missing:'Waiting for a verified pool snapshot', pool_owner_required:'Pool owner required',
	normal_only:'Only normal size fits', trial:'A reduced trial fits', neither:'Normal size is blocked',
	minimum_entry:'Entry below minimum', minimum_exit:'Exit below minimum', pool_stress:'Account stress limit',
	no_validated_trial:'No verified reduced tier', unprotectable_net:'Residual cannot be protected',
	review_measured_failure:'Review failed robustness checks', accepted:'Would accept',
	skipped:'Would skip', blocked:'Would block', insufficient_depth:'Insufficient depth'
};
export const reasonText = (reason?: string | null) => reason ? (captions[reason] ?? label(reason)) : 'Unknown';

export function explanation(size: Size): string {
	if (size.blockers.includes('minimum_entry')) return usd(size.notional)+' needs '+usd(size.min_entry)+' to enter';
	if (size.blockers.includes('minimum_exit')) return usd(size.exit_notional)+' needs '+usd(size.min_exit)+' to exit';
	return size.blockers.map(reasonText).join(' · ') || 'Fits';
}

export function outcome(d: PoolDecision) {
	if (d.status==='unknown') return 'More evidence needed';
	if (d.status==='skipped') return 'Skipped for this signal';
	if (d.reasons.includes('normal_only')) return 'The trial order would be too small';
	if (d.status==='accepted' && d.fit.selected) return pct(d.fit.selected.tier)+' of normal size fits';
	return 'Keep this strategy in paper';
}
