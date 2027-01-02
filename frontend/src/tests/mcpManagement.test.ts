import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const api = vi.hoisted(() => ({
	getMCPServer: vi.fn(), updateMCPServer: vi.fn(), deleteMCPServer: vi.fn(),
	listMCPServerTools: vi.fn(), testMCPServer: vi.fn(), listMCPServers: vi.fn(), createMCPServer: vi.fn(),
}));
const navigation = vi.hoisted(() => ({ beforeNavigate: vi.fn(), goto: vi.fn() }));
vi.mock('$lib/api/mcp', () => api);
vi.mock('$app/navigation', () => navigation);
vi.mock('$app/stores', () => ({
	page: { subscribe(update: (state: { params: { name: string } }) => void) {
		update({ params: { name: 'private' } });
		return () => {};
	} },
}));

import Details from '../routes/integrations/mcp/[name]/+page.svelte';
import List from '../routes/integrations/mcp/+page.svelte';
import { credentials, privateUrl, savedFields } from '$lib/utils/mcpServerDraft';
import { ApiError } from '$lib/api/core';

const local = {
	name: 'private', transport: 'stdio', command: 'example', args: [null, null],
	env: { KEY: null, KEEP: null }, headers: {}, tools_include: null, tools_exclude: [],
	enabled: false, updated_at: 'v1', last_error: 'hidden-output',
};
let target: HTMLElement;
let app: ReturnType<typeof mount> | null;

async function settle() {
	for (let i = 0; i < 8; i++) await tick();
}

async function click(text: string) {
	const button = [...target.querySelectorAll('button')].find((b) => b.textContent?.trim() === text);
	if (!button) throw new Error('No button ' + text);
	button.click();
	await settle();
}

async function fill(selector: string, value: string) {
	const field = target.querySelector<HTMLInputElement>(selector)!;
	field.value = value;
	field.dispatchEvent(new Event('input', { bubbles: true }));
	await settle();
}

beforeEach(() => {
	for (const mock of [...Object.values(api), ...Object.values(navigation)]) mock.mockReset();
	vi.spyOn(window, 'confirm').mockReturnValue(false);
	api.getMCPServer.mockResolvedValue(local);
	api.listMCPServers.mockResolvedValue({ servers: [local] });
	target = document.createElement('div');
	document.body.appendChild(target);
});

afterEach(async () => {
	if (app) await unmount(app);
	app = null;
	target.remove();
	vi.restoreAllMocks();
});

describe('MCP server management', () => {
	it('never starts a disabled server by reading settings or cancelling a probe or enable action', async () => {
		app = mount(Details, { target });
		await settle();
		expect(target.textContent).toContain('No check has run');
		expect(target.textContent).not.toContain('hidden-output');
		await click('Check tools');
		await click('Test connection');
		await click('Enable');
		expect(window.confirm).toHaveBeenCalledTimes(3);
		expect(api.listMCPServerTools).not.toHaveBeenCalled();
		expect(api.testMCPServer).not.toHaveBeenCalled();
		expect(api.updateMCPServer).not.toHaveBeenCalled();
	});

	it.each([
		{ view: Details, button: 'Test connection', probe: api.testMCPServer, read: api.getMCPServer },
		{ view: Details, button: 'Check tools', probe: api.listMCPServerTools, read: api.getMCPServer },
		{ view: List, button: 'Test', probe: api.testMCPServer, read: api.listMCPServers },
	])('rechecks the settings when a reviewed server has changed for $button', async ({ view, button, probe, read }) => {
		vi.mocked(window.confirm).mockReturnValue(true);
		probe.mockRejectedValue(new ApiError(409, 'private conflict details'));
		app = mount(view, { target });
		await settle();
		await click(button);
		expect(probe).toHaveBeenCalledExactlyOnceWith('private', 'v1');
		expect(read).toHaveBeenCalledTimes(2);
		expect(target.textContent).toMatch(/changed.*review/i);
		expect(target.textContent).not.toContain('private conflict details');
	});

	it('preserves masked values and argument boundaries during a partial edit', async () => {
		app = mount(Details, { target });
		await settle();
		await click('Edit');
		expect(target.querySelectorAll('input[type=password]')).toHaveLength(2);
		await fill('[aria-label="environment variable 1 value"]', '  new value  ');
		const cancel = vi.fn();
		navigation.beforeNavigate.mock.calls[0][0]({ cancel });
		expect(cancel).toHaveBeenCalled();
		await click('Save changes');
		expect(api.updateMCPServer).toHaveBeenCalledWith('private', {
			expected_updated_at: 'v1', command: 'example', tools_include: null, tools_exclude: [],
			env: { KEY: '  new value  ', KEEP: null },
		});
		expect(target.querySelector('input[type=password]')).toBeNull();
		expect(api.listMCPServerTools).not.toHaveBeenCalled();
	});

	it('round trips untouched saved filters during an unrelated configuration edit', async () => {
		api.getMCPServer.mockResolvedValue({ ...local, tools_include: ['docs,legacy'], tools_exclude: ['reports,legacy'] });
		app = mount(Details, { target });
		await settle();
		await click('Edit');
		await fill('[aria-label="environment variable 1 value"]', 'new value');
		await click('Save changes');
		expect(api.updateMCPServer).toHaveBeenCalledExactlyOnceWith('private', expect.objectContaining({
			tools_include: ['docs,legacy'], tools_exclude: ['reports,legacy'],
		}));
	});

	it('permits explicit removal and argument replacement without splitting paths', async () => {
		app = mount(Details, { target });
		await settle();
		await click('Edit');
		target.querySelector<HTMLButtonElement>('[aria-label="Remove environment variable 1"]')!.click();
		target.querySelector<HTMLInputElement>('input[type=checkbox]')!.click();
		await settle();
		await click('Add argument');
		await fill('[aria-label="Argument 1"]', '/path with spaces');
		await click('Save changes');
		expect(api.updateMCPServer).toHaveBeenCalledWith('private', expect.objectContaining({
			expected_updated_at: 'v1', env: { KEEP: null }, args: ['/path with spaces'],
		}));
	});

	it('keeps the private URL on unrelated edits, and avoids echoing a failed update', async () => {
		api.getMCPServer.mockResolvedValue({
			...local, command: null, transport: 'http', url_configured: true, headers: { Authorization: null },
		});
		api.updateMCPServer.mockRejectedValue(new Error('private-error-data'));
		app = mount(Details, { target });
		await settle();
		await click('Edit');
		expect(target.querySelector<HTMLInputElement>('[placeholder="Keep saved URL"]')!.type).toBe('password');
		await click('Save changes');
		expect(api.updateMCPServer).toHaveBeenCalledWith('private', {
			expected_updated_at: 'v1', headers: { Authorization: null }, tools_include: null, tools_exclude: [],
		});
		expect(target.textContent).toContain('Could not save');
		expect(target.textContent).not.toContain('private-error-data');
	});

	it('guards the create and test actions, then clears cancelled secrets', async () => {
		app = mount(List, { target });
		await settle();
		await click('Test');
		expect(api.testMCPServer).not.toHaveBeenCalled();
		await click('+ Add Server');
		await fill('[placeholder="my-fs-server"]', 'new');
		await fill('[placeholder="npx"]', 'example');
		await fill('[placeholder="API_KEY"]', 'KEY');
		await fill('[placeholder="value"]', 'replacement');
		await click('Create');
		expect(api.createMCPServer).not.toHaveBeenCalled();
		vi.mocked(window.confirm).mockReturnValue(true);
		await click('Cancel');
		await click('+ Add Server');
		expect(target.querySelector<HTMLInputElement>('[placeholder="value"]')!.value).toBe('');
	});

	it('requires a deliberate delete with the exact revision that was displayed', async () => {
		app = mount(Details, { target });
		await settle();
		await click('Delete');
		expect(api.deleteMCPServer).not.toHaveBeenCalled();
		vi.mocked(window.confirm).mockReturnValue(true);
		await click('Delete');
		expect(api.deleteMCPServer).toHaveBeenCalledWith('private', 'v1');
		expect(navigation.goto).toHaveBeenCalledWith('/integrations/mcp');
	});

	it('does not expose stored values or accept ambiguous credentials', () => {
		expect(savedFields({ Secret: 'legacy-plaintext' })).toEqual([{ key: 'Secret', value: '', saved: true }]);
		expect(() => credentials([{ key: 'Test', value: 'x' }, { key: 'test', value: 'y' }], true)).toThrow('duplicate');
		expect(() => privateUrl('https://name:pass@example.org')).toThrow('header fields');
		expect(privateUrl(' https://example.org/private ')).toBe('https://example.org/private');
	});
});
