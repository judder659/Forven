import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { Writable } from 'svelte/store';
import { page } from '$app/stores';
import { pilot, type PilotState } from '$lib/stores/pilot';
import Risk from '../routes/risk/+page.svelte';
import { snapshot } from './pilotFixture';

const api = vi.hoisted(() => ({
	dashboard: vi.fn(), risk: vi.fn(), trades: vi.fn(), save: vi.fn(), reset: vi.fn(),
}));
vi.mock('$app/stores', async () => ({ page: (await import('svelte/store')).writable() }));
vi.mock('$app/navigation', () => ({ goto: vi.fn(), afterNavigate: vi.fn() }));
vi.mock('$lib/stores/pilot', async () => ({ pilot: (await import('svelte/store')).writable() }));
vi.mock('$lib/stores/heartbeat', () => ({ triggerHeartbeat: vi.fn() }));
vi.mock('$lib/api', () => ({
	getForvenDashboard: api.dashboard, getForvenRisk: api.risk,
	getForvenAllTrades: api.trades,
}));
vi.mock('$lib/api/forven', async original => ({
	...(await original<typeof import('$lib/api/forven')>()),
	setLiveNotionalCeiling: api.save, rebaselineEquityAnchors: api.reset,
}));
vi.mock('$lib/api/liveNetting', async original => ({
	...(await original<typeof import('$lib/api/liveNetting')>()),
	getLiveNetting: async () => ({ enabled: false, active: false, coins: [], settings: {} }),
}));
vi.mock('$lib/api/probation', async original => ({
	...(await original<typeof import('$lib/api/probation')>()), getPaperPolicy: async () => ({ policy: null })
}));

const route = page as unknown as Writable<{ url: URL }>;
const mode = pilot as unknown as Writable<PilotState>;
const navigate = (suffix: string) => route.set({ url: new URL('http://localhost/risk' + suffix) });
const dashboard = () => ({ account: {
	account_scope: 'a'.repeat(64), source: 'exchange', network: 'testnet',
	synced_at: new Date().toISOString(), accountValue: 1000,
} });
const risk = (manual = 45) => ({
	recovery_network: 'testnet', high_water_mark: 1200, daily_start_equity: 1000,
	portfolio_budget_live: {
		equity_available: true, enabled: true, positions: [],
		strategy_sizing: [{ mode: 'manual', strategy_id: 'S1', manual_usd: manual, effective_usd: manual }],
	},
});
const flush = () => vi.advanceTimersByTimeAsync(0);

beforeEach(() => {
	vi.useFakeTimers();
	const dialog = HTMLDialogElement.prototype;
	const prior = { showModal: dialog.showModal, close: dialog.close };
	dialog.showModal = function () { this.open = true; };
	dialog.close = function () { this.open = false; };
	api.dashboard.mockReset().mockResolvedValue(dashboard());
	api.risk.mockReset().mockResolvedValue(risk());
	api.trades.mockReset().mockResolvedValue({ trades: [], total: 0 });
	api.save.mockReset();
	api.reset.mockReset();
	mode.set({ mode: 'slots', view: null, reason: null });
	navigate('?scope=live&section=exposure');
	return () => { Object.assign(dialog, prior); };
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

async function openReview() {
	render(Risk);
	await flush();
	await fireEvent.click(screen.getByRole('button', { name: 'Use system' }));
	return within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove cap' });
}

it('keeps the live balance reset out of paper controls', async () => {
	navigate('?scope=paper&section=safeguards');
	render(Risk);
	await flush();
	expect(screen.getByTestId('regime-gate-panel')).toHaveTextContent('PAPER');
	expect(screen.queryByRole('button', { name: 'Reset baselines' })).toBeNull();
	expect(screen.getByRole('link', { name: /live balance baselines/i })).toHaveAttribute('href', '/risk?scope=live#limits');
});

it('does not report a clear local gate as the live status of a paused shared account', async () => {
	mode.set({ mode: 'pool', view: { ...snapshot(Date.now()).current!, state: 'paused' }, reason: null });
	api.dashboard.mockResolvedValue({
		...dashboard(), trading_allowed: true, paused: false,
		recovery: { active: false, requires_operator: false },
		risk: { kill_switch_active: false, daily_loss_halt: false },
		circuit_breakers: { hl_price: 'closed', hl_trade: 'closed', hl_account: 'closed' },
	});
	api.risk.mockResolvedValue({ ...risk(), system_paused: false, recovery_active: false, recovery_requires_operator: false,
		kill_switch_active: false, daily_loss_halt: false });
	navigate('?scope=paper');
	render(Risk);
	await flush();
	const summary = screen.getByRole('region', { name: 'Paper risk summary' });
	expect(summary).toHaveTextContent('Sandbox Balance');
	expect(summary).not.toHaveTextContent('Live account · reference');
});

it.each(['wallet', 'network', 'cap', 'paper', 'allocator', 'failure'])('drops a pending cap review on %s changes', async change => {
	await openReview();
	if (change === 'wallet') api.dashboard.mockResolvedValueOnce({ account: { ...dashboard().account, account_scope: 'b'.repeat(64) } });
	if (change === 'network') api.risk.mockResolvedValueOnce({ ...risk(), recovery_network: 'mainnet' });
	if (change === 'cap') api.risk.mockResolvedValueOnce(risk(25));
	if (change === 'failure') api.risk.mockRejectedValueOnce(new Error('offline'));
	if (change === 'paper') navigate('?scope=paper&section=exposure');
	if (change === 'allocator') {
		mode.set({ mode: 'unknown', view: null, reason: 'connecting' });
		await flush();
		mode.set({ mode: 'slots', view: null, reason: null });
	}
	window.dispatchEvent(new Event('forven:risk-action'));
	await flush();
	expect(screen.queryByRole('button', { name: 'Remove cap' })).toBeNull();
	expect(api.save).not.toHaveBeenCalled();
});

it('expires a review even if the tab resumes before the timer fires', async () => {
	const submit = await openReview();
	vi.setSystemTime(Date.now() + 46_000);
	await fireEvent.click(submit);
	expect(api.save).not.toHaveBeenCalled();
	expect(screen.queryByRole('button', { name: 'Remove cap' })).toBeNull();
});

it('keeps a current paper ledger visible when the live wallet ages out', async () => {
	const synced_at = new Date(Date.now() - 299_000).toISOString();
	api.dashboard.mockResolvedValue({ account: { ...dashboard().account, synced_at } });
	api.trades.mockResolvedValue({ total: 1, trades: [
		{ asset: 'AVAX', execution_type: 'paper', strategy_id: 'S200', direction: 'short' }
	] });
	await openReview();
	await vi.advanceTimersByTimeAsync(1_001);
	expect(screen.queryByRole('button', { name: 'Remove cap' })).toBeNull();
	await fireEvent.click(screen.getByRole('button', { name: 'Done' }));
	navigate('?scope=paper&section=exposure');
	await flush();
	expect(screen.getByRole('region', { name: 'Open positions' })).toHaveTextContent('Open paper positions (1)');
	expect(screen.getByRole('region', { name: 'Open positions' })).toHaveTextContent('AVAX');
	expect(screen.queryByRole('button', { name: 'Use system' })).toBeNull();
});

it('expires the original review even while fresh readings continue to arrive', async () => {
	await openReview();
	await vi.advanceTimersByTimeAsync(40_001);
	expect(screen.getByRole('button', { name: 'Remove cap' })).toBeEnabled();
	await vi.advanceTimersByTimeAsync(5_000);
	expect(screen.queryByRole('button', { name: 'Remove cap' })).toBeNull();
	expect(screen.getByRole('button', { name: 'Use system' })).toBeEnabled();
	expect(api.save).not.toHaveBeenCalled();
});

it('withdraws stale readings while the next poll hangs and restores the live controls on retry', async () => {
	render(Risk);
	await flush();
	expect(screen.getByRole('button', { name: 'Use system' })).toBeEnabled();
	api.risk.mockReturnValueOnce(new Promise(() => {}));
	await vi.advanceTimersByTimeAsync(46_000);
	expect(screen.queryByRole('button', { name: 'Use system' })).toBeNull();
	await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
	await flush();
	expect(screen.getByRole('button', { name: 'Use system' })).toBeEnabled();
});

it('sends the confirmed change once and reports an inconsistent receipt', async () => {
	api.save.mockResolvedValueOnce({ ok: true, strategy_id: 'other', ceiling: null });
	const submit = await openReview();
	await Promise.all([fireEvent.click(submit), fireEvent.click(submit)]);
	expect(api.save).toHaveBeenCalledExactlyOnceWith('S1', null, 'a'.repeat(64));
	expect(within(screen.getByRole('dialog')).getByRole('alert')).toHaveTextContent('not confirmed');
	expect(screen.queryByRole('button', { name: 'Remove cap' })).toBeNull();
});
