import { afterEach, describe, expect, it, vi } from 'vitest';
import { checkAccess, liveProtocols, signIn } from '$lib/api/browserAccess';
import { browserCredentials, fetchApi, forgetAccess } from '$lib/api/core';
import { load as loadDashboard } from '../routes/+page';

const demo = { apiKey: 'a/b+c==', operatorKey: 'owner-demo' };
const status = { granted: true, configured: true, api_required: true, operator_required: true };

afterEach(() => {
	window.sessionStorage.clear();
	window.localStorage.clear();
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

describe('dashboard access', () => {
	it('returns only permissions to the route and authenticates a signed-in tab', async () => {
		const request = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ ...status, ...demo }) });
		vi.stubGlobal('fetch', request);
		expect(await checkAccess()).toEqual(status);
		expect(liveProtocols()).toEqual([]);
		await signIn(demo);
		expect(localStorage.length).toBe(0);
		expect(browserCredentials()).toEqual(demo);
		expect(liveProtocols()).toEqual(['forven.v1', 'forven.auth.YS9iK2M9PQ']);
		await fetchApi('/jobs');
		const [url, init] = request.mock.calls[2];
		expect(url).toBe('/api/jobs');
		expect(init.headers.get('X-API-Key')).toBe(demo.apiKey);
		expect(init.headers.get('X-Operator-Key')).toBe(demo.operatorKey);
		forgetAccess();
		expect(liveProtocols()).toEqual([]);
		expect(browserCredentials()).toEqual({ apiKey: '', operatorKey: '' });
	});

	it('does not start the dashboard when sign-in is required', async () => {
		const request = vi.fn();
		vi.stubGlobal('fetch', request);
		const parent = async () => ({ access: { ...status, granted: false } });
		expect(await loadDashboard({ url: new URL('http://localhost/'), parent } as never)).toEqual({ fleet: null });
		expect(request).not.toHaveBeenCalled();
	});

	it('never saves, echoes or retries refused credentials', async () => {
		const request = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ ...status, granted: false }) });
		vi.stubGlobal('fetch', request);
		await expect(signIn(demo)).rejects.toThrow('Access was refused. Check the keys for this installation and try again.');
		expect(request).toHaveBeenCalledTimes(1);
		expect(request.mock.calls[0][0]).toBe('/api/health/access');
		expect(request.mock.calls[0][1]).toMatchObject({ cache: 'no-store', redirect: 'error' });
		expect(sessionStorage.length).toBe(0);
		expect(localStorage.length).toBe(0);
	});

	it('does not trust a malformed access response or a login redirect', async () => {
		const request = vi.fn()
			.mockResolvedValueOnce({ ok: true, json: async () => ({ ...status, granted: 'false' }) })
			.mockRejectedValueOnce(new TypeError('redirect'));
		vi.stubGlobal('fetch', request);
		expect(await checkAccess()).toBeNull();
		expect(await checkAccess()).toBeNull();
	});
});
