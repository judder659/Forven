// @vitest-environment node
import { EventEmitter } from 'node:events';
import { createServer, type Server } from 'node:http';
import { connect } from 'node:net';
import { networkInterfaces } from 'node:os';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { dashboardAllowsNetwork, guardServer, isLoopbackAddress, lanGuard } from '../../lan-guard';

describe('isLoopbackAddress', () => {
	it('accepts IPv4, IPv6 and mapped loopback', () => {
		for (const address of ['127.0.0.1', '127.1.2.3', '::1', '::ffff:127.0.0.1', 'localhost']) {
			expect(isLoopbackAddress(address)).toBe(true);
		}
	});

	it('rejects LAN, unspecified and missing addresses', () => {
		for (const address of ['192.168.1.20', '::ffff:10.0.0.5', 'fe80::1', '0.0.0.0', '::', '', undefined]) {
			expect(isLoopbackAddress(address)).toBe(false);
		}
	});
});

describe('dashboardAllowsNetwork', () => {
	it('stays local by default', () => {
		expect(dashboardAllowsNetwork({})).toBe(false);
		expect(dashboardAllowsNetwork({ FORVEN_BIND_HOST: '127.0.0.1' })).toBe(false);
	});

	it('opens only when the backend itself is bound beyond loopback', () => {
		expect(dashboardAllowsNetwork({ FORVEN_BIND_HOST: '0.0.0.0' })).toBe(true);
		expect(dashboardAllowsNetwork({ FORVEN_HOST: '192.168.1.5' })).toBe(true);
	});

	it('gives FORVEN_BIND_HOST precedence over FORVEN_HOST, like the backend', () => {
		expect(dashboardAllowsNetwork({ FORVEN_BIND_HOST: '127.0.0.1', FORVEN_HOST: '0.0.0.0' })).toBe(false);
	});
});

function lanAddress(): string | undefined {
	for (const entries of Object.values(networkInterfaces())) {
		for (const entry of entries ?? []) {
			if (entry.family === 'IPv4' && !entry.internal) return entry.address;
		}
	}
	return undefined;
}

function request(host: string, port: number): Promise<'served' | 'refused'> {
	return new Promise((resolve) => {
		const socket = connect({ host, port }, () => {
			socket.write(`GET / HTTP/1.1\r\nHost: ${host}\r\nConnection: close\r\n\r\n`);
		});
		let data = '';
		socket.on('data', (chunk) => (data += chunk.toString()));
		socket.on('error', () => resolve('refused'));
		socket.on('close', () => resolve(data.includes('200 OK') ? 'served' : 'refused'));
	});
}

describe('guardServer', () => {
	let server: Server | undefined;
	afterEach(() => new Promise<void>((done) => (server ? server.close(() => done()) : done())));

	async function start(): Promise<{ port: number; warnings: string[] }> {
		const warnings: string[] = [];
		server = createServer((_req, res) => res.end('ok'));
		guardServer(server, (message) => warnings.push(message));
		await new Promise<void>((done, reject) => {
			server!.once('error', reject);
			server!.listen(0, '0.0.0.0', () => {
				server!.off('error', reject);
				done();
			});
		});
		const address = server.address();
		return { port: typeof address === 'object' && address ? address.port : 0, warnings };
	}

	it('serves this computer', async () => {
		const { port } = await start();
		expect(await request('127.0.0.1', port)).toBe('served');
	});

	it('refuses another device and says how to allow it', async () => {
		const lan = lanAddress();
		if (!lan) return; // no non-loopback interface in this environment
		const { port, warnings } = await start();
		expect(await request(lan, port)).toBe('refused');
		expect(warnings).toHaveLength(1);
		expect(warnings[0]).toContain('FORVEN_BIND_HOST');
	});
});

describe('dashboard connection policy before request handling', () => {
	it('closes every nonlocal connection before the next listener, with one warning per address', () => {
		const server = new EventEmitter();
		const warning = vi.fn();
		const handled: boolean[] = [];
		server.on('connection', socket => handled.push(socket.destroy.mock.calls.length === 0));
		guardServer(server as Server, warning);
		for (const remoteAddress of ['::1', '::ffff:127.0.0.1', '192.168.1.20', '192.168.1.20', undefined]) {
			server.emit('connection', { remoteAddress, destroy: vi.fn() });
		}
		expect(handled).toEqual([true, true, false, false, false]);
		expect(warning).toHaveBeenCalledTimes(2);
		expect(warning.mock.calls[0][0]).toContain('FORVEN_BIND_HOST');
	});
});

describe('public Vite proxy checks', () => {
	const env = { FORVEN_BIND_HOST: '0.0.0.0', FORVEN_API_KEY: 'fixture-api', FORVEN_OPERATOR_KEY: 'fixture-op' };
	const target = 'http://127.0.0.1:8003';
	const expected = { configured: true, granted: false, api_required: true, operator_required: true };
	async function configure(values: Record<string, string>, preview = false, api = target) {
		const plugin = lanGuard(values);
		const config = { proxy: { '/api': { target: api } } };
		const server = { httpServer: new EventEmitter(), config: { server: config, preview: config } };
		const hook = preview ? plugin.configurePreviewServer : plugin.configureServer;
		if (typeof hook !== 'function') throw new Error('Expected a server hook');
		await (hook as (s: unknown) => unknown)(server);
		return server;
	}
	afterEach(() => vi.unstubAllGlobals());

	it('never probes on a local launch, even with a wildcard command line', async () => {
		const probe = vi.fn();
		vi.stubGlobal('fetch', probe);
		const { httpServer } = await configure({});
		expect(httpServer.listenerCount('connection')).toBe(1);
		expect(probe).not.toHaveBeenCalled();
	});

	it.each([true, false])('refuses a public listener without both keys, preview=%s', async (preview) => {
		const probe = vi.fn();
		vi.stubGlobal('fetch', probe);
		for (const key of ['FORVEN_API_KEY', 'FORVEN_OPERATOR_KEY']) {
			await expect(configure({ ...env, [key]: ' ' }, preview)).rejects.toThrow(/both/);
		}
		expect(probe).not.toHaveBeenCalled();
	});

	it.each([{}, { ...expected, granted: true }, { ...expected, api_required: false },
		{ ...expected, operator_required: false }, { ...expected, configured: false }])('refuses an unprotected API (%j)', async (access) => {
		vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json(access)));
		await expect(configure(env)).rejects.toThrow(/access/);
	});

	it('checks the exact API without sending secrets or following redirects', async () => {
		const probe = vi.fn().mockResolvedValue(Response.json(expected));
		vi.stubGlobal('fetch', probe);
		await expect(configure(env, false, 'http://other.invalid:8003')).rejects.toThrow(/address/);
		expect(probe).not.toHaveBeenCalled();
		const { httpServer } = await configure(env, true);
		expect(httpServer.listenerCount('connection')).toBe(0);
		expect(probe).toHaveBeenCalledWith(target + '/api/health/access', expect.objectContaining({ redirect: 'error', credentials: 'omit' }));
		expect(JSON.stringify(probe.mock.calls)).not.toContain('fixture-');
	});
});
