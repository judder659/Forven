import { afterEach, describe, expect, it, vi } from 'vitest';

afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.resetModules();
    window.localStorage.clear();
    window.sessionStorage.clear();
    vi.restoreAllMocks();
});

describe('backend identity', () => {
    it('uses the local backend and OS browser handoff in a Tauri webview', async () => {
        vi.stubEnv('VITE_API_BASE', '');
        const invoke = vi.fn().mockResolvedValue(undefined);
        vi.stubGlobal('__TAURI__', { core: { invoke } });
        const { API_BASE } = await import('../lib/api/core');
        const { isInTauri, openExternal } = await import('../lib/external-open');
        expect(API_BASE).toBe('http://127.0.0.1:8003/api');
        expect(isInTauri()).toBe(true);
        await expect(openExternal('https://provider.invalid/authorize')).resolves.toBe(true);
        expect(invoke).toHaveBeenCalledOnce();
        expect(invoke).toHaveBeenCalledWith('plugin:opener|open_url', { url: 'https://provider.invalid/authorize' });
    });

    it('honors a configured relative proxy', async () => {
        vi.stubEnv('VITE_API_BASE', '/api');
        vi.resetModules();
        const { API_BASE } = await import('../lib/api/core');
        expect(API_BASE).toBe('/api');
        const { getForvenLiveWebSocketUrls } = await import('../lib/api/forven');
        expect(getForvenLiveWebSocketUrls()).toEqual([`ws://${window.location.host}/api/ws/live`]);
    });

    it('never redirects requests or credentials to a second installation after failure', async () => {
        vi.stubEnv('VITE_API_BASE', 'http://127.0.0.1:8017/api');
        vi.resetModules();
        window.localStorage.setItem('forven_operator_key', 'test-key');
        const fetch = vi.fn().mockRejectedValue(new TypeError('connection refused'));
        vi.stubGlobal('fetch', fetch);
        const { fetchApi, ACTIVE_API_BASE } = await import('../lib/api/core');
        await expect(fetchApi('/strategies')).rejects.toThrow();
        expect(fetch).toHaveBeenCalledTimes(1);
        expect(fetch.mock.calls[0][0]).toBe('http://127.0.0.1:8017/api/strategies');
        expect(ACTIVE_API_BASE).toBe('http://127.0.0.1:8017/api');
        const { getForvenLiveWebSocketUrls } = await import('../lib/api/forven');
        expect(getForvenLiveWebSocketUrls()).toEqual(['ws://127.0.0.1:8017/api/ws/live']);
    });

    it.each(['//untrusted.example/api', 'https://user:pass@test.invalid', '/api?key=test', '/\\other/api'])(
        'rejects an ambiguous or credential-bearing base %s', async base => {
            vi.stubEnv('VITE_API_BASE', base);
            vi.resetModules();
            await expect(import('../lib/api/core')).rejects.toThrow(/VITE_API_BASE/);
        },
    );

    it.each(['https://invalid.example/a', '//invalid.example/a', '/api/../file', '/%2e%2e/file', '\\invalid.example'])(
        'keeps authenticated requests under the selected API root for %s', async endpoint => {
            window.localStorage.setItem('forven_api_key', 'dummy');
            const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
            vi.stubGlobal('fetch', fetch);
            const { fetchApi, fetchApiStream } = await import('../lib/api/core');
            await expect(fetchApi(endpoint)).rejects.toThrow(/API path/);
            await expect(fetchApiStream(endpoint, { method: 'POST' })).rejects.toThrow(/API path/);
            expect(fetch).not.toHaveBeenCalled();
        },
    );

    it('does not reuse browser keys belonging to a different backend', async () => {
        vi.stubEnv('VITE_API_BASE', 'https://second.invalid/api');
        vi.resetModules();
        window.localStorage.setItem('forven_api_key', 'previous');
        const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
        vi.stubGlobal('fetch', fetch);
        const { fetchApi } = await import('../lib/api/core');
        await fetchApi('/data');
        expect(fetch.mock.calls[0][1].headers.has('X-API-Key')).toBe(false);
    });

    it('sends both keys on exports and multipart uploads and refuses redirects', async () => {
        window.localStorage.setItem('forven_api_key', 'api-demo');
        window.localStorage.setItem('forven_operator_key', 'op-demo');
        const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}), blob: async () => new Blob() });
        vi.stubGlobal('fetch', fetch);
        const { uploadCSV, previewCSV, downloadDataset, downloadAllTimeframes } = await import('../lib/api/data');
        const { uploadStrategy } = await import('../lib/api/backtesting');
        const { fetchApiStream } = await import('../lib/api/core');
        const csv = new File(['data'], 'test.csv');
        await previewCSV(csv);
        await uploadCSV(csv, 'BTC', '1h');
        await uploadStrategy(new File(['stub'], 'example.py'));
        await downloadDataset('BTC', '1h');
        await downloadAllTimeframes('BTC');
        await fetchApiStream('/brain/chat', { method: 'POST', redirect: 'follow' });
        expect(fetch).toHaveBeenCalledTimes(6);
        for (const [, init] of fetch.mock.calls) {
            expect(init.redirect).toBe('error');
            expect(init.headers.get('X-API-Key')).toBe('api-demo');
            expect(init.headers.get('X-Operator-Key')).toBe('op-demo');
            if (init.body instanceof FormData) expect(init.headers.has('Content-Type')).toBe(false);
        }
    });

    it('treats an interrupted response body as an unknown write and never retries', async () => {
        const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => { throw new TypeError('truncated'); } });
        vi.stubGlobal('fetch', fetch);
        const { fetchApi, ApiOutcomeUnknownError } = await import('../lib/api/core');
        await expect(fetchApi('/actions', { method: 'POST' })).rejects.toBeInstanceOf(ApiOutcomeUnknownError);
        expect(fetch).toHaveBeenCalledTimes(1);
    });

    it('accepts an empty success response without a JSON parse failure', async () => {
        const fetch = vi.fn().mockResolvedValue({ ok: true, status: 204, json: vi.fn().mockRejectedValue(new SyntaxError()) });
        vi.stubGlobal('fetch', fetch);
        const { fetchApi } = await import('../lib/api/core');
        await expect(fetchApi('/actions', { method: 'DELETE' })).resolves.toBeUndefined();
        expect(fetch).toHaveBeenCalledTimes(1);
    });

    it('enforces the deadline when callers also supply cancellation', async () => {
        let sent!: AbortSignal;
        const deadline = new AbortController();
        const caller = new AbortController();
        vi.spyOn(AbortSignal, 'timeout').mockReturnValue(deadline.signal);
        vi.stubGlobal('fetch', vi.fn((_url, { signal }) => {
            sent = signal;
            return Promise.resolve({ ok: true });
        }));
        const { fetchWithLimit } = await import('../lib/api/core');
        await fetchWithLimit('/api/jobs', { signal: caller.signal });
        deadline.abort(new DOMException('deadline', 'TimeoutError'));
        expect(sent.aborted).toBe(true);
        expect(sent.reason.name).toBe('TimeoutError');
        expect(caller.signal.aborted).toBe(false);
    });

    it('removes an abandoned queued call before a network slot opens', async () => {
        let unblock!: () => void;
        const busy = new Promise<void>(resolve => { unblock = resolve; });
        const fetch = vi.fn(async () => { await busy; return { ok: true }; });
        vi.stubGlobal('fetch', fetch);
        const { fetchWithLimit } = await import('../lib/api/core');
        const requests = Array.from({ length: 50 }, () => fetchWithLimit('/api/jobs'));
        await Promise.resolve();
        expect(fetch).toHaveBeenCalledTimes(50);
        const controller = new AbortController();
        const abandoned = fetchWithLimit('/api/jobs', { signal: controller.signal }).catch(error => error.name);
        controller.abort();
        const beforeRelease = await Promise.race([abandoned, new Promise(r => setTimeout(() => r('still queued'), 25))]);
        unblock();
        await Promise.all([...requests, abandoned]);
        expect(beforeRelease).toBe('AbortError');
        expect(fetch).toHaveBeenCalledTimes(50);
        await fetchWithLimit('/api/jobs');
        expect(fetch).toHaveBeenCalledTimes(51);
    });

    it('never includes the browser API key in a websocket URL', async () => {
        window.localStorage.setItem('forven_api_key', 'demo-key');
        const { getForvenLiveWebSocketUrls } = await import('../lib/api/forven');
        expect(getForvenLiveWebSocketUrls()).toEqual([`ws://${window.location.host}/api/ws/live`]);
    });
});
