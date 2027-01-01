import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import LivePnlPanel from '$lib/components/dashboard/LivePnlPanel.svelte';
import type { LiveFleet } from '$lib/api/dashboard';

const chart = vi.hoisted(() => ({
	setData: vi.fn(), inspect: vi.fn(), remove: vi.fn(), fit: vi.fn(),
}));
vi.mock('lightweight-charts', () => ({
	ColorType: { Solid: 0 }, CrosshairMode: { Magnet: 1 }, LineType: { WithSteps: 1 },
	createChart: () => ({
		addBaselineSeries: () => ({ setData: chart.setData }),
		timeScale: () => ({ fitContent: chart.fit, getVisibleLogicalRange: () => null }),
		subscribeCrosshairMove: vi.fn(), clearCrosshairPosition: vi.fn(),
		setCrosshairPosition: chart.inspect, remove: chart.remove,
	}),
}));
afterEach(cleanup);

const start = Date.parse('2026-12-01T00:00:00Z');
const wallet = {
	net: 2, gross: 3, fees: 1, funding: 0, fills: 2,
	curve: [{ time: start, value: 0 }, { time: start + 86_400_000, value: 2 }],
};

it('lets a keyboard user inspect wallet P&L before the chart initializes', async () => {
	render(LivePnlPanel, { props: { wallet, history: null, fleet: null } });
	const slider = screen.getByRole('slider', { name: /Wallet realized/ }) as HTMLInputElement;
	expect(chart.setData).not.toHaveBeenCalled();
	slider.dispatchEvent(new Event('focus'));
	slider.value = '0';
	slider.dispatchEvent(new Event('input'));
	await waitFor(() => expect(chart.setData).toHaveBeenCalledOnce());
	expect(slider).toHaveValue('0');
	expect(slider).toHaveAttribute('aria-valuetext', expect.stringContaining('UTC · +$0.00'));
});

it('lets a keyboard user inspect a wallet sample and retains it across identical wallet refreshes', async () => {
	const view = render(LivePnlPanel, { props: { wallet, history: null, fleet: null } });
	await waitFor(() => expect(chart.setData).toHaveBeenCalledOnce());
	const slider = screen.getByRole('slider', { name: /Wallet realized/ });
	await fireEvent.input(slider, { target: { value: '0' } });
	expect(chart.inspect).toHaveBeenCalledWith(0, start / 1000, expect.anything());
	expect(slider).toHaveAttribute('aria-valuetext', expect.stringContaining('UTC · +$0.00'));
	await view.rerender({ wallet: structuredClone(wallet) });
	expect(chart.fit).toHaveBeenCalledOnce();
	expect(slider).toHaveValue('0');
	view.unmount();
	expect(chart.remove).toHaveBeenCalledOnce();
});

it('clears wallet evidence when switching to a partial window with no matching close history', async () => {
	const fleet = { realized: { '30d': {
		closed: 4, measured_count: 1, incomplete_count: 3, measurement_status: 'partial',
		measured_net_pnl_usd: 1.4, net_pnl_usd: null,
	} } } as LiveFleet;
	render(LivePnlPanel, { props: { wallet, history: { curve: [], base: 100 }, fleet } });
	await waitFor(() => expect(chart.setData).toHaveBeenCalledOnce());
	await fireEvent.click(screen.getByRole('button', { name: /View strategy closes/ }));
	expect(screen.getByText('Measured closes only')).toBeVisible();
	expect(screen.getByText(/1 of 4 closes measured/)).toBeVisible();
	expect(screen.getByText(/out of sync/)).toBeVisible();
	expect(chart.setData).toHaveBeenLastCalledWith([]);
	expect(screen.queryByRole('slider')).toBeNull();
	expect(screen.queryByText('+$2.00')).toBeNull();
});
