import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { MainnetResearchStatus, MainnetStudy } from '$lib/api/mainnetResearch';
import InvestigationBoard from '$lib/components/agents/missions/InvestigationBoard.svelte';

afterEach(cleanup);
const now = Date.parse('2026-12-30T18:00:00Z');
const study: MainnetStudy = {
	title: 'Check receipt coverage', key: 'live:receipts', state: 'waiting',
	control: 'Last full week', test: 'Look for complete coverage', evidence: 'Two missing receipts.',
	started_at: '2026-12-27T11:00:00Z', due_at: '2027-01-04T00:00:00Z',
	evidence_digest: 'a', conclusion: 'Collecting records', options: [],
};
const report = {
	start: '', end: '', live_verified: null, live_unverified: null, paper_members: null,
	study, findings: [],
};
const research: MainnetResearchStatus = {
	enabled: true, active: true, investigating: true, version: 3, hold: null, pending: false,
	start_context: null, next_check: null, previous: null, last_check: null, expires_at: null,
	automation: {
		enabled: true, state: 'inconclusive', detail: 'No idea submitted.', tokens: null,
		task_id: null, model: 'Test reviewer', next_check: '2027-01-04T00:00:00Z',
		estimated_microusd: null, expires_at: null,
	},
	report,
};

describe('Autonomous investigations', () => {
	it('shows elapsed UTC days separately from evidence, with only confirmed task links', async () => {
		const view = render(InvestigationBoard, { props: { research, now } });
		expect(screen.getByText('2 of 7 UTC days elapsed')).toBeVisible();
		expect(screen.getByText('Two missing receipts.')).toBeVisible();
		expect(screen.getByText('No idea submitted.')).toBeVisible();
		expect(screen.queryByRole('link', { name: /Strategy Developer/ })).toBeNull();
		await view.rerender({ research: { ...research, automation: {
			...research.automation!, state: 'queued', detail: 'Validation queued.', task_id: 73,
		} } });
		expect(screen.getByRole('link', { name: /Strategy Developer/ })).toHaveAttribute(
			'href', '/tasks/T00073?returnTo=%2Fagents%3Ftab%3Dmissions'
		);
	});

	it('retains a saved conclusion after checks stop and removes all running clocks', () => {
		render(InvestigationBoard, { props: { now, research: {
			...research, active: false, investigating: false,
			report: { ...report, study: { ...study, state: 'unresolved', conclusion: 'Keep the portfolio unchanged.' } },
		} } });
		expect(screen.getByText('Saved')).toBeVisible();
		expect(screen.getByText('Keep the portfolio unchanged.')).toBeVisible();
		expect(screen.getByText('Suspended')).toBeVisible();
		expect(screen.queryByText(/Next check|UTC days elapsed|Scheduled Brain brief/)).toBeNull();
	});

	it('does not suggest that held or disabled work is running', async () => {
		const view = render(InvestigationBoard, { props: { now, research: { ...research, hold: 'Check overdue.' } } });
		expect(screen.getAllByText('On hold')).toHaveLength(2);
		expect(screen.queryByText(/Next check|UTC days elapsed|Scheduled Brain brief/)).toBeNull();
		await view.rerender({ research: { ...research, enabled: false } });
		expect(screen.queryByTestId('investigation-board')).toBeNull();
	});
});
