import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import { get } from 'svelte/store';
import PipelineStanceBlock from '../lib/components/settings/blocks/PipelineStanceBlock.svelte';
import {
	clearDirty, dirtyFields, groupDirtyByBackendSection, markField, originalValues, pendingValues,
} from '../lib/settings/dirty';
import { seedOriginals } from '../lib/settings/values';

const read = vi.hoisted(() => vi.fn());
vi.mock('../lib/api/lifecycle', () => ({ getPipelineOccupancy: read }));

const settings = () => ({
	pipeline_preset: 'default',
	paper_door: { mode: 'research', min_trades: 20, min_oos_profit_factor: 1, holdout_stage: 'live' },
	paper_pool: { max_strategies: 0, max_per_market: 0, max_per_family: 0, auto_port_max: 5 },
	paper_trading: { live_require_breadth: true },
	robustness_thresholds: { deflated_sharpe_gate_enabled: true },
	probation: {
		confirm_trades: 5, slow_confirm_trades: 2, slow_confirm_days: 21, min_cost_coverage: 2,
		graduate_trades: 10, step_trades: 5, max_strategies: 0, require_walk_forward: true,
		require_param_jitter: true, require_cost_stress: true, require_monte_carlo: true,
	},
});
let target: HTMLElement;
let instance: ReturnType<typeof mount>;
function button(label: string): HTMLButtonElement {
	const found = [...target.querySelectorAll('button')].find((element) => element.textContent?.includes(label));
	if (!found) throw new Error('Missing button ' + label);
	return found;
}

function show(data: Record<string, unknown>): void {
	seedOriginals(data);
	instance = mount(PipelineStanceBlock, { target, props: { settings: data } });
}
function patch(): unknown {
	return groupDirtyByBackendSection(get(pendingValues)).pipeline;
}

beforeEach(() => {
	read.mockReset();
	clearDirty();
	originalValues.set({});
	target = document.createElement('div');
	document.body.appendChild(target);
});
afterEach(async () => {
	await unmount(instance);
	target.remove();
});

it('previews capacity without a save or an automatic read, including the seat needed after reaching the cap', async () => {
	show(settings());
	await tick();
	expect(read).not.toHaveBeenCalled();
	read.mockResolvedValue({ in_paper: 944, in_probation: 70, waiting: 9 });
	button('Preview current counts').click();
	await vi.waitFor(() => expect(target.textContent).toContain('745 must leave'));
	expect(target.textContent).toContain('A long queue can pause new research');
	expect(target.textContent).toContain('Probation has 70 strategies with no overall limit.');
	expect(target.textContent).toContain('9 waiting');
	expect(get(dirtyFields).size).toBe(0);
	read.mockRejectedValue(new Error('offline'));
	button('Preview current counts').click();
	await vi.waitFor(() => expect(target.textContent).toContain('counts are unavailable'));
	expect(target.textContent).not.toContain('944');
});

it('stages paper checks, capacity and progression separately and leaves automation and live size untouched', async () => {
	show(settings());
	await tick();
	button('Stage paper checks').click();
	await tick();
	expect(patch()).toEqual({
		paper_door: { min_trades: 30, min_oos_profit_factor: 1.1 },
		paper_pool: { auto_port_max: 1 },
	});
	expect(button('Paper checks met').disabled).toBe(true);
	button('Stage paper limits').click();
	await tick();
	const intake = {
		paper_door: { min_trades: 30, min_oos_profit_factor: 1.1 },
		paper_pool: { max_strategies: 200, max_per_market: 15, auto_port_max: 1 },
	};
	expect(patch()).toEqual(intake);
	button('Stage progression limits').click();
	await tick();
	expect(patch()).toEqual({
		...intake,
		probation: {
			confirm_trades: 10, slow_confirm_trades: 5, slow_confirm_days: 30,
			step_trades: 10, graduate_trades: 20,
		},
	});
	expect(button('Paper limits met').disabled).toBe(true);
	expect(button('Progression limits met').disabled).toBe(true);
	expect(read).not.toHaveBeenCalled();
});

it.each([false, undefined, 'true'])('does not claim progression is ready with an unconfirmed requirement (%s)', async (raw) => {
	const data = settings();
	show({ ...data, probation: { ...data.probation, require_walk_forward: raw } });
	await tick();
	expect(target.textContent).toContain('server has not confirmed the walk-forward requirement');
	expect(target.textContent).not.toMatch(/Stage progression limits|Progression limits met/);
	expect(button('Stage paper checks').disabled).toBe(false);
	expect(get(dirtyFields).size).toBe(0);
});

it('ignores an obsolete opt-out in a legacy preset and leaves stricter regime checks alone', async () => {
	const data = settings();
	show({
		...data, probation: { ...data.probation, require_regime_split: true },
		pipeline_presets: { strict: { probation: { require_walk_forward: false, require_regime_split: false } } },
	});
	await tick();
	const picker = target.querySelector('select')!;
	picker.value = 'strict';
	picker.dispatchEvent(new Event('change', { bubbles: true }));
	markField('pipeline.probation.require_walk_forward', false);
	await tick();
	expect(patch()).toEqual({ pipeline_preset: 'strict' });
	button('Stage progression limits').click();
	await tick();
	expect(patch()).toEqual({
		pipeline_preset: 'strict',
		probation: { confirm_trades: 10, slow_confirm_trades: 5, slow_confirm_days: 30, step_trades: 10, graduate_trades: 20 },
	});
	expect(get(pendingValues)['pipeline.probation.require_walk_forward']).toBeUndefined();
});

it('can change paper capacity alone, even when the probation limit is unavailable', async () => {
	const data = settings();
	show({ ...data, probation: { ...data.probation, max_strategies: undefined } });
	await tick();
	read.mockResolvedValue({ in_paper: 35, in_probation: 12, waiting: 1 });
	button('Preview current counts').click();
	await vi.waitFor(() => expect(target.textContent).toContain('Probation has 12 strategies. Its limit is unavailable.'));
	button('Stage paper limits').click();
	await tick();
	expect(patch()).toEqual({ paper_pool: { max_strategies: 200, max_per_market: 15 } });
});

it('keeps stricter unsaved edits, disabled copying and the selected strict door', async () => {
	const data = settings();
	data.paper_door.mode = 'strict';
	data.paper_pool.max_strategies = 50;
	data.paper_pool.max_per_family = 99;
	data.probation.max_strategies = 100;
	data.paper_pool.auto_port_max = 0;
	data.probation.confirm_trades = 22;
	data.probation.step_trades = 34;
	data.probation.graduate_trades = 35;
	data.paper_trading.live_require_breadth = false;
	show({ ...data, gauntlet: { min_trades: 60, min_oos_profit_factor: 1 } });
	markField('pipeline.paper_pool.max_per_market', 7);
	markField('pipeline.quick_screen.min_trades', 99);
	await tick();
	expect(button('Paper limits met').disabled).toBe(true);
	button('Stage paper checks').click();
	button('Stage progression limits').click();
	await tick();
	expect(patch()).toEqual({
		paper_pool: { max_per_market: 7 },
		gauntlet: { min_oos_profit_factor: 1.1 },
		paper_trading: { live_require_breadth: true },
		quick_screen: { min_trades: 99 },
		probation: { slow_confirm_trades: 5, slow_confirm_days: 30 },
	});
});

it('distinguishes the pool admission count from the retired probation ladder', async () => {
	show(settings());
	await tick();
	read.mockResolvedValue({ shared_pool_active: true, admission_count: 37, in_paper: 10, in_probation: 0, waiting: 0 });
	button('Preview current counts').click();
	await vi.waitFor(() => expect(target.textContent).toContain('live admission register has 37 strategies'));
	expect(target.textContent).not.toContain('Probation has');
	expect(get(dirtyFields).size).toBe(0);
});
