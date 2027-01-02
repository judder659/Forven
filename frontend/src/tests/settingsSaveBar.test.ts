import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount } from 'svelte';
import { get } from 'svelte/store';

// Mock manifest with two valid entries so Save paths exercise a real grouping.
vi.mock('../lib/settings/manifest', () => ({
	SETTINGS_MANIFEST: [
		{
			id: 'hyperliquid.api_secret_key', label: 'API wallet private key',
			default: '', type: 'secret', area: 'hyperliquid', subsection: 'hl-credentials',
			backendSection: 'hyperliquid', backendPath: 'api_secret_key', description: '', usedBy: [],
		},
		{
			id: 'risk.max_daily_loss',
			label: 'Max daily loss',
			default: 0,
			type: 'number',
			area: 'trading',
			subsection: 'risk',
			backendSection: 'risk',
			backendPath: 'max_daily_loss',
			description: '',
			usedBy: [],
		},
		{
			id: 'risk.max_drawdown_pct',
			label: 'Max drawdown %',
			default: 0,
			type: 'number',
			area: 'trading',
			subsection: 'risk',
			backendSection: 'risk',
			backendPath: 'max_drawdown_pct',
			description: '',
			usedBy: [],
		},
		{
			// Second backend section so multi-section saves have two PUTs to order.
			id: 'research.strategy_creation_daily_budget',
			label: 'Daily strategy-creation budget',
			default: 12,
			type: 'number',
			area: 'system',
			subsection: 'system-throughput',
			backendSection: 'research',
			backendPath: 'research_settings.strategy_creation_daily_budget',
			description: '',
			usedBy: [],
		},
		{
			id: 'trading-mode.trading_mode',
			label: 'Trading mode',
			default: 'paper',
			type: 'select',
			options: [
				{ value: 'paper', label: 'Paper' },
				{ value: 'live', label: 'Live' },
			],
			area: 'trading',
			subsection: 'trading-mode-capital',
			backendSection: 'trading-mode',
			backendPath: 'trading_mode',
			description: '',
			usedBy: [],
		},
	],
	SETTINGS_AREAS: [],
}));

const { updateSettingsSectionMock } = vi.hoisted(() => ({
	updateSettingsSectionMock: vi.fn(),
}));

vi.mock('$lib/api', () => ({
	updateSettingsSection: updateSettingsSectionMock,
}));

import SettingsSaveBar from '../lib/components/settings/shell/SettingsSaveBar.svelte';
import { dirtyFields, originalValues, pendingValues, clearDirty, markField } from '../lib/settings/dirty';

let target: HTMLElement;
let instance: any;

afterEach(() => {
	if (instance) unmount(instance);
	target?.remove();
});

beforeEach(() => {
	clearDirty();
	originalValues.set({});
	updateSettingsSectionMock.mockReset();
	updateSettingsSectionMock.mockResolvedValue({ status: 'ok' });
});

async function flush(): Promise<void> {
	await Promise.resolve();
	await Promise.resolve();
	await new Promise((r) => setTimeout(r, 0));
	await Promise.resolve();
}

describe('SettingsSaveBar', () => {
	function startSave(values: Record<string, unknown>): void {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, { target, props: { currentValues: values } });
	}

	async function clickSave(): Promise<void> {
		await flush();
		[...target.querySelectorAll('button')].find((b) => b.textContent?.includes('Save all'))!.click();
		await flush();
	}

	async function approve(): Promise<void> {
		const phrase = target.querySelector('[data-testid="confirm-dialog-phrase"]') as HTMLInputElement;
		phrase.value = 'LIVE';
		phrase.dispatchEvent(new Event('input', { bubbles: true }));
		await flush();
		(target.querySelector('[data-testid="confirm-dialog-go"]') as HTMLButtonElement).click();
		await flush();
	}

	it('preserves a newer edit of the same field even if the user typed the old original again', async () => {
		let resolveSave!: () => void;
		updateSettingsSectionMock.mockReturnValueOnce(new Promise((resolve) => {
			resolveSave = () => resolve({ status: 'ok' });
		}));
		const id = 'risk.max_daily_loss';
		originalValues.set({ [id]: 200 });
		markField(id, 100);
		startSave({ [id]: 100 });
		await clickSave();
		markField(id, 200);
		resolveSave();
		await flush();
		expect(get(originalValues)[id]).toBe(100);
		expect(get(pendingValues)[id]).toBe(200);
		expect(get(dirtyFields).has(id)).toBe(true);
	});

	it('releases saved secrets from both browser stores', async () => {
		const id = 'hyperliquid.api_secret_key';
		markField(id, 'example-only');
		startSave({ [id]: 'example-only' });
		await clickSave();
		expect(updateSettingsSectionMock).toHaveBeenCalledWith('hyperliquid', { api_secret_key: 'example-only' });
		expect(get(originalValues)[id]).toBe('');
		expect(get(pendingValues)).not.toHaveProperty([id]);
	});

	it('never applies a changed batch under a previous LIVE confirmation', async () => {
		const mode = 'trading-mode.trading_mode';
		markField(mode, 'live');
		startSave({ [mode]: 'live' });
		await clickSave();
		markField('risk.max_daily_loss', 20);
		await approve();
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		expect(target.textContent).toContain('Review');
	});

	it('saves limits before sensitive switches and stops on a refused limit', async () => {
		const mode = 'trading-mode.trading_mode';
		const limit = 'risk.max_daily_loss';
		markField(mode, 'live');
		markField(limit, 80);
		updateSettingsSectionMock.mockRejectedValueOnce(new Error('limit refused'));
		startSave({ [mode]: 'live', [limit]: 80 });
		await clickSave();
		await approve();
		expect(updateSettingsSectionMock.mock.calls).toEqual([['risk', { max_daily_loss: 80 }]]);
		expect(get(dirtyFields)).toEqual(new Set([mode, limit]));
		expect(target.textContent).toContain('limit refused');
	});

	it('clears only the successfully written fields after a partial save', async () => {
		const budget = 'research.strategy_creation_daily_budget';
		const limit = 'risk.max_daily_loss';
		markField(limit, 80);
		markField(budget, 30);
		updateSettingsSectionMock.mockResolvedValueOnce({ status: 'ok' }).mockRejectedValueOnce(new Error('slow down'));
		startSave({ [budget]: 30, [limit]: 80 });
		await clickSave();
		expect(get(originalValues)[limit]).toBe(80);
		expect(get(dirtyFields)).toEqual(new Set([budget]));
		expect(get(pendingValues)).toEqual({ [budget]: 30 });
		expect(target.textContent).toContain('saved');
	});

	it('keeps edits when a settings write has no receipt', async () => {
		const id = 'research.strategy_creation_daily_budget';
		originalValues.set({ [id]: 12 });
		markField(id, 30);
		updateSettingsSectionMock.mockResolvedValueOnce({});
		startSave({ [id]: 30 });
		await clickSave();
		expect(get(originalValues)[id]).toBe(12);
		expect(get(pendingValues)[id]).toBe(30);
		expect(target.textContent).toContain('did not confirm the settings write');
	});

	it('is hidden when no dirty fields', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, {
			target,
			props: { currentValues: {} },
		});
		await flush();

		expect(target.textContent || '').not.toContain('unsaved');
	});

	it('shows count and Save all when dirty', async () => {
		dirtyFields.set(new Set(['risk.max_daily_loss', 'risk.max_drawdown_pct']));
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, {
			target,
			props: {
				currentValues: {
					'risk.max_daily_loss': 150,
					'risk.max_drawdown_pct': 8,
				},
			},
		});
		await flush();

		expect(target.textContent).toContain('2 unsaved');
		expect(target.textContent).toContain('Save all');
	});

	it('clears dirty on successful Save all', async () => {
		dirtyFields.set(new Set(['risk.max_daily_loss']));
		originalValues.set({ 'risk.max_daily_loss': 200 });
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, {
			target,
			props: { currentValues: { 'risk.max_daily_loss': 150 } },
		});
		await flush();

		const buttons = Array.from(target.querySelectorAll('button')) as HTMLButtonElement[];
		const saveBtn = buttons.find((b) => (b.textContent || '').includes('Save all'));
		expect(saveBtn).toBeTruthy();
		saveBtn!.click();
		await flush();
		await flush();

		expect(get(dirtyFields).size).toBe(0);
	});

	it('preserves in-flight edits made during save (Test D)', async () => {
		// Give the mock a pending promise whose resolver we capture.
		let pendingResolve: (v: unknown) => void = () => {};
		updateSettingsSectionMock.mockImplementationOnce(
			() =>
				new Promise((r) => {
					pendingResolve = r;
				}),
		);

		dirtyFields.set(new Set(['risk.max_daily_loss']));
		originalValues.set({ 'risk.max_daily_loss': 200 });
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, {
			target,
			props: { currentValues: { 'risk.max_daily_loss': 150 } },
		});
		await flush();

		const buttons = Array.from(target.querySelectorAll('button')) as HTMLButtonElement[];
		const saveBtn = buttons.find((b) => (b.textContent || '').includes('Save all'));
		expect(saveBtn).toBeTruthy();
		saveBtn!.click();
		await flush();

		// User types a new edit while save is pending.
		dirtyFields.update((s) => new Set([...s, 'risk.max_drawdown_pct']));

		// Now resolve the update.
		expect(typeof pendingResolve).toBe('function');
		pendingResolve({ status: 'ok' });

		await flush();
		await flush();

		const finalDirty = get(dirtyFields);
		expect(finalDirty.has('risk.max_drawdown_pct')).toBe(true);
		expect(finalDirty.has('risk.max_daily_loss')).toBe(false);
	});

	it('short-circuits when grouping yields no sections (Test E)', async () => {
		dirtyFields.set(new Set(['orphan.unknown_id']));
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, {
			target,
			props: { currentValues: { 'orphan.unknown_id': 123 } },
		});
		await flush();

		const buttons = Array.from(target.querySelectorAll('button')) as HTMLButtonElement[];
		const saveBtn = buttons.find((b) => (b.textContent || '').includes('Save all'));
		expect(saveBtn).toBeTruthy();
		saveBtn!.click();
		await flush();
		await flush();

		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		const dirty = get(dirtyFields);
		expect(dirty.has('orphan.unknown_id')).toBe(true);
		expect(dirty.size).toBe(1);
		expect(target.textContent || '').toContain('No saveable fields');
	});

	it('saves sections sequentially, never concurrently (same-KV lost-update guard)', async () => {
		// Every section handler read-modify-writes the same forven:settings KV
		// blob; two in-flight PUTs would race and silently drop one section.
		let active = 0;
		let maxActive = 0;
		const order: string[] = [];
		updateSettingsSectionMock.mockImplementation(async (section: string) => {
			active += 1;
			maxActive = Math.max(maxActive, active);
			order.push(section);
			await new Promise((r) => setTimeout(r, 5));
			active -= 1;
			return { status: 'ok' };
		});

		dirtyFields.set(new Set(['risk.max_daily_loss', 'research.strategy_creation_daily_budget']));
		originalValues.set({
			'risk.max_daily_loss': 200,
			'research.strategy_creation_daily_budget': 12,
		});
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, {
			target,
			props: {
				currentValues: {
					'risk.max_daily_loss': 150,
					'research.strategy_creation_daily_budget': 6,
				},
			},
		});
		await flush();

		const buttons = Array.from(target.querySelectorAll('button')) as HTMLButtonElement[];
		const saveBtn = buttons.find((b) => (b.textContent || '').includes('Save all'));
		expect(saveBtn).toBeTruthy();
		saveBtn!.click();
		await vi.waitFor(() => {
			expect(updateSettingsSectionMock).toHaveBeenCalledTimes(2);
			expect(active).toBe(0);
			expect(get(dirtyFields).size).toBe(0);
		});
		expect(maxActive).toBe(1);
		expect(order.sort()).toEqual(['research', 'risk']);
		// The dotted research path produced the full nested body.
		expect(updateSettingsSectionMock).toHaveBeenCalledWith('research', {
			research_settings: { strategy_creation_daily_budget: 6 },
		});
	});

	it('refuses to save while a numeric field is empty (null) and names the field', async () => {
		dirtyFields.set(new Set(['risk.max_daily_loss', 'risk.max_drawdown_pct']));
		originalValues.set({ 'risk.max_daily_loss': 200, 'risk.max_drawdown_pct': 30 });
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, {
			target,
			props: {
				currentValues: {
					// Cleared number input — SettingsFieldRow marks null.
					'risk.max_daily_loss': null,
					'risk.max_drawdown_pct': 25,
				},
			},
		});
		await flush();

		const buttons = Array.from(target.querySelectorAll('button')) as HTMLButtonElement[];
		const saveBtn = buttons.find((b) => (b.textContent || '').includes('Save all'));
		expect(saveBtn).toBeTruthy();
		saveBtn!.click();
		await flush();
		await flush();

		// Nothing was submitted — not even the valid sibling (refuse the whole save).
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		// Both fields stay dirty so nothing is silently lost.
		const dirty = get(dirtyFields);
		expect(dirty.has('risk.max_daily_loss')).toBe(true);
		expect(dirty.has('risk.max_drawdown_pct')).toBe(true);
		// The error names the offending field.
		expect(target.textContent || '').toContain("'Max daily loss' is empty");
	});

	it('asks for a typed LIVE before saving a switch to live trading', async () => {
		dirtyFields.set(new Set(['trading-mode.trading_mode', 'risk.max_daily_loss']));
		originalValues.set({ 'trading-mode.trading_mode': 'paper', 'risk.max_daily_loss': 200 });
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsSaveBar, {
			target,
			props: { currentValues: { 'trading-mode.trading_mode': 'live', 'risk.max_daily_loss': 150 } },
		});
		await flush();

		const saveBtn = Array.from(target.querySelectorAll('button')).find((b) => (b.textContent || '').includes('Save all'));
		saveBtn!.click();
		await flush();

		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		const rows = target.querySelector('[data-testid="confirm-dialog-rows"]')?.textContent || '';
		expect(rows).toContain('Paper → Live');
		expect(rows).toContain('200 → 150');
		const go = target.querySelector('[data-testid="confirm-dialog-go"]') as HTMLButtonElement;
		expect(go.disabled).toBe(true);
		const phrase = target.querySelector('[data-testid="confirm-dialog-phrase"]') as HTMLInputElement;
		phrase.value = 'live';
		phrase.dispatchEvent(new Event('input', { bubbles: true }));
		await flush();
		expect(go.disabled).toBe(false);
		go.click();
		await flush();
		await flush();

		expect(updateSettingsSectionMock).toHaveBeenCalledWith('trading-mode', { trading_mode: 'live' });
		expect(get(dirtyFields).size).toBe(0);
	});
});
