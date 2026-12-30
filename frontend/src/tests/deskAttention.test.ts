import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import DeskAttention from '../lib/components/trading/desk/DeskAttention.svelte';
import { buildAttention, type AttentionItem } from '../lib/utils/tradingDesk/attention';

const items: AttentionItem[] = [
	{ id: 'a', severity: 'fail', title: 'S1: exit refused while in position', body: 'The stop still rests on the exchange.', strategyId: 'S1', tab: 'why' },
	{ id: 'b', severity: 'caution', title: 'S2: 124 entries refused in 30 days', body: 'Execution settings unverified.', strategyId: 'S2' },
	{ id: 'c', severity: 'info', title: 'S3: too early to judge', body: 'Seven closed trades.' },
];

describe('DeskAttention collapse', () => {
	beforeEach(() => window.localStorage.clear());
	afterEach(() => cleanup());

	it('starts open and folds the list away with the − button, keeping the counts', async () => {
		render(DeskAttention, { props: { mode: 'paper', items } });
		const toggle = screen.getByTestId('desk-attention-toggle');
		expect(toggle.getAttribute('aria-expanded')).toBe('true');
		expect(toggle.textContent).toContain('−');
		expect(screen.getByText('S2: 124 entries refused in 30 days')).toBeTruthy();

		await fireEvent.click(toggle);

		expect(toggle.getAttribute('aria-expanded')).toBe('false');
		expect(toggle.textContent).toContain('+');
		expect(screen.queryByText('S2: 124 entries refused in 30 days')).toBeNull();
		expect(screen.getByText('1 critical')).toBeTruthy();
		expect(screen.getByTestId('desk-attention').textContent).toContain('1 critical · 1 warning · 1 note');
		expect(window.localStorage.getItem('forven.paper.attentionCollapsed')).toBe('1');

		await fireEvent.click(toggle);
		expect(toggle.getAttribute('aria-expanded')).toBe('true');
		expect(screen.getByText('S2: 124 entries refused in 30 days')).toBeTruthy();
		expect(window.localStorage.getItem('forven.paper.attentionCollapsed')).toBeNull();
	});

	it('remembers the choice per desk', async () => {
		window.localStorage.setItem('forven.live.attentionCollapsed', '1');
		render(DeskAttention, { props: { mode: 'live', items } });
		await Promise.resolve();
		expect(screen.getByTestId('desk-attention-toggle').getAttribute('aria-expanded')).toBe('false');
		expect(screen.queryByText('S1: exit refused while in position')).toBeNull();
		cleanup();

		render(DeskAttention, { props: { mode: 'paper', items } });
		await Promise.resolve();
		expect(screen.getByTestId('desk-attention-toggle').getAttribute('aria-expanded')).toBe('true');
	});
});

describe('DeskAttention dismiss', () => {
	beforeEach(() => window.localStorage.clear());
	afterEach(() => cleanup());

	it('hides a dismissed item, keeps it hidden on the next visit, and shows it again on request', async () => {
		render(DeskAttention, { props: { mode: 'paper', items } });
		const buttons = screen.getAllByTestId('desk-attention-dismiss');
		await fireEvent.click(buttons[2]); // the note
		expect(screen.queryByText('S3: too early to judge')).toBeNull();
		expect(screen.getByTestId('desk-attention').textContent).toContain('1 critical · 1 warning · 0 notes');
		cleanup();

		render(DeskAttention, { props: { mode: 'paper', items } });
		expect(screen.queryByText('S3: too early to judge')).toBeNull();
		await fireEvent.click(screen.getByTestId('desk-attention-restore'));
		expect(screen.getByText('S3: too early to judge')).toBeTruthy();
	});

	it('brings a dismissed item back when it turns more severe', async () => {
		render(DeskAttention, { props: { mode: 'paper', items } });
		await fireEvent.click(screen.getAllByTestId('desk-attention-dismiss')[2]);
		cleanup();
		const worse = items.map((item) => (item.id === 'c' ? { ...item, severity: 'caution' as const } : item));
		render(DeskAttention, { props: { mode: 'paper', items: worse } });
		expect(screen.getByText('S3: too early to judge')).toBeTruthy();
	});
});

describe('DeskAttention revalidation', () => {
	beforeEach(() => window.localStorage.clear());
	afterEach(() => cleanup());

	it('keeps hundreds of strategies searchable and opens the chosen Why tab without dismissing the queue', async () => {
		const affected = Array.from({ length: 637 }, (_, i) => ({ strategyId: `S${1000 + i}`, label: i === 636 ? 'XRP slow · 4h' : 'BTC · 1h' }));
		const group: AttentionItem = { id: 'engine-change', severity: 'caution', title: '637 strategies', body: 'Engine changed', affected };
		const show = vi.fn();
		const { rerender } = render(DeskAttention, { props: { mode: 'paper', items: [group] }, events: { show } });
		expect(screen.queryByTestId('desk-attention-dismiss')).toBeNull();
		const review = screen.getByRole('button', { name: 'Review strategies' });
		expect(review.getAttribute('aria-expanded')).toBe('false');
		await fireEvent.click(review);
		expect(screen.getAllByTestId('desk-engine-review')).toHaveLength(8);
		await fireEvent.click(screen.getByRole('button', { name: 'Next page' }));
		expect(screen.getAllByTestId('desk-engine-review')[0].textContent).toContain('S1008');
		const search = screen.getByRole('searchbox', { name: 'Search affected strategies' });
		await fireEvent.input(search, { target: { value: 'xrp' } });
		const chosen = screen.getByTestId('desk-engine-review');
		expect(chosen.textContent).toContain('S1636');
		await fireEvent.click(chosen);
		expect(show.mock.calls[0][0].detail).toEqual({ strategyId: 'S1636', tab: 'why' });
		expect(window.localStorage.getItem('forven.paper.attentionDismissed')).toBeNull();
		await rerender({ mode: 'paper', items: [] });
		expect(screen.queryByText('637 strategies')).toBeNull();
	});
});

it('shows the latest shared limit instead of a historical cooldown or legacy slot message', () => {
	const now = Date.now();
	const input = {
		mode: 'live', dashboard: null, journal: [], expectations: {}, now,
		risk: { portfolio_budget_live: { allocator: 'pool', ceilings_missing: ['S1'] } },
		fleet: { strategies: [{
			strategy_id: 'S1', state: 'blocked', open_trade_ids: [],
			blocked_entries: {
				window_days: 30, count: 4, top_count: 3, top_reason: 'Old cooldown',
				last_at: new Date(now).toISOString(),
				last_reason: 'BLOCKED DOGE live — shared pool: total open risk under stress $28.84 exceeds $25.10'
			}
		}] }
	} as unknown as Parameters<typeof buildAttention>[0];
	const notes = buildAttention(input);
	expect(notes.find(row => row.id === 'blocked-S1')?.body).toContain('$28.84 exceeds $25.10');
	expect(JSON.stringify(notes)).not.toMatch(/Old cooldown|one slot/);
});
