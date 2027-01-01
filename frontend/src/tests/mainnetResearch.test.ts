import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, ApiOutcomeUnknownError, fetchApi } from '$lib/api/core';
import type { MainnetResearchStatus, MainnetStudy } from '$lib/api/mainnetResearch';
import MainnetResearch from '$lib/components/agents/MainnetResearch.svelte';

vi.mock('$lib/api/core', async original => ({
	...await original<typeof import('$lib/api/core')>(), fetchApi: vi.fn(),
}));

const request = vi.mocked(fetchApi);
const path = '/research/mainnet';
const off: MainnetResearchStatus = {
	enabled: true, active: false, pending: false, version: 2, start_context: 'opaque-1', expires_at: null, hold: null,
	last_check: null, next_check: null, report: null, previous: null,
};
const active: MainnetResearchStatus = {
	...off, active: true, version: 3, expires_at: '2099-04-15T00:00:00Z', next_check: '2099-04-01T00:01:00Z',
};
const report = {
	start: '2026-12-16T01:00:00Z', end: '2026-12-23T01:00:00Z',
	live_verified: 0, live_unverified: 2, paper_members: null,
	findings: [{ key: 'gap', title: 'Coverage gap', evidence: 'Missing this week', action: 'Review evidence', repeated: true }],
};
const button = (name: string) => screen.getByRole('button', { name });
const click = (name: string) => fireEvent.click(button(name));
const post = (action: string, expected_version: number, start_context?: string) => [path, {
	method: 'POST', body: JSON.stringify({ action, expected_version, start_context }),
}];

afterEach(() => {
	cleanup();
	request.mockReset();
});

describe('Mainnet research', () => {
	it.each([null, 401, 403, 404])('stays hidden for off, denied or unsupported hosts (%s)', async code => {
		if (code) request.mockRejectedValue(new ApiError(code, 'private'));
		else request.mockResolvedValue({ ...off, enabled: false });
		const { container } = render(MainnetResearch);
		await waitFor(() => expect(request).toHaveBeenCalledExactlyOnceWith(path, { cache: 'no-store' }));
		expect(container.textContent).toBe('');
	});

	it('requires a confirmed local read-only grant and uses each returned version for the next action', async () => {
		request.mockResolvedValueOnce(off).mockResolvedValueOnce({ ...active, pending: true })
			.mockResolvedValueOnce({ ...active, last_check: report.end })
			.mockResolvedValueOnce({ ...active, pending: true, version: 4 })
			.mockResolvedValueOnce({ ...off, version: 5 })
			.mockResolvedValueOnce({ ...off, version: 5, start_context: 'opaque-2' });
		const { component } = render(MainnetResearch);
		await screen.findByText('Start research');
		await click('Start research');
		const dialog = screen.getByRole('dialog');
		expect(dialog).toHaveTextContent('Daily for 14 days in Full Auto');
		expect(dialog).toHaveTextContent('Within one minute');
		expect(dialog).toHaveTextContent('without model calls');
		expect(dialog).toHaveTextContent('cannot place orders, promote strategies or change settings');
		await click('Cancel');
		expect(request).toHaveBeenCalledTimes(1);
		await click('Start research');
		await click('Start daily checks');
		expect(request).toHaveBeenNthCalledWith(2, ...post('start', 2, 'opaque-1'));
		expect(await screen.findByText('Daily checks on')).toBeVisible();
		expect(screen.getByText(/First check pending/)).toBeVisible();
		expect(button('Check pending')).toBeDisabled();
		expect(button('Stop checks')).toBeEnabled();
		await component.refresh();
		expect(screen.getByText(/Last check/)).toHaveTextContent('Next 2099-04-01 00:01:00 UTC');
		await click('Check now');
		expect(request).toHaveBeenNthCalledWith(4, ...post('check', 3));
		expect(await screen.findByText('Check pending')).toBeDisabled();
		await click('Stop checks');
		expect(request).toHaveBeenNthCalledWith(5, ...post('stop', 4));
		expect(await screen.findByText('Off')).toBeVisible();
		expect(request).toHaveBeenNthCalledWith(6, path, { cache: 'no-store' });
	});

	it.each([null, '', undefined])('does not offer Start without a context (%s)', async start_context => {
		request.mockResolvedValueOnce({ ...off, start_context });
		render(MainnetResearch);
		await screen.findByText('Off');
		expect(screen.queryByText('Start research')).toBeNull();
		expect(request).toHaveBeenCalledTimes(1);
	});

	it('binds Start to the version and opaque context reviewed when the dialog opened', async () => {
		const current = { ...off, version: 7, start_context: 'opaque/2' };
		request.mockResolvedValueOnce(off).mockResolvedValueOnce(current).mockRejectedValueOnce(new ApiError(409, 'private'));
		const { component, container } = render(MainnetResearch);
		await screen.findByText('Start research');
		await component.refresh();
		await click('Start research');
		expect(container.textContent).not.toContain('opaque');
		current.version = 8;
		current.start_context = 'replaced';
		await click('Start daily checks');
		expect(request).toHaveBeenNthCalledWith(3, ...post('start', 7, 'opaque/2'));
		await screen.findByText('Status unknown');
		expect(screen.queryByText('Start research')).toBeNull();
	});

	it('serializes requests and never replays a start after a lost reply', async () => {
		let loseReply!: (reason: Error) => void;
		request.mockResolvedValueOnce(off)
			.mockReturnValueOnce(new Promise((_, reject) => { loseReply = reject; }))
			.mockResolvedValueOnce(active);
		const { component } = render(MainnetResearch);
		await screen.findByText('Start research');
		await click('Start research');
		await component.refresh();
		expect(request).toHaveBeenCalledTimes(1);
		await click('Start daily checks');
		expect(button('Working…')).toBeDisabled();
		await component.refresh();
		expect(request).toHaveBeenCalledTimes(2);
		loseReply(new ApiOutcomeUnknownError('POST', path));
		await screen.findByText('Status unknown');
		expect(screen.queryByText('Start research')).toBeNull();
		await click('Refresh status');
		await screen.findByText('Stop checks');
		expect(request).toHaveBeenCalledTimes(3);
		expect(request).toHaveBeenLastCalledWith(path, { cache: 'no-store' });
	});

	it('shows both evidence windows, distinguishes missing from zero and clears the panel on lost access', async () => {
		request.mockResolvedValueOnce({
			...active, report, previous: { ...report, start: '2026-12-09T01:00:00Z', end: report.start, findings: [] },
		}).mockRejectedValueOnce(new ApiError(403, 'private'));
		const { container } = render(MainnetResearch);
		await fireEvent.click(await screen.findByText(/View evidence/));
		expect(screen.getByText(/Coverage gap/)).toHaveTextContent('Repeated');
		expect(screen.getByText('Missing this week')).toBeVisible();
		expect(screen.getByText(/Suggested next step/)).toHaveTextContent('Review evidence');
		expect(screen.getByText(/Previous · 2026-12-09/)).toBeVisible();
		expect(screen.getByText('No findings for this period.')).toBeVisible();
		expect(screen.getAllByText(/Verified live closes 0 · Unverified live closes 2 · Paper strategies Unconfirmed/)).toHaveLength(2);
		await click('Check now');
		await waitFor(() => expect(container.textContent).toBe(''));
	});

	it('keeps Stop available on profile drift while preventing a new grant or inactive scan', async () => {
		request.mockResolvedValueOnce({ ...active, active: false, hold: 'Profile changed.' })
			.mockResolvedValueOnce({ ...off, hold: 'Full Auto required.' });
		render(MainnetResearch);
		await screen.findByText('Profile changed.');
		expect(screen.queryByText('Check now')).toBeNull();
		expect(screen.queryByText('Start research')).toBeNull();
		await click('Stop checks');
		expect(request).toHaveBeenNthCalledWith(2, ...post('stop', 3));
		await screen.findByText('Full Auto required.');
		expect(screen.queryByRole('button')).toBeNull();
	});

	it.each([new ApiError(409, 'private'), new ApiOutcomeUnknownError('POST', path)])('refreshes state without replaying a failed check (%s)', async error => {
		request.mockResolvedValueOnce({ ...active, hold: 'Check failed.' }).mockRejectedValueOnce(error).mockResolvedValueOnce(off);
		const { container } = render(MainnetResearch);
		await screen.findByText('Check failed.');
		await click('Check now');
		await screen.findByText('Status unknown');
		expect(container.textContent).not.toContain('private');
		expect(screen.queryByText('Check now')).toBeNull();
		await click('Refresh status');
		await screen.findByText('Off');
		expect(request).toHaveBeenCalledTimes(3);
		expect(request).toHaveBeenLastCalledWith(path, { cache: 'no-store' });
	});
});

const investigation: MainnetStudy = {
	key: 'paper:overlap:S1:S2', title: 'Two strategies overlap',
	control: 'Keep both strategies', test: 'Replay with each position omitted',
	started_at: '2026-12-23T12:34:00Z', due_at: '2026-12-31T00:00:00Z',
	evidence_digest: 'private-digest', state: 'waiting',
	evidence: '14 matched half-days in both weeks', conclusion: 'Follow-up in progress', options: [],
};

describe('Native paper investigations', () => {
	it('offers separate scopes and never widens an observation grant', async () => {
		request.mockResolvedValueOnce({ ...off, investigating: false }).mockResolvedValueOnce({ ...active, investigating: false });
		render(MainnetResearch);
		await screen.findByText('Observe only');
		await click('Investigate');
		await click('Cancel');
		expect(request).toHaveBeenCalledTimes(1);
		await click('Observe only');
		expect(screen.getByRole('dialog')).toHaveTextContent('Read-only, local data');
		await click('Start daily checks');
		expect(request).toHaveBeenNthCalledWith(2, ...post('start', 2, 'opaque-1'));
		await screen.findByText('Daily checks on');
		expect(screen.queryByText('Investigate')).toBeNull();
		expect(screen.queryByText(/Scheduled Brain summaries/)).toBeNull();
	});

	it('confirms daily comparisons, the follow-up and scheduled Brain context on an eligible host', async () => {
		const current = { ...off, investigating: false };
		request.mockResolvedValueOnce(current)
			.mockResolvedValueOnce({ ...active, investigating: true, report: { ...report, study: investigation } });
		const { component } = render(MainnetResearch);
		await screen.findByText('Investigate');
		await click('Investigate');
		const dialog = screen.getByRole('dialog');
		expect(dialog).toHaveTextContent('Daily for 14 days in Full Auto');
		expect(dialog).toHaveTextContent('One study · Seven new UTC days');
		expect(dialog).toHaveTextContent('one recurring paper issue, high paper turnover or a gap in live receipts or paper measurements');
		expect(dialog).toHaveTextContent('your configured model during scheduled Brain cycles');
		expect(dialog).toHaveTextContent('no model calls or permission to place orders, promote strategies or change settings');
		current.start_context = 'replacement';
		current.version = 5;
		await component.refresh();
		expect(request).toHaveBeenCalledTimes(1);
		await click('Start investigations');
		await screen.findByText('Investigations on');
		expect(request).toHaveBeenNthCalledWith(2, ...post('investigate', 2, 'opaque-1'));
		expect(screen.getByText(/Waiting for a fresh week/)).toHaveTextContent('2026-12-31');
		expect(screen.queryByText('Investigate')).toBeNull();
		expect(button('Stop checks')).toBeEnabled();
	});

	it.each([off, { ...off, investigating: false, start_context: null }, { ...active, investigating: false }])(
		'does not expose investigations on an older host, without a context or during checks (%s)', async status => {
			request.mockResolvedValueOnce(status);
			render(MainnetResearch);
			await screen.findByRole('status');
			expect(screen.queryByRole('button', { name: 'Investigate' })).toBeNull();
		},
	);

	it('distinguishes the comparison weeks and shows an advisory review without a trading action', async () => {
		request.mockResolvedValueOnce({ ...active, investigating: true, report: { ...report, study: {
			...investigation, state: 'persisted', conclusion: 'Seek review', options: [
				{ remove: ['S1'], deltas: [0.02, 0.005, 0.001], minimum_without_one_day: 0.0005,
					drawdown_change_max: -0.01, lost_coverage: [], review: true },
				{ remove: ['S1', 'S2'], deltas: [0, -0.02, -0.03], minimum_without_one_day: -0.05,
					drawdown_change_max: 0.01, lost_coverage: ['BTC'], review: false },
			],
		} } });
		const { container } = render(MainnetResearch);
		await fireEvent.click(await screen.findByText(/Paper study · Two strategies overlap/));
		expect(screen.getByText('Keep both strategies')).toBeVisible();
		expect(screen.getByText('Replay with each position omitted')).toBeVisible();
		expect(screen.getByText('14 matched half-days in both weeks')).toBeVisible();
		expect(screen.getByText('Week 1 +2.00 pp')).toBeVisible();
		expect(screen.getByText('Week 2 +0.50 pp')).toBeVisible();
		expect(screen.getByText('Follow-up +0.10 pp')).toBeVisible();
		expect(screen.getByText(/Lowest change with one day omitted -5.00 pp/)).toHaveTextContent('Coverage lost BTC');
		expect(screen.getAllByText(/Candidate for independent review/)).toHaveLength(1);
		expect(screen.getByRole('link', { name: 'S2' })).toHaveAttribute('href', '/lab/strategy/S2');
		expect(screen.getByRole('link', { name: 'View operations' })).toHaveAttribute('href', '/pipeline');
		expect(screen.getAllByRole('button').map(item => item.textContent)).toEqual(['Check now', 'Stop checks']);
		expect(container.textContent).not.toContain('private-digest');
	});

	it('shows saved results after revocation and hides them after a failed refresh', async () => {
		request.mockResolvedValueOnce({ ...off, investigating: false,
			report: { ...report, study: { ...investigation, state: 'not_repeated' } },
			previous: { ...report, study: { ...investigation, state: 'unresolved' } },
		}).mockRejectedValueOnce(new Error('private'));
		const { component, container } = render(MainnetResearch);
		await fireEvent.click(await screen.findByText(/View evidence/));
		expect(screen.getAllByText(/Saved paper study/)).toHaveLength(2);
		expect(screen.getByText(/Issue did not repeat/)).toBeVisible();
		expect(screen.getByText(/Inconclusive/)).toBeVisible();
		await component.refresh();
		expect(container.textContent).not.toContain('overlap');
		expect(container.textContent).not.toContain('private');
		expect(screen.queryByText('Investigate')).toBeNull();
	});
});

describe('Coverage investigations', () => {
	const receiptStudy = {
		...investigation, key: 'live:receipts', title: 'Check mainnet receipt coverage',
		control: '3 of 4 matched closes', test: 'Check for 100% receipt coverage',
		conclusion: 'Review the underlying records', evidence: 'Only 4 of 6 had receipts', state: 'persisted',
	};
	it('distinguishes live receipts from strategy outcomes and explains ledger limits on demand', async () => {
		request.mockResolvedValueOnce({ ...active, investigating: true, report: { ...report, study: receiptStudy } });
		render(MainnetResearch);
		await fireEvent.click(await screen.findByText(/Receipt study · Check mainnet receipt coverage/));
		expect(screen.getByText(/Coverage still incomplete/)).toBeVisible();
		expect(screen.getByText(/verified receipts for matched live closes/)).toBeVisible();
		expect(screen.queryByText(/Issue repeated|Paper study|View operations/)).toBeNull();
		await fireEvent.click(screen.getByText(/View evidence/));
		await fireEvent.click(screen.getByText('How coverage is measured'));
		expect(screen.getByText(/200,000 ledger rows/)).toHaveTextContent('8,192 live rows, 512 matched closes and 64 paper strategies');
		expect(screen.getByText(/up to 10 findings/)).toBeVisible();
		expect(screen.getByText(/archived receipts/)).toBeVisible();
	});

	it('keeps saved receipt and paper controls distinct and labels a successful coverage check', async () => {
		request.mockResolvedValueOnce({
			...off, investigating: false, previous: { ...report, study: receiptStudy },
			report: { ...report, study: {
				...receiptStudy, key: 'paper:coverage', title: 'Check paper measurement coverage',
				state: 'not_repeated', evidence: '6 of 6 complete', conclusion: 'This sample met the coverage target.',
			} },
		});
		render(MainnetResearch);
		await fireEvent.click(await screen.findByText(/Saved paper coverage study/));
		expect(screen.getByText(/Coverage target met/)).toBeVisible();
		expect(screen.getByText(/complete paper measurements for the same strategies/)).toBeVisible();
		await fireEvent.click(screen.getByText(/View evidence/));
		expect(screen.getByText(/Saved receipt study/)).toBeVisible();
		expect(screen.queryByText(/Issue did not repeat/)).toBeNull();
	});
});

describe('Mainnet strategy discovery', () => {
	const ready = {
		...active, investigating: true, automation_context: 'specific-to-discovery',
		automation: {
			enabled: false, state: 'ready', detail: 'Local data available', task_id: null,
			model: 'gpt-6.2-sol', tokens: null, estimated_microusd: null, next_check: null, expires_at: null,
		},
	} satisfies MainnetResearchStatus;
	const running = {
		...ready, version: 4, automation_context: null,
		automation: {
			...ready.automation, enabled: true, state: 'review_complete', detail: 'Comparison reviewed',
			task_id: 42, tokens: 1234, estimated_microusd: 14560,
			next_check: '2099-04-08T00:00:00Z', expires_at: '2099-05-01T00:00:00Z',
		},
	};

	it('requires separate confirmation for the current investigation and disarms without stopping observations', async () => {
		request.mockResolvedValueOnce(ready).mockResolvedValueOnce(running).mockResolvedValueOnce({ ...ready, version: 5 });
		const { component, container } = render(MainnetResearch);
		await fireEvent.click(await screen.findByRole('button', { name: 'Enable discovery' }));
		const dialog = screen.getByRole('dialog');
		for (const copy of ['Current investigation', 'Full Auto', 'BTC 4h', 'one blinded review per week',
			'OpenAI OAuth', 'GPT-6.2 Sol', 'revision may change', 'cost estimates', 'normal strategy creation and validation',
			'cannot trade, promote strategies or change settings', 'stops future discovery']) {
			expect(dialog).toHaveTextContent(copy);
		}
		await component.refresh();
		await click('Cancel');
		expect(request).toHaveBeenCalledTimes(1);
		await click('Enable discovery');
		await click('Confirm discovery');
		expect(request).toHaveBeenLastCalledWith(...post('automate', 3, 'specific-to-discovery'));
		expect(await screen.findByText('Strategy discovery · On')).toBeVisible();
		expect(container).toHaveTextContent('Review complete · Comparison reviewed');
		expect(container).toHaveTextContent('Tokens 1,234 · Estimated cost $0.01456');
		expect(container).toHaveTextContent('Rolling checks');
		expect(container).toHaveTextContent('Next 2099-04-08 00:00:00 UTC');
		expect(container).toHaveTextContent('Discovery expires 2099-05-01 00:00:00 UTC');
		expect(container).not.toHaveTextContent('specific-to-discovery');
		await click('Disable discovery');
		expect(request).toHaveBeenLastCalledWith(...post('disarm', 4));
		expect(await screen.findByText('Strategy discovery · Off')).toBeVisible();
		expect(screen.getByRole('status')).toHaveTextContent('Investigations on');
		expect(container).toHaveTextContent('Expires 2099-04-15');
	});

	it.each([
		{ active: false }, { investigating: false }, { hold: 'Waiting' }, { pending: true },
		{ automation_context: null }, { automation: { ...ready.automation, model: 'different-model' } },
	])('never falls back to ordinary observation authority (%o)', async override => {
		request.mockResolvedValueOnce({ ...ready, ...override });
		render(MainnetResearch);
		await screen.findByRole('status');
		expect(screen.queryByRole('button', { name: 'Enable discovery' })).toBeNull();
		expect(request).toHaveBeenCalledTimes(1);
	});

	it('keeps disarm available during a hold and distinguishes unknown usage from zero cost', async () => {
		request.mockResolvedValueOnce({
			...running, active: false, investigating: false, hold: 'Suspended',
			automation: { ...running.automation, tokens: null, estimated_microusd: 0 },
		}).mockResolvedValueOnce(off);
		render(MainnetResearch);
		expect(await screen.findByText(/Tokens Unconfirmed/)).toHaveTextContent('Estimated cost $0.00');
		await click('Disable discovery');
		expect(request).toHaveBeenLastCalledWith(...post('disarm', 4));
	});

	it('requires a new confirmation after a stale discovery authorization', async () => {
		request.mockResolvedValueOnce(ready).mockRejectedValueOnce(new ApiError(409, 'private'))
			.mockResolvedValueOnce({ ...ready, version: 7, automation_context: 'fresh' }).mockResolvedValueOnce(running);
		render(MainnetResearch);
		await fireEvent.click(await screen.findByRole('button', { name: 'Enable discovery' }));
		await click('Confirm discovery');
		await fireEvent.click(await screen.findByRole('button', { name: 'Refresh status' }));
		await click('Enable discovery');
		expect(request).toHaveBeenCalledTimes(3);
		await click('Confirm discovery');
		expect(request).toHaveBeenLastCalledWith(...post('automate', 7, 'fresh'));
	});
});
