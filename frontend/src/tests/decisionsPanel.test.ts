import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

const api = vi.hoisted(() => ({
	getApprovals: vi.fn(),
	approveApproval: vi.fn(),
	denyApproval: vi.fn(),
	getApprovalContext: vi.fn(),
	getSettings: vi.fn(),
}));
const heartbeat = vi.hoisted(() => vi.fn());

vi.mock('$lib/api/forven', async (importOriginal) => ({
	...(await importOriginal<Record<string, unknown>>()),
	...api,
}));
vi.mock('$lib/stores/heartbeat', () => ({ triggerHeartbeat: heartbeat }));

import DecisionsPanel from '../lib/components/approvals/DecisionsPanel.svelte';
import { ApiError } from '$lib/api/core';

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
	api.getApprovalContext.mockResolvedValue({ strategy_context: null });
	api.getSettings.mockResolvedValue({ hyperliquid_testnet: true, mainnet_armed: false });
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
		expect(heartbeat).toHaveBeenCalledOnce();
		expect(target.querySelector('[data-testid="decision-item"]')).toBeNull();
		expect(target.querySelector('[data-testid="decisions-message"]')).not.toBeNull();
	});

	it('opens and approves an enriched target-only task request with no stored payload', async () => {
		await render([approval({ approval_type: 'task_approval', target_id: '7', payload: null,
			linked_task: { id: 7, display_id: 'T00007', title: 'Review paper evidence', status: 'blocked', priority: 1 },
		})], { focusId: 1 });
		expect(target.querySelector('a.task-link')?.getAttribute('href')).toBe('/tasks/T00007?returnTo=%2Fagents');
		expect(target.textContent).toContain('Review paper evidence');
		api.getApprovals.mockResolvedValue([]);
		button('decision-approve').click();
		await flush();
		expect(api.approveApproval).toHaveBeenCalledExactlyOnceWith(1, expect.objectContaining({ actor: 'operator' }));
	});

	it('keeps an acknowledged denial out of stale queue reads without hiding other requests', async () => {
		const previous = approval({ approval_type: 'task_approval' });
		await render([previous]);
		const deny = button('decision-deny');
		let finish!: (value: unknown) => void;
		api.getApprovals
			.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockResolvedValueOnce([previous]);
		deny.click();
		deny.click();
		await flush();
		expect(api.denyApproval).toHaveBeenCalledOnce();
		expect(heartbeat).toHaveBeenCalledOnce();
		expect(target.querySelector('#decision-1')).toBeNull();
		finish(Array.from({ length: 100 }, (_, index) => approval({ id: index + 2 })));
		await flush();
		expect(api.getApprovals).toHaveBeenLastCalledWith({ status: 'pending_approval', limit: 100, offset: 100 });
		expect(target.querySelector('#decision-1')).toBeNull();
		expect(target.querySelector('#decision-2')).toBeVisible();
		expect(target.querySelector('[data-testid="decisions-message"]')).not.toBeNull();
	});

	it.each(['restored pending request', 'replacement with the same ID'] as const)(
		'shows the %s when the browser reconnects to the restored profile',
		async (scenario) => {
			const previous = approval({ approval_type: 'task_approval', target_id: '7', reason: 'Previous request' });
			const restored = scenario === 'restored pending request';
			await render([previous], { focusId: 1 });
			api.getApprovals.mockResolvedValueOnce(restored ? [] : [previous]);
			button('decision-deny').click();
			await flush();
			expect(api.denyApproval).toHaveBeenCalledOnce();
			expect(target.querySelector('#decision-1')).toBeNull();

			const incoming = restored ? previous : { ...previous, target_id: '42', reason: 'New pending request' };
			api.getApprovals.mockResolvedValue([incoming]);
			vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
			try {
				window.dispatchEvent(new Event('forven:reconnected'));
				await vi.advanceTimersByTimeAsync(1500);
				expect(api.getApprovals).toHaveBeenCalledTimes(3);
				expect(target.querySelector('#decision-1')).toHaveTextContent(String(incoming.reason));
				expect(button('decision-approve').disabled).toBe(false);
				expect(api.denyApproval).toHaveBeenCalledOnce();
			} finally {
				vi.useRealTimers();
			}
		},
	);

	it('clears private pending rows while verifying a refused action', async () => {
		const row = approval({});
		await render([row]);
		let finish!: (value: unknown) => void;
		api.denyApproval.mockRejectedValueOnce(new ApiError(403, 'Operator access withdrawn'));
		api.getApprovals.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
		button('decision-deny').click();
		await flush();
		expect(target.textContent).not.toContain('Tighten the funding filter');
		expect(target.textContent).toContain('Operator access withdrawn');
		finish([row]);
		await flush();
		expect(target.textContent).toContain('Operator access withdrawn');
		expect(target.textContent).toContain('Tighten the funding filter');
		expect(heartbeat).not.toHaveBeenCalled();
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
		expect(button('go-live-confirm').disabled).toBe(true);
		api.approveApproval.mockResolvedValueOnce({ ok: true, approval_id: 9, status: 'approved' });
		api.getApprovals.mockResolvedValue([]);
		const input = target.querySelector('[data-testid="go-live-phrase"]') as HTMLInputElement;
		input.value = 'GO LIVE';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		flushSync();
		button('go-live-confirm').click();
		await flush();
		expect(api.approveApproval).toHaveBeenCalledOnce();
		expect(api.approveApproval).toHaveBeenCalledWith(9, expect.objectContaining({
			confirm: 'GO LIVE', live_notional_ceiling_usd: 1000
		}));
	});

	it.each(['offline', 'unconfirmed'] as const)('blocks a live approval until fresh exchange settings can be read (%s)', async (reason) => {
		if (reason === 'offline') api.getSettings.mockRejectedValueOnce(new ApiError(503, 'Forven is reconnecting'));
		else api.getSettings.mockResolvedValueOnce({ hyperliquid_testnet: true, mainnet_armed: true, risk_effective: { on_mainnet: null } });
		await render([approval({ id: 9, target_id: 'S02000', requested_status: 'live_graduated', requires_go_live: true })]);
		button('decision-approve').click();
		await flush();
		const input = target.querySelector('[data-testid="go-live-phrase"]') as HTMLInputElement;
		input.value = 'GO LIVE';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		flushSync();
		expect(button('go-live-confirm').disabled).toBe(true);
		input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
		expect(api.approveApproval).not.toHaveBeenCalled();
		expect(target.textContent).toContain('Could not verify the exchange settings.');
		expect(target.querySelector('[data-testid="go-live-network"]')?.textContent).toContain('Unavailable');
		[...target.querySelectorAll('button')].find(item => item.textContent?.trim() === 'Retry exchange settings')!.click();
		await flush();
		expect(target.querySelector('[data-testid="go-live-network"]')?.textContent).toContain('Testnet');
		expect(button('go-live-confirm').disabled).toBe(true);
		expect(input.value).toBe('');
	});

	it('ignores a previous network read after reconnect', async () => {
		let finishOld!: (settings: unknown) => void;
		api.getSettings.mockReturnValueOnce(new Promise(resolve => { finishOld = resolve; }));
		await render([approval({ id: 9, target_id: 'S02000', requested_status: 'live_graduated', requires_go_live: true })]);
		button('decision-approve').click();
		await flush();
		window.dispatchEvent(new Event('forven:disconnected'));
		window.dispatchEvent(new Event('forven:reconnected'));
		await flush();
		finishOld({ hyperliquid_testnet: false, mainnet_armed: true });
		await flush();
		expect(target.querySelector('[data-testid="go-live-network"]')?.textContent).toContain('Testnet');
		expect(api.approveApproval).not.toHaveBeenCalled();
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

	it('does not report approval while the server still reports a pending request', async () => {
		api.approveApproval.mockResolvedValueOnce({ ok: true, approval_id: 1, status: 'pending_approval' });
		await render([approval({})]);
		button('decision-approve').click();
		await flush();
		expect(target.textContent).toContain('did not confirm this decision');
		expect(target.querySelector('[data-testid="decision-item"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="decisions-message"]')).toBeNull();
	});

	it('blocks decisions during verification and removes cached details when access is withdrawn', async () => {
		let denyRead!: () => void;
		await render([approval({})]);
		api.getApprovals.mockReturnValueOnce(new Promise((_, reject) => {
			denyRead = () => reject(new ApiError(403, 'Access revoked'));
		}));
		button('decisions-refresh').click();
		await flush();
		expect(button('decision-approve').disabled).toBe(true);
		expect(button('decision-deny').disabled).toBe(true);
		button('decision-approve').click();
		denyRead();
		await flush();
		expect(target.textContent).toContain('Access revoked');
		expect(target.textContent).not.toContain('Tighten the funding filter');
		expect(api.approveApproval).not.toHaveBeenCalled();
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

	it('discards a denial reason if a refresh changes the request under review', async () => {
		const row = approval({
			id: 7, approval_type: 'strategy_dethrone_recommendation', target_type: 'strategy',
			target_id: 'S01566', requested_status: 'paper',
		});
		await render([row]);
		button('decision-deny').click();
		await flush();
		(target.querySelector('[data-testid="deny-reason-picker"] button') as HTMLButtonElement).click();
		api.getApprovals.mockResolvedValue([{
			...row, reason: 'New evidence after review', updated_at: '2026-02-01T00:00:00Z',
		}]);
		button('decisions-refresh').click();
		await flush();
		expect(target.querySelector('[data-testid="deny-reason-picker"]')).toBeNull();
		expect(target.textContent).toContain('Review the updated list before confirming');
		expect(api.denyApproval).not.toHaveBeenCalled();
	});

	it('keeps overdue requests readable without a working confirm button', async () => {
		await render([approval({ expires_at: '2001-01-01T00:00:00Z' })]);
		expect(button('decision-approve').disabled).toBe(true);
		expect(button('decision-deny').disabled).toBe(true);
		expect(target.textContent).toContain('deadline passed');
	});
});
