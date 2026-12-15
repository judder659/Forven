/** One installation for HTTP, streams, downloads and live events. */
const DEFAULT_API_ORIGIN = 'http://127.0.0.1:8003';
const PAGE_URL = typeof window !== 'undefined' ? window.location.href : DEFAULT_API_ORIGIN;

function resolveApiBase(): string {
	const configured = (import.meta.env.VITE_API_BASE ?? '').trim();
	if (configured) {
		if (/^(?:\/(?!\/)|https?:\/\/[^/])/i.test(configured) && !/[\\?#\s]/.test(configured)) {
			try {
				const parsed = new URL(configured, PAGE_URL);
				if (!parsed.username && !parsed.password && !parsed.pathname.includes('//')) {
					const path = parsed.pathname.replace(/\/$/, '');
					return (configured.startsWith('/') ? '' : parsed.origin) + path;
				}
			} catch { /* Explain the configuration problem below without printing credentials. */ }
		}
		throw new Error('VITE_API_BASE must be an HTTP(S) URL or path without credentials, query or fragment.');
	}
	if (typeof window === 'undefined' || '__TAURI_INTERNALS__' in window || '__TAURI__' in window) {
		return `${DEFAULT_API_ORIGIN}/api`;
	}
	return '/api';
}

export const API_BASE = resolveApiBase();
export const ACTIVE_API_BASE = API_BASE;
const root = API_BASE.endsWith('/api') ? API_BASE : `${API_BASE}/api`;
const installation = new URL(root, PAGE_URL);

export function apiUrl(endpoint: string): string {
	// No endpoint may choose the destination for a request carrying credentials.
	if (/(^[a-z][\w+.-]*:|^\/\/|[\\#\r\n])/i.test(endpoint) || endpoint !== endpoint.trim()) {
		throw new Error('Expected a relative API path.');
	}
	const path = endpoint.startsWith('/') ? endpoint : `/${endpoint}`;
	const suffix = path === '/api' ? '' : path.startsWith('/api/') ? path.slice(4) : path;
	const url = root + suffix;
	const resolved = new URL(url, PAGE_URL);
	if (resolved.origin !== installation.origin ||
		(resolved.pathname !== installation.pathname && !resolved.pathname.startsWith(installation.pathname + '/'))) {
		throw new Error('Expected an API path within the selected installation.');
	}
	return url;
}

function parseHealthResponse(payload: string | Record<string, unknown> | null | undefined): { status: string;[key: string]: unknown } | null {
	try {
		const parsed = typeof payload === 'string'
			? JSON.parse(payload) as { status?: string;[key: string]: unknown }
			: payload;
		if (parsed && typeof parsed === 'object' && typeof parsed.status === 'string') {
			return parsed as { status: string;[key: string]: unknown };
		}
		return null;
	} catch {
		return null;
	}
}

async function readHealthPayload(response: Response): Promise<{ status: string;[key: string]: unknown } | null> {
	try {
		if (typeof response.text === 'function') {
			const bodyText = await response.text();
			if (bodyText) {
				const parsed = parseHealthResponse(bodyText);
				if (parsed) return parsed;
			}
		}
	} catch {
		// Fall through to JSON parse path.
	}
	try {
		if (typeof response.json === 'function') {
			const bodyJson = await response.json();
			return parseHealthResponse(bodyJson);
		}
	} catch {
		return null;
	}
	return null;
}

function isRetryableNetworkError(error: unknown): boolean {
	if (typeof DOMException !== 'undefined' && error instanceof DOMException) {
		return error.name === 'AbortError' || error.name === 'TimeoutError';
	}
	return error instanceof Error && error.name === 'TypeError';
}

export type BrowserCredentials = { apiKey: string; operatorKey: string };
const sessionKey = `forven.access.v1:${installation.href}`;
const legacyOrigin = API_BASE === '/api';

export function browserCredentials(): BrowserCredentials {
	const empty = { apiKey: '', operatorKey: '' };
	if (typeof window === 'undefined') return empty;
	try {
		const saved = sessionStorage.getItem(sessionKey);
		if (saved) {
			const value = JSON.parse(saved);
			if (typeof value?.apiKey === 'string' && typeof value?.operatorKey === 'string') return value;
			return empty;
		}
		// Old installs used unscoped browser storage. Never send those keys
		// to an explicitly configured second backend or persist new ones here.
		if (legacyOrigin) return {
			apiKey: (localStorage.getItem('forven_api_key') ?? '').trim(),
			operatorKey: (localStorage.getItem('forven_operator_key') ?? '').trim(),
		};
	} catch { /* Private windows and invalid old data start signed out. */ }
	return empty;
}

export function rememberAccess(keys: BrowserCredentials): void {
	sessionStorage.setItem(sessionKey, JSON.stringify(keys));
}

export function forgetAccess(): void {
	sessionStorage.removeItem(sessionKey);
	if (legacyOrigin) {
		localStorage.removeItem('forven_api_key');
		localStorage.removeItem('forven_operator_key');
	}
}

export function accessHeaders(keys: BrowserCredentials, headers?: HeadersInit): Headers {
	const result = new Headers(headers);
	if (keys.apiKey && !result.has('X-API-Key')) result.set('X-API-Key', keys.apiKey);
	if (keys.operatorKey && !result.has('X-Operator-Key')) result.set('X-Operator-Key', keys.operatorKey);
	return result;
}

/** Default request timeout in milliseconds */
export const DEFAULT_TIMEOUT_MS = 30_000;

/** Extended timeout for computationally expensive operations (scorecard, robustness, etc.) */
export const LONG_TIMEOUT_MS = 120_000;
export const AUTOPILOT_TIMEOUT_MS = 12_000;

const MAX_CONCURRENT = 50;
let _inFlight = 0;
const _queue = new Set<() => void>();

function acquireSlot(signal: AbortSignal): Promise<void> {
	if (signal.aborted) return Promise.reject(signal.reason);
	if (_inFlight < MAX_CONCURRENT) {
		_inFlight++;
		return Promise.resolve();
	}
	return new Promise<void>((resolve, reject) => {
		function start(): void {
			signal.removeEventListener('abort', cancel);
			_queue.delete(start);
			_inFlight++;
			resolve();
		}
		function cancel(): void {
			_queue.delete(start);
			reject(signal.reason);
		}
		_queue.add(start);
		signal.addEventListener('abort', cancel, { once: true });
	});
}

function releaseSlot(): void {
	_inFlight--;
	const next = _queue.values().next().value;
	if (next) next();
}

export class ApiError extends Error {
	status: number;
	payload: unknown;

	constructor(status: number, message: string, payload?: unknown) {
		super(message);
		this.name = 'ApiError';
		this.status = status;
		this.payload = payload;
	}
}

export class ApiOutcomeUnknownError extends Error {
	method: string;
	endpoint: string;

	constructor(method: string, endpoint: string) {
		super(
			`${method} ${endpoint} lost its network response. The operation may have completed. ` +
				'Check current state before trying again.',
		);
		this.name = 'ApiOutcomeUnknownError';
		this.method = method;
		this.endpoint = endpoint;
	}
}

export function isNotFoundError(error: unknown): boolean {
	if (error instanceof ApiError) return error.status === 404;
	if (!(error instanceof Error)) return false;
	return error.message === 'Not Found' || error.message.includes('HTTP 404');
}

export function isRouteMissingError(error: unknown): boolean {
	if (error instanceof ApiError) {
		if (error.status !== 404) return false;
		const message = String(error.message || '').trim().toLowerCase();
		return message === 'not found' || message === 'http 404';
	}
	if (!(error instanceof Error)) return false;
	const message = String(error.message || '').trim().toLowerCase();
	return message === 'not found' || message === 'http 404';
}

interface LimitedFetchOptions extends RequestInit {
	timeoutMs?: number;
}

export async function fetchWithLimit(url: string, options: LimitedFetchOptions = {}): Promise<Response> {
	const { timeoutMs = DEFAULT_TIMEOUT_MS, signal, ...requestInit } = options;
	const deadline = AbortSignal.timeout(timeoutMs);
	const requestSignal = signal ? AbortSignal.any([signal, deadline]) : deadline;
	await acquireSlot(requestSignal);
	try {
		requestSignal.throwIfAborted();
		return await fetch(url, {
			...requestInit,
			redirect: 'error',
			signal: requestSignal,
		});
	} finally {
		releaseSlot();
	}
}

function parseErrorPayload(raw: string): { detail: string; payload: unknown } {
	const fallback = raw.trim();
	if (!fallback) {
		return { detail: 'Unknown error', payload: null };
	}
	try {
		const parsed = JSON.parse(raw) as { detail?: unknown; message?: unknown; error?: unknown };
		const detailSource = parsed?.detail ?? parsed?.message ?? parsed?.error;
		if (typeof detailSource === 'string' && detailSource.trim()) {
			return { detail: detailSource.trim(), payload: parsed };
		}
		if (detailSource && typeof detailSource === 'object') {
			return { detail: JSON.stringify(detailSource), payload: parsed };
		}
		return { detail: fallback, payload: parsed };
	} catch {
		// Response isn't JSON. Preserve text for debugging instead of "Unknown error".
		return { detail: fallback, payload: { raw: fallback } };
	}
}

export function deskReviewHeaders(scope?: string, positionReview?: string): Record<string, string> {
	const headers: Record<string, string> = {};
	if (scope !== undefined) headers['X-Forven-Account-Scope'] = scope;
	if (positionReview !== undefined) headers['X-Forven-Position-Review'] = positionReview;
	return headers;
}

function mutation(method: string): boolean {
	return !['GET', 'HEAD', 'OPTIONS'].includes(method);
}

export async function fetchApi<T>(endpoint: string, options: LimitedFetchOptions = {}): Promise<T> {
	const response = await fetchApiStream(endpoint, options);
	const method = (options.method ?? 'GET').toUpperCase();
	if (response.status === 204 || response.status === 205 || method === 'HEAD') return undefined as T;
	try {
		return await response.json();
	} catch (error) {
		if (mutation(method)) throw new ApiOutcomeUnknownError(method, endpoint.split('?')[0]);
		if (error instanceof SyntaxError) {
			throw new ApiError(response.status, 'The backend returned an unreadable response. Check the connection and try again.');
		}
		throw error;
	}
}

/** All request types use one authenticated destination. Never replay a mutation. */
export async function fetchApiStream(endpoint: string, options: LimitedFetchOptions = {}): Promise<Response> {
	const method = (options.method ?? 'GET').toUpperCase();
	const requestUrl = apiUrl(endpoint);
	const headers = accessHeaders(browserCredentials(), options.headers);
	const isFormData = typeof FormData !== 'undefined' && options.body instanceof FormData;
	if (!isFormData && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
	let response: Response;
	try {
		response = await fetchWithLimit(requestUrl, { ...options, headers });
	} catch (error) {
		if (isRetryableNetworkError(error) && mutation(method)) {
			throw new ApiOutcomeUnknownError(method, endpoint.split('?')[0]);
		}
		throw error;
	}
	if (!response.ok) {
		const rawError = typeof response.text === 'function' ? await response.text().catch(() => '') : '';
		const parsed = parseErrorPayload(rawError);
		const fallback = response.statusText || `HTTP ${response.status}`;
		throw new ApiError(response.status, parsed.detail === 'Unknown error' ? fallback : parsed.detail || fallback, parsed.payload);
	}
	return response;
}

export async function checkHealth(): Promise<{ status: string; [key: string]: unknown }> {
	const response = await fetchWithLimit(apiUrl('/health'), { timeoutMs: 12_000 });
	if (!response.ok) throw new Error(`Backend health check failed (HTTP ${response.status}).`);
	const payload = await readHealthPayload(response);
	if (!payload) throw new Error('Invalid health response');
	return payload;
}

export function asRecord(value: unknown): Record<string, unknown> | null {
	if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
	return value as Record<string, unknown>;
}

export function asArray<T = unknown>(value: unknown): T[] {
	return Array.isArray(value) ? (value as T[]) : [];
}
