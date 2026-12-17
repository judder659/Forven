import { describe, it, expect, afterEach, beforeEach } from 'vitest';
import { mount, unmount } from 'svelte';
import { get } from 'svelte/store';
import SettingsAreaView from '../lib/components/settings/SettingsAreaView.svelte';
import { originalValues, pendingValues, dirtyFields, clearDirty } from '../lib/settings/dirty';

let target: HTMLElement;
let instance: any;

afterEach(() => {
	if (instance) unmount(instance);
	target?.remove();
});

beforeEach(() => {
	clearDirty();
	originalValues.set({});
});

async function flush(): Promise<void> {
	await Promise.resolve();
	await Promise.resolve();
	await new Promise((r) => setTimeout(r, 0));
	await Promise.resolve();
}

describe('Settings Backtesting area', () => {
	it('renders the expected lab subsections from the manifest', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsAreaView, {
			target,
			props: {
				area: 'backtesting',
				settings: {
					research_settings: {},
					backtest_duration_days: 45,
					rolling_backtest_days: 30,
				},
			},
		});
		await flush();

		const text = target.textContent || '';
		expect(text).toContain('Research');
		expect(text).toContain('Defaults');
		expect(text).toContain('Window per pipeline stage');
	});

	it('seeds originalValues on mount from the flat settings blob', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsAreaView, {
			target,
			props: {
				area: 'backtesting',
				settings: {
					backtest_duration_days: 45,
				},
			},
		});
		await flush();

		const originals = get(originalValues);
		expect(originals['backtesting-defaults.backtest_duration_days']).toBe(45);
	});
});

describe('Walk-forward requirement for probation', () => {
	const id = 'pipeline.probation.require_walk_forward';
	async function show(probation: Record<string, unknown>) {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsAreaView, {
			target, props: { area: 'lab', settings: { probation }, visibleSubsections: ['lab-pipeline-probation'] },
		});
		await flush();
	}

	it('shows the enforced walk-forward pass without an opt-out and leaves regime grading optional', async () => {
		await show({ require_walk_forward: true });
		const rule = target.querySelector(`output[id="${id}"]`)!;
		expect(rule.textContent).toContain('Required');
		expect(rule.closest('details')).toBeNull();
		expect(target.querySelector(`input[id="${id}"]`)).toBeNull();
		const regime = target.querySelector<HTMLInputElement>('[id="pipeline.probation.require_regime_split"]')!;
		expect(regime.checked).toBe(false);
		regime.click();
		await flush();
		expect(get(pendingValues)).toEqual({ 'pipeline.probation.require_regime_split': true });
	});

	it.each([false, undefined, 'true'])('warns on unconfirmed server value %s without offering reset', async (value) => {
		await show({ require_walk_forward: value, require_regime_split: true });
		expect(target.querySelector(`output[id="${id}"]`)?.textContent).toContain('Unconfirmed by server');
		expect(target.querySelector(`[data-testid="reset-${id}"]`)).toBeNull();
		expect(target.querySelector<HTMLInputElement>('[id="pipeline.probation.require_regime_split"]')?.checked).toBe(true);
		expect(get(dirtyFields).size).toBe(0);
	});
});

describe('Legacy probation recommendations', () => {
	async function show(settings: Record<string, unknown>) {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsAreaView, {
			target, props: { area: 'lab', settings, visibleSubsections: ['lab-graduation-recommender'] },
		});
		await flush();
	}

	it.each([{}, { live_graduation_recommender_enabled: false }])('keeps the retired feature hidden when off', async (settings) => {
		await show(settings);
		expect(target.querySelector('#group-lab-graduation-recommender')).toBeNull();
		expect(target.querySelector('input')).toBeNull();
		expect(get(dirtyFields).size).toBe(0);
	});

	it('lets existing users view and turn off recommendations without enabling trading', async () => {
		await show({ live_graduation_recommender_enabled: true, graduation_daily_limit: 4 });
		const section = target.querySelector('#group-lab-graduation-recommender')!;
		section.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click();
		await flush();
		expect(section.textContent).toContain('Legacy');
		expect(section.textContent).toContain('Start probation');
		expect(section.textContent).not.toMatch(/GO[- ]LIVE/i);
		const toggle = section.querySelector<HTMLInputElement>('input[type=checkbox]')!;
		expect(toggle.checked).toBe(true);
		expect(section.querySelector<HTMLInputElement>('[id="risk.graduation_daily_limit"]')?.value).toBe('4');
		toggle.click();
		await flush();
		expect(get(pendingValues)).toEqual({ 'risk.live_graduation_recommender_enabled': false });
		expect([...get(dirtyFields)]).toEqual(['risk.live_graduation_recommender_enabled']);
		expect(target.querySelector('#group-lab-graduation-recommender')).toBeNull();
	});
});
