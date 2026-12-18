import { type Component, flushSync, mount, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import { createChart } from 'lightweight-charts';
import EquityChart from '$lib/components/EquityChart.svelte';
import MultiEquityChart from '$lib/components/MultiEquityChart.svelte';
import CandlestickChart from '$lib/components/CandlestickChart.svelte';
import MonteCarloChart from '$lib/components/simulation/MonteCarloChart.svelte';
import OptimizationChart from '$lib/components/simulation/OptimizationChart.svelte';

const charts: Record<string, Component> = { EquityChart, MultiEquityChart, CandlestickChart, MonteCarloChart, OptimizationChart };

for (const [name, Chart] of Object.entries(charts)) {
	it(`${name} skips chart creation when navigation beats the lazy import`, async () => {
		const target = document.createElement('div');
		vi.mocked(createChart).mockClear();
		const component = mount(Chart, { target, props: {} });
		flushSync(); // Start the import, then leave before it resolves.
		await unmount(component);
		await vi.dynamicImportSettled();
		expect(createChart).not.toHaveBeenCalled();
	});
}

it('creates the equity chart when still mounted and releases it on navigation', async () => {
	const target = document.createElement('div');
	const create = vi.mocked(createChart);
	create.mockClear();
	const component = mount(EquityChart, { target, props: {} });
	flushSync();
	await vi.dynamicImportSettled();
	expect(create).toHaveBeenCalledTimes(1);
	expect(create.mock.calls[0][0]).toBe(target.querySelector('.equity-chart'));
	const chart = create.mock.results[0].value;
	await unmount(component);
	expect(chart.remove).toHaveBeenCalledTimes(1);
});
