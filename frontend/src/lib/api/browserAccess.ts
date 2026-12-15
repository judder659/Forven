import { accessHeaders, apiUrl, browserCredentials, fetchWithLimit, rememberAccess, type BrowserCredentials } from './core';

export interface DashboardAccess {
	granted: boolean;
	api_required: boolean;
	operator_required: boolean;
	configured: boolean;
}

export function accessTarget(): URL {
	return new URL(apiUrl('/api'), window.location.href);
}

/** No API or operator keys are included in page data or web socket URLs. */
export async function checkAccess(keys = browserCredentials()): Promise<DashboardAccess | null> {
	try {
		const response = await fetchWithLimit(apiUrl('/health/access'), {
			headers: accessHeaders(keys), timeoutMs: 5_000, cache: 'no-store',
		});
		if (!response.ok) return null;
		const result = await response.json();
		const { granted, api_required, operator_required, configured } = result;
		if (![granted, api_required, operator_required, configured].every(value => typeof value === 'boolean')) return null;
		return { granted, api_required, operator_required, configured };
	} catch {
		return null;
	}
}

export async function signIn(keys: BrowserCredentials): Promise<void> {
	const result = await checkAccess(keys);
	if (!result) throw new Error('Could not reach Forven. Check the server and try again.');
	if (!result.configured) throw new Error('Set the missing access keys on the Forven server and restart it.');
	if (!result.granted) throw new Error('Access was refused. Check the keys for this installation and try again.');
	try {
		rememberAccess({
			apiKey: result.api_required ? keys.apiKey : '',
			operatorKey: result.operator_required ? keys.operatorKey : '',
		});
	} catch {
		throw new Error('This tab cannot store your session. Allow session storage for this site and try again.');
	}
}

export function liveProtocols(): string[] {
	const { apiKey } = browserCredentials();
	if (!apiKey) return [];
	const encoded = btoa(String.fromCharCode(...new TextEncoder().encode(apiKey)))
		.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
	return ['forven.v1', 'forven.auth.' + encoded];
}
