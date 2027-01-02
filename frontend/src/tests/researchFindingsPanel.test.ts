import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { MainnetResearchReport, MainnetResearchStatus } from '$lib/api/mainnetResearch';
import ResearchFindings from '$lib/components/agents/missions/ResearchFindings.svelte';

const finding = {
	key: 'live:receipts', title: 'Check mainnet receipts', evidence: 'Two missing receipts.',
	action: 'Compare the receipts with the fills journal.', repeated: false,
};
const report: MainnetResearchReport = {
	start: '2026-12-16T00:00:00Z', end: '2026-12-23T00:00:00Z',
	live_verified: 0, live_unverified: 2, paper_members: null, findings: [finding],
};
const research: MainnetResearchStatus = {
	enabled: true, active: true, pending: false, version: 2, start_context: null, expires_at: null, hold: null,
	last_check: null, next_check: null, report, previous: {
		...report, start: '2026-12-15T00:00:00Z', end: '2026-12-22T00:00:00Z',
		live_unverified: 4, findings: [{ ...finding, evidence: 'Four missing receipts.' }],
	},
};

afterEach(cleanup);

describe('Research findings', () => {
	it('compares evidence across checks without inferring a repeated issue from overlapping windows', async () => {
		const { container } = render(ResearchFindings, { research });
		expect(container).toHaveTextContent('Verified closes 0');
		expect(container).toHaveTextContent('Paper strategies Unconfirmed');
		expect(screen.getByText(finding.action)).toBeVisible();
		expect(screen.getByText('Evidence changed')).toBeVisible();
		expect(screen.queryByText(/Repeated across/)).toBeNull();
		await fireEvent.click(screen.getByText(finding.title));
		expect(screen.getByText(finding.evidence)).toBeVisible();
		expect(screen.getByText('Four missing receipts.')).toBeVisible();
		expect(screen.getByRole('link', { name: /Open Live trades/ })).toHaveAttribute('href', '/live-trades');
		await fireEvent.click(screen.getByRole('button', { name: 'Previous' }));
		expect(container).toHaveTextContent('Unverified closes 4');
		expect(screen.queryByText(finding.evidence)).toBeNull();
		expect(screen.queryByText('Evidence changed')).toBeNull();
	});

	it('shows study conclusions even when there are no findings in the latest report', () => {
		render(ResearchFindings, { research: { ...research, report: { ...report, findings: [], study: {
			key: finding.key, title: 'Receipt coverage', evidence: 'All matched.', evidence_digest: '',
			started_at: report.start, due_at: report.end, state: 'not_repeated', control: 'Last week',
			test: 'Full coverage', conclusion: 'The sample met the target.', options: [],
		} } } });
		expect(screen.getByText('Study result')).toBeVisible();
		expect(screen.getAllByText('The sample met the target.').some(node => !node.closest('details'))).toBe(true);
		expect(screen.getByText('No findings in this report.')).toBeVisible();
	});

	it('reveals no historical data when research access is unavailable', () => {
		const { container } = render(ResearchFindings, { research: { ...research, enabled: false } });
		expect(container.textContent).toBe('');
	});
});
