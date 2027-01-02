import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import ProprVenue from '$lib/components/propr/ProprVenue.svelte';
import type { ProprOverview } from '$lib/api/propr';

const api = vi.hoisted(() => ({ cancelProprOrder: vi.fn(), closeProprPosition: vi.fn() }));
vi.mock('$lib/api/propr', () => api);

function snapshot(): ProprOverview {
	return {
		status: {
			enabled: true, connected: true, api_key_configured: true, account_type: 'funded',
			account_id: 'fixture-account-1234', attempt_id: 'attempt-1', orders_allowed: false,
			credential_revision: 'revision-A',
			allow_live: false, closes_allowed: true,
		},
		positions: [{
			positionId: 'p1', asset: 'BTC', szi: '-0.00003125', entryPrice: '70100.123456', review_snapshot: 'a'.repeat(64),
			markPrice: '70400.45678', liquidationPrice: '71990.5', unrealizedPnl: '-0.003',
		}],
		orders: [
			{ orderId: 's-1', asset: 'BTC', type: 'stop_market', status: 'partially_filled', side: 'buy',
				price: '72000', triggerPrice: '71500.123', quantity: '0.00003125', reduceOnly: true },
			{ orderId: 'settled', asset: 'ETH', type: 'limit', status: 'filled' },
		],
		trades: [{ asset: 'SHIB', type: 'open', side: 'buy', price: '0.00000001235', fee: '0.000002',
			quantity: '100', executedAt: '2026-01-05T10:11:12Z', realizedPnl: 0 }],
		attempts: [], challenges: [],
	};
}

function view(overview = snapshot(), stale = false) {
	const refresh = vi.fn();
	const retry = vi.fn();
	const rendered = render(ProprVenue, { props: { overview, stale, refresh, retry } });
	return { ...rendered, overview, refresh, retry };
}

const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement;
const confirm = () => screen.getByTestId('confirm-dialog-go') as HTMLButtonElement;
const table = (name: string) => within(screen.getByRole('table', { name }));

beforeEach(() => { api.closeProprPosition.mockReset(); api.cancelProprOrder.mockReset(); });
afterEach(() => cleanup());

describe('Propr venue snapshot', () => {
	it('reads the existing snapshot only, preserving small prices, signed P&L, fees, zeroes and venue dates', () => {
		const { refresh, retry } = view();
		expect(table('Positions').getByText('70,100.123456')).toBeTruthy();
		expect(table('Positions').getByText('−$0.003')).toBeTruthy();
		expect(table('Recent trades').getByText('0.00000001235')).toBeTruthy();
		expect(table('Recent trades').getByText('0.000002')).toBeTruthy();
		expect(table('Recent trades').getByText(/10:11:12/)).toBeTruthy();
		expect(table('Recent trades').getByText('$0.00')).toBeTruthy();
		expect(table('Open orders').getByText('72,000 · Trigger 71,500.123')).toBeTruthy();
		expect(table('Open orders').queryByText('ETH')).toBeNull();
		expect(refresh).not.toHaveBeenCalled();
		expect(retry).not.toHaveBeenCalled();
		expect(api.closeProprPosition).not.toHaveBeenCalled();
		expect(api.cancelProprOrder).not.toHaveBeenCalled();
	});

	it('distinguishes empty lists, unreadable sections and private upstream errors, with isolated retry', async () => {
		const ov = snapshot();
		ov.positions = null;
		ov.orders = [];
		ov.errors = { trades: 'private upstream detail' };
		const { retry } = view(ov);
		expect(screen.getByText(/Positions unavailable/)).toBeTruthy();
		expect(screen.getByText(/No open orders in the latest/)).toBeTruthy();
		expect(screen.queryByText(/No open positions/)).toBeNull();
		expect(screen.queryByText(/private upstream/)).toBeNull();
		await fireEvent.click(button('Retry positions'));
		await fireEvent.click(button('Retry recent trades'));
		expect(retry).toHaveBeenCalledTimes(2);
	});

	it('limits initial trade rows without truncating the response', async () => {
		const ov = snapshot();
		ov.trades = Array.from({ length: 26 }, (_, i) => ({ asset: `A${i}` }));
		view(ov);
		expect(table('Recent trades').getAllByRole('row')).toHaveLength(13);
		await fireEvent.click(button('Show more'));
		await fireEvent.click(button('Show more'));
		expect(table('Recent trades').getByText('A25')).toBeTruthy();
		await fireEvent.click(button('Show fewer'));
		expect(table('Recent trades').queryByText('A25')).toBeNull();
		expect(ov.trades).toHaveLength(26);
	});
});

describe('Propr operator review', () => {
	it('uses the signed fallback for both display and reduce-only close, independent of permission to open', async () => {
		const { refresh, rerender } = view();
		expect(table('Positions').getByText('Short')).toBeTruthy();
		await fireEvent.click(button('Close position'));
		const dialog = screen.getByRole('dialog');
		expect(dialog.textContent).toContain('Close BTC short?');
		expect(dialog.textContent).toContain('0.00003125');
		expect(dialog.textContent).toContain('…1234');
		expect(dialog.textContent).not.toContain('fixture-account');
		expect(api.closeProprPosition).not.toHaveBeenCalled();
		api.closeProprPosition.mockResolvedValue({ ok: true, result: { filled_size: '0.00001', exit_price: '70121.5' } });
		await fireEvent.click(confirm());
		expect(api.closeProprPosition).toHaveBeenCalledWith('BTC', 'short', 0.00003125, {
			account_id: 'fixture-account-1234', attempt_id: 'attempt-1', credential_revision: 'revision-A', snapshot: 'a'.repeat(64)
		});
		expect(screen.getByText(/Partial fill/)).toBeTruthy();
		expect(button('Close position').disabled).toBe(true);
		expect(refresh).toHaveBeenCalledOnce();
		await rerender({ overview: snapshot() });
		expect(button('Close position').disabled).toBe(false);
	});

	it('prefers an explicit side over positive unsigned volume, and honours dismissal', async () => {
		const ov = snapshot();
		ov.positions = [{ coin: 'ETH', positionSide: 'SHORT', quantity: '2' }];
		view(ov);
		await fireEvent.click(button('Close position'));
		expect(screen.getByText('Close ETH short?')).toBeTruthy();
		await fireEvent.click(button('Cancel'));
		expect(api.closeProprPosition).not.toHaveBeenCalled();
	});

	it('rejects missing identities, path segments and nonpositive or invalid sizes before review', () => {
		const ov = snapshot();
		ov.positions = [{ size: 1 }, ...[0, false, 'nan', 'Infinity', {}].map((quantity) => ({ asset: 'BTC', quantity }))];
		ov.orders = [undefined, '.', '..', 'bad/id', '—'].map((id) => ({ id, status: 'open' }));
		view(ov);
		expect(screen.queryByText('Close position')).toBeNull();
		expect(screen.queryByText('Cancel order')).toBeNull();
		expect(screen.getAllByText('Incomplete details. Check Propr.')).toHaveLength(11);
	});

	it('keeps unknown orders visible without offering unsafe cancellation or rounding a numeric ID', () => {
		const ov = snapshot();
		ov.orders = [{ asset: 'ETH', status: 'unrecognized', id: 'order-1' },
			{ asset: 'BTC', status: 'pending', id: Number.MAX_SAFE_INTEGER + 1 }];
		view(ov);
		expect(table('Open orders').getByText('Unverified')).toBeTruthy();
		expect(table('Open orders').getByText('Pending')).toBeTruthy();
		expect(screen.queryByText('Cancel order')).toBeNull();
		expect(screen.queryByText(/No open orders/)).toBeNull();
	});

	it('retains a confirmed receipt when the subsequent snapshot fails without retrying cancellation', async () => {
		const { refresh, retry } = view();
		refresh.mockRejectedValueOnce(new Error('private failure'));
		api.cancelProprOrder.mockResolvedValue({ ok: true, result: { cancelled: true, order_id: 's-1' } });
		await fireEvent.click(button('Cancel order'));
		await fireEvent.click(confirm());
		expect(await screen.findByText(/Cancellation confirmed.*did not refresh/)).toBeTruthy();
		expect(screen.queryByText(/private failure/)).toBeNull();
		expect(button('Cancel order').disabled).toBe(true);
		await fireEvent.click(button('Refresh venue'));
		expect(retry).toHaveBeenCalledOnce();
		expect(api.cancelProprOrder).toHaveBeenCalledOnce();
	});

	it.each([{ filled_size: '0' }, { filled_size: '0.00003125', close_price: 50 },
		{ filled_size: '0.00003125', account_id: 'another', exit_price: 100 }])(
		'never reports an invalid or foreign fill as confirmed (%j)', async (result) => {
			view();
			api.closeProprPosition.mockResolvedValue({ ok: true, result });
			await fireEvent.click(button('Close position'));
			await fireEvent.click(confirm());
			expect(screen.getByText(/outcome is unconfirmed/)).toBeTruthy();
			expect(screen.queryByText(/Fill reported|Partial fill/)).toBeNull();
		}
	);

	it('requires an explicit cancellation and reports an order that was already filled or cancelled', async () => {
		const { refresh } = view();
		await fireEvent.click(button('Cancel order'));
		expect(screen.getByText(/reduce-only order/)).toBeTruthy();
		expect(screen.getByTestId('confirm-dialog-rows').textContent).toContain('s-1');
		expect(screen.getByTestId('confirm-dialog-rows').textContent).toContain('Partially filled');
		expect(api.cancelProprOrder).not.toHaveBeenCalled();
		api.cancelProprOrder.mockResolvedValue({ ok: true, result: { cancelled: false, already_filled_or_cancelled: true } });
		await fireEvent.click(confirm());
		expect(api.cancelProprOrder).toHaveBeenCalledWith('s-1', {
			account_id: 'fixture-account-1234', attempt_id: 'attempt-1', credential_revision: 'revision-A'
		});
		expect(screen.getByText(/already filled or cancelled/)).toBeTruthy();
		expect(screen.queryByText(/Cancellation confirmed/)).toBeNull();
		expect(refresh).toHaveBeenCalledOnce();
	});

	it('invalidates a review on a replacement snapshot, an account change or stale status', async () => {
		const { rerender } = view();
		await fireEvent.click(button('Cancel order'));
		const next = snapshot();
		await rerender({ overview: next });
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(screen.getByText(/snapshot changed/)).toBeTruthy();
		await fireEvent.click(button('Close position'));
		next.status.account_id = 'alternative-5678';
		await rerender({ overview: next });
		expect(screen.queryByRole('dialog')).toBeNull();
		await fireEvent.click(button('Close position'));
		Object.assign(next.status, { credential_revision: 'replacement' });
		await rerender({ overview: next });
		expect(screen.queryByRole('dialog')).toBeNull();
		await fireEvent.click(button('Close position'));
		await rerender({ stale: true });
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(button('Close position').disabled).toBe(true);
		expect(button('Cancel order').disabled).toBe(true);
		expect(api.cancelProprOrder).not.toHaveBeenCalled();
		expect(api.closeProprPosition).not.toHaveBeenCalled();
	});

	it('rechecks the exact reviewed size and order identity at the last click', async () => {
		const { overview } = view();
		await fireEvent.click(button('Close position'));
		overview.positions![0].szi = '-0.1';
		await fireEvent.click(confirm());
		expect(api.closeProprPosition).not.toHaveBeenCalled();
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(screen.getByText(/snapshot changed/)).toBeTruthy();
		await fireEvent.click(button('Cancel order'));
		overview.orders![0].orderId = 'other';
		await fireEvent.click(confirm());
		expect(api.cancelProprOrder).not.toHaveBeenCalled();
	});

	it('blocks exits when Propr cannot resolve the account, preserving read-only visibility', async () => {
		const ov = snapshot();
		ov.status.closes_allowed = false;
		ov.status.orders_allowed = true;
		const { retry } = view(ov);
		expect(button('Close position').disabled).toBe(true);
		expect(button('Cancel order').disabled).toBe(true);
		expect(table('Positions').getByText('BTC')).toBeTruthy();
		await fireEvent.click(button('Refresh venue'));
		expect(retry).toHaveBeenCalledOnce();
	});

	it('serializes double confirmation and never repeats or echoes an uncertain mutation', async () => {
		const { refresh } = view();
		let reject!: (e: Error) => void;
		api.cancelProprOrder.mockReturnValue(new Promise((_ok, fail) => { reject = fail; }));
		await fireEvent.click(button('Cancel order'));
		const go = confirm();
		go.click();
		go.click();
		await tick();
		expect(api.cancelProprOrder).toHaveBeenCalledOnce();
		expect(screen.queryByText(/outcome is unconfirmed/)).toBeNull();
		reject(new Error('private transport message'));
		expect(await screen.findByText(/outcome is unconfirmed/)).toBeTruthy();
		expect(screen.queryByText(/private transport/)).toBeNull();
		expect(button('Cancel order').disabled).toBe(true);
		expect(api.cancelProprOrder).toHaveBeenCalledOnce();
		expect(refresh).toHaveBeenCalledOnce();
	});
});
