import type { PaperCheckStatus, PortfolioFitStatus } from '$lib/api/lifecycle';

export function paperVerdict(check: PaperCheckStatus): string {
	const verdict = check.verdict?.trim().toUpperCase();
	if (verdict === 'FAIL' || verdict === 'HIGH' || verdict === 'LOW') return verdict;
	if (check.status === 'not_applicable') return 'NOT APPLICABLE';
	if (check.status === 'error' || check.status === 'unavailable') return 'UNAVAILABLE';
	return verdict || 'NOT RUN';
}

export function paperCheckDetail(check: PaperCheckStatus): string {
	if (check.detail) return check.detail;
	if (check.reason === 'empty_peer_set') return 'No eligible peers';
	if (check.reason === 'single_direction') return 'Single direction';
	if (check.status === 'error') return 'Evidence lookup failed';
	return check.reason?.replaceAll('_', ' ') || 'Awaiting confirmation evidence';
}

export function peerCoverage(check: PortfolioFitStatus): string {
	if (check.status === 'not_applicable') return paperCheckDetail(check);
	if (check.peer_count == null || check.matched_peer_count == null) return 'Peer coverage unavailable';
	return `${check.matched_peer_count} of ${check.peer_count} peers matched`;
}
