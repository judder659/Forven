import { afterEach, expect, it, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';
import { fireEvent } from '@testing-library/svelte';

const api = vi.hoisted(() => ({ submitIdea: vi.fn(), previewIdeaUrl: vi.fn(), getIdea: vi.fn() }));
vi.mock('$lib/api/ideas', () => api);
vi.mock('$lib/api/data', () => ({ getSymbols: vi.fn().mockResolvedValue(['BTC/USDT']) }));

import SubmitIdeaDialog from '$lib/components/lab/SubmitIdeaDialog.svelte';

let app: ReturnType<typeof mount> | null = null;
let target: HTMLDivElement;

async function settle(): Promise<void> {
	for (let i = 0; i < 8; i++) {
		await Promise.resolve();
		await tick();
	}
}

function setup(): void {
	target = document.createElement('div');
	document.body.append(target);
	app = mount(SubmitIdeaDialog, { target, props: { open: true } });
}

function button(label: string): HTMLButtonElement {
	return [...target.querySelectorAll('button')].find((b) => b.textContent?.trim() === label)!;
}

afterEach(async () => {
	if (app) await unmount(app);
	app = null;
	target?.remove();
	vi.clearAllMocks();
});

it('needs an idea or a URL before it can submit', async () => {
	setup();
	await settle();
	expect(button('Submit idea').disabled).toBe(true);
	await fireEvent.input(target.querySelector('textarea')!, { target: { value: 'Fade funding spikes on SOL' } });
	await settle();
	expect(button('Submit idea').disabled).toBe(false);
});

it('submits the idea with split markets and shows the queued task', async () => {
	api.submitIdea.mockResolvedValueOnce({ ok: true, task_id: 42 });
	setup();
	await settle();
	await fireEvent.input(target.querySelector('textarea')!, { target: { value: 'Fade funding spikes on SOL' } });
	const inputs = target.querySelectorAll('input');
	await fireEvent.input(inputs[1], { target: { value: 'SOL/USDT, ETH/USDT' } });
	await settle();
	await fireEvent.click(button('Submit idea'));
	await settle();
	expect(api.submitIdea).toHaveBeenCalledWith({
		submission_id: expect.any(String),
		text: 'Fade funding spikes on SOL',
		url: undefined,
		target_assets: ['SOL/USDT', 'ETH/USDT'],
		target_timeframes: undefined,
		notes: undefined,
	});
	expect(target.textContent).toContain('T42');
});

it('reuses a lost receipt and gives an intentional resubmission a fresh ID', async () => {
	api.submitIdea
		.mockRejectedValueOnce(new Error('Connection lost'))
		.mockResolvedValueOnce({ ok: true, task_id: 7, disposition: 'reused' })
		.mockResolvedValueOnce({ ok: true, task_id: 8, disposition: 'created' });
	setup();
	await settle();
	const fillAndSubmit = async (value: string) => {
		await fireEvent.input(target.querySelector('textarea')!, { target: { value } });
		await settle();
		await fireEvent.click(button('Submit idea'));
		await settle();
	};
	await fillAndSubmit('Test a breakout');
	expect(target.textContent).toContain('Connection lost');
	await fireEvent.click(button('Retry same submission'));
	await settle();
	expect(target.textContent).toContain('Already received as task T7');
	await fireEvent.click(button('Submit another'));
	await fillAndSubmit('Test a breakout');
	const ids = api.submitIdea.mock.calls.map(([request]) => request.submission_id);
	expect(ids[0]).toMatch(/^[a-zA-Z0-9_-]{16,128}$/);
	expect(ids[1]).toBe(ids[0]);
	expect(ids[2]).not.toBe(ids[0]);
	expect(target.textContent).toContain('Queued as task T8');
});

it('uses a fresh ID after explicitly discarding a failed submission', async () => {
	api.submitIdea.mockRejectedValueOnce(new Error('Lost')).mockResolvedValueOnce({ ok: true, task_id: 9 });
	setup();
	await settle();
	for (const value of ['One', 'Two']) {
		if (value === 'Two') {
			await fireEvent.click(button('Discard draft'));
			await settle();
		}
		await fireEvent.input(target.querySelector('textarea')!, { target: { value } });
		await settle();
		await fireEvent.click(button('Submit idea'));
		await settle();
	}
	const [first, second] = api.submitIdea.mock.calls;
	expect(first[0].submission_id).not.toBe(second[0].submission_id);
});

it('shows the backend error and keeps the form when the submit is refused', async () => {
	api.submitIdea.mockResolvedValueOnce({ ok: false, error: 'Could not read that URL.' });
	setup();
	await settle();
	await fireEvent.input(target.querySelectorAll('input')[0], { target: { value: 'https://example.com/post' } });
	await settle();
	await fireEvent.click(button('Submit idea'));
	await settle();
	expect(target.textContent).toContain('Could not read that URL.');
	expect(button('Submit idea')).toBeTruthy();
});

it('ignores a preview returned after the operator changed the link', async () => {
	let finish!: (value: object) => void;
	api.previewIdeaUrl.mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
	setup();
	await settle();
	const url = target.querySelector('input')!;
	await fireEvent.input(url, { target: { value: 'https://example.com/a' } });
	await fireEvent.click(button('Preview'));
	await fireEvent.input(url, { target: { value: 'https://example.com/b' } });
	finish({ ok: true, title: 'Stale article', content_preview: 'No longer selected' });
	await settle();
	expect(target.textContent).not.toContain('Stale article');
	expect(button('Preview').disabled).toBe(false);
});

it('keeps the submitted body unchanged while waiting for a receipt', async () => {
	let finish!: (value: object) => void;
	api.submitIdea.mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
	setup();
	await settle();
	await fireEvent.input(target.querySelector('textarea')!, { target: { value: 'Keep this draft' } });
	await fireEvent.click(button('Submit idea'));
	await settle();
	for (const field of target.querySelectorAll<HTMLInputElement>('input, textarea')) {
		expect(field.disabled).toBe(true);
	}
	finish({ ok: false, error: 'Retry with the same request' });
	await settle();
	expect(target.querySelector('textarea')!.disabled).toBe(false);
	expect(target.querySelector('[role=alert]')?.textContent).toContain('Retry with the same request');
});
