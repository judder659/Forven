import type { Server } from 'node:http';
import type { Socket } from 'node:net';
import type { Plugin } from 'vite';

// An independent Vite launch can listen on a wildcard address even with a
// local-only API. Guard the socket itself (including WS upgrades) by default.
// A public dashboard must proxy the protected API started for that listener.
export function isLoopbackAddress(address: string | undefined | null): boolean {
	if (!address) return false;
	const value = address.trim().toLowerCase();
	if (value === '::1' || value === 'localhost') return true;
	const v4 = value.startsWith('::ffff:') ? value.slice('::ffff:'.length) : value;
	return v4.startsWith('127.');
}

// Mirrors api_security.resolved_bind_host: FORVEN_BIND_HOST, then FORVEN_HOST.
export function dashboardAllowsNetwork(env: Record<string, string | undefined>): boolean {
	for (const name of ['FORVEN_BIND_HOST', 'FORVEN_HOST']) {
		const value = (env[name] ?? '').trim();
		if (value) return !isLoopbackAddress(value);
	}
	return false;
}

export function guardServer(httpServer: Server, log: (message: string) => void = console.warn): void {
	const warned = new Set<string>();
	httpServer.prependListener('connection', (socket: Socket) => {
		const remote = socket.remoteAddress;
		if (isLoopbackAddress(remote)) return;
		const key = remote ?? 'unknown';
		if (warned.size < 64 && !warned.has(key)) {
			warned.add(key);
			log(
				`[forven] Refused a dashboard connection from ${key}. The dashboard only accepts this ` +
					'computer. To use it from other devices, set FORVEN_BIND_HOST=0.0.0.0 together with ' +
					'FORVEN_API_KEY and FORVEN_OPERATOR_KEY in .env.'
			);
		}
		socket.destroy();
	});
}

type Environment = Record<string, string | undefined>;

function publicApiOrigin(env: Environment): string {
	const host = env.FORVEN_BIND_HOST?.trim() || env.FORVEN_HOST?.trim() || '';
	const probe = host === '0.0.0.0' ? '127.0.0.1' : host === '::' ? '[::1]'
		: host.includes(':') && !host.startsWith('[') ? `[${host}]` : host;
	return new URL(`http://${probe}:${env.FORVEN_PORT || '8003'}`).origin;
}

async function checkPublicApi(env: Environment, target: unknown): Promise<void> {
	if (!env.FORVEN_API_KEY?.trim() || !env.FORVEN_OPERATOR_KEY?.trim()) {
		throw new Error('Public dashboard access requires both FORVEN_API_KEY and FORVEN_OPERATOR_KEY. Set both or use a loopback address.');
	}
	const origin = publicApiOrigin(env);
	if (typeof target !== 'string' || new URL(target).href !== origin + '/') {
		throw new Error('Use the API address from the Forven launcher for a public dashboard.');
	}
	// A separately launched dashboard can have different environment variables
	// from its upstream. Verify the anonymous access challenge, sending no keys.
	try {
		const response = await fetch(origin + '/api/health/access', {
			redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(3000),
		});
		const access = response.ok ? await response.json() : null;
		if (access?.configured === true && access.granted === false &&
			access.api_required === true && access.operator_required === true) return;
	} catch {
		// The same guidance applies to offline, redirected and malformed replies.
	}
	throw new Error('Cannot confirm API access controls. Start the protected Forven backend before opening a public dashboard.');
}

export function lanGuard(env: Environment = process.env): Plugin {
	const apply = async (httpServer: Server | null | undefined, proxy: string | { target?: unknown } | undefined) => {
		if (!dashboardAllowsNetwork(env)) {
			if (httpServer) guardServer(httpServer);
			return;
		}
		await checkPublicApi(env, typeof proxy === 'string' ? proxy : proxy?.target);
	};
	return {
		name: 'forven-lan-guard',
		async configureServer(server) {
			await apply(server.httpServer as Server | null, server.config.server.proxy?.['/api']);
		},
		async configurePreviewServer(server) {
			await apply(server.httpServer as Server | null, server.config.preview.proxy?.['/api']);
		}
	};
}
