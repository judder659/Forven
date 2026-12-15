import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

const api = vi.hoisted(() => ({
	getApprovals: vi.fn(),
	approveApproval: vi.fn(),
	denyApproval: vi.fn(),
}));

vi.mock('$lib/api/forven', async (importOriginal) => ({
	...(await importOriginal<Record<string, unknown>>()),
	...api,
}));

import DecisionsPanel from '../lib/components/approvals/DecisionsPanel.svelte';

let target: HTMLElement;
let instance: ReturnType<typeof mount> | null = null;

async function flush(): Promise<void> {
	for (let i = 0; i < 4; i += 1) {
		await Promise.resolve();
		await new Promise((resolve) => setTimeout(resolve, 0));
	}
	flushSync();
}

function approval(overrides: Record<string, unknown>) {
	return {
		id: 1,
		approval_type: 'code_change',
		target_type: 'task',
		target_id: 't-1',
		requested_status: null,
		status: 'pending_approval',
		actor: 'brain',
		reason: 'Tighten the funding filter',
		payload: {},
		feedback: null,
		decision: null,
		error: null,
		owner: 'ceo',
		created_at: new Date().toISOString(),
		updated_at: new Date().toISOString(),
		decided_at: null,
		...overrides,
	};
}

async function render(rows: unknown[], props: { focusId?: number; showEmpty?: boolean } = {}): Promise<void> {
	api.getApprovals.mockResolvedValue(rows);
	target = document.createElement('div');
	document.body.appendChild(target);
	instance = mount(DecisionsPanel, { target, props });
	await flush();
}

function button(testid: string): HTMLButtonElement {
	return target.querySelector(`[data-testid="${testid}"]`) as HTMLButtonElement;
}

beforeEach(() => {
	api.approveApproval.mockResolvedValue({ ok: true, approval_id: 1, status: 'approved' });
	api.denyApproval.mockResolvedValue({ ok: true, approval_id: 1, status: 'denied' });
});

afterEach(() => {
	if (instance) unmount(instance);
	instance = null;
	target?.remove();
	vi.clearAllMocks();
});

describe('DecisionsPanel', () => {
	it('renders nothing when no decision is waiting', async () => {
		await render([]);
		expect(target.querySelector('[data-testid="decisions-panel"]')).toBeNull();
		expect(api.getApprovals).toHaveBeenCalledWith({ status: 'pending_approval', limit: 100 });
	});

	it('approves a code change inline and reloads the list', async () => {
		await render([approval({})]);
		expect(target.textContent).toContain('Code Change');
		expect(target.textContent).toContain('Tighten the funding filter');

		api.getApprovals.mockResolvedValue([]);
		button('decision-approve').click();
		await flush();

		expect(api.approveApproval).toHaveBeenCalledWith(1, expect.objectContaining({ actor: 'operator' }));
		expect(target.querySelector('[data-testid="decision-item"]')).toBeNull();
		expect(target.querySelector('[data-testid="decisions-message"]')).not.toBeNull();
	});

	it('names a live demotion request Move / Keep, and Keep asks for a reason', async () => {
		await render([
			approval({
				id: 7,
				approval_type: 'strategy_dethrone_recommendation',
				target_type: 'strategy',
				target_id: 'S01566',
				requested_status: 'paper',
				payload: { current_stage: 'live_graduated' },
			}),
		]);

		expect(button('decision-approve').textContent).toContain('Move to');
		expect(button('decision-deny').textContent).toContain('Keep');

		button('decision-deny').click();
		await flush();
		expect(api.denyApproval).not.toHaveBeenCalled();
		expect(target.textContent).toContain('Performing fine');
	});

	it('records a recommendation only and directs the operator to the probation checks', async () => {
		await render([
			approval({
				id: 27,
				approval_type: 'strategy_live_graduation_recommendation',
				target_type: 'strategy',
				target_id: 'S02000',
				requested_status: 'live_graduated',
				requires_go_live: false,
				reason: 'Review the current eligibility checks',
				payload: { executes_nothing: true, recommendation: { strategy_id: 'S02000', proposed_arm_usd: 123.45 } },
			}),
		], { focusId: 27 });
		expect(button('decision-approve').textContent).toContain('Record agreement');
		const card = target.querySelector('[data-testid="live-graduation-card"]')!;
		expect(card.textContent).toContain('Start probation');
		expect(card.textContent).toContain('$123.45');
		expect(card.querySelector('a')?.getAttribute('href')).toBe('/lab/strategy/S02000');
		expect(target.textContent).not.toMatch(/→ live|go live/i);
		api.approveApproval.mockResolvedValueOnce({ ok: true, approval_id: 27, status: 'approved' });
		api.getApprovals.mockResolvedValue([]);
		button('decision-approve').click();
		await flush();
		expect(api.approveApproval).toHaveBeenCalledWith(27, { actor: 'operator', reason: expect.any(String) });
		expect(target.textContent).toContain('Trading permissions and position limits are unchanged.');
	});

	it('sends a go-live approval through the typed GO LIVE dialog', async () => {
		await render([
			approval({
				id: 9,
				approval_type: 'strategy_promotion_approval',
				target_type: 'strategy',
				target_id: 'S02000',
				requested_status: 'live_graduated',
				requires_go_live: true,
			}),
		]);

		expect(button('decision-approve').textContent).toContain('Go live');
		button('decision-approve').click();
		await flush();

		expect(api.approveApproval).not.toHaveBeenCalled();
		expect(document.body.textContent).toContain('GO LIVE');
	});

	it('distinguishes missing requests from failed reads and offers a retry', async () => {
		api.getApprovals.mockRejectedValueOnce(new Error('Disconnected'));
		await render([], { focusId: 42 });
		expect(target.textContent).toContain('Disconnected');
		expect(target.textContent).not.toContain('No pending decisions');
		button('decisions-refresh').click();
		await flush();
		expect(target.textContent).toContain('Request #42 is no longer pending');
		expect(target.textContent).toContain('No pending decisions');
		expect(target.textContent).not.toContain('Disconnected');
	});

	it('finds and opens a focused request past the first page', async () => {
		api.getApprovals.mockResolvedValueOnce(Array.from({ length: 100 }, (_, index) => approval({ id: 200 - index })));
		await render([approval({ id: 42 })], { focusId: 42 });
		expect(api.getApprovals).toHaveBeenLastCalledWith({ status: 'pending_approval', limit: 100, offset: 100 });
		expect(target.querySelector('#decision-42 [aria-expanded]')?.getAttribute('aria-expanded')).toBe('true');
	});

	it('prevents duplicate and stale actions while the server settles a decision', async () => {
		let finish!: () => void;
		api.approveApproval.mockReturnValueOnce(new Promise((resolve) => { finish = () => resolve({ ok: false }); }));
		await render([approval({})]);
		button('decision-approve').click();
		button('decision-approve').click();
		expect(api.approveApproval).toHaveBeenCalledTimes(1);
		api.getApprovals.mockResolvedValue([]);
		finish();
		await flush();
		expect(target.textContent).toContain('did not confirm');
		expect(target.querySelector('[data-testid="decision-item"]')).toBeNull();
		expect(target.querySelector('[data-testid="decisions-message"]')).toBeNull();
	});

	it('closes an obsolete GO LIVE confirmation and disables decisions on stale rows', async () => {
		await render([approval({ id: 9, requested_status: 'live_graduated', requires_go_live: true })]);
		button('decision-approve').click();
		await flush();
		expect(document.body.textContent).toContain('GO LIVE');
		api.getApprovals.mockRejectedValueOnce(new Error('Connection lost'));
		button('decisions-refresh').click();
		await flush();
		expect(document.body.textContent).not.toContain('GO LIVE');
		expect(button('decision-approve').disabled).toBe(true);
		expect(button('decision-deny').disabled).toBe(true);
		expect(api.approveApproval).not.toHaveBeenCalled();
	});

	it('keeps overdue requests readable without a working confirm button', async () => {
		await render([approval({ expires_at: '2001-01-01T00:00:00Z' })]);
		expect(button('decision-approve').disabled).toBe(true);
		expect(button('decision-deny').disabled).toBe(true);
		expect(target.textContent).toContain('deadline passed');
	});
});
