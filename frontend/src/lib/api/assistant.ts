import { fetchApi, fetchApiStream } from './core';
import type { PageContext } from '$lib/stores/pageContext';

export type AssistantThread = {
	id: string;
	scope_kind: string | null;
	scope_id: string | null;
	page_route: string | null;
	title: string | null;
	created_at: string;
	updated_at: string;
	archived_at: string | null;
	message_count?: number;
	cost_usd?: number;
};

export type AssistantStatus = {
	provider: string;
	model: string;
	ready: boolean;
	reason: string;
	cap_usd: number;
	thread_cost_usd: number;
};

export type AssistantMessageRole = 'user' | 'assistant' | 'tool' | 'action';

export type AssistantToolCall = {
	id?: string;
	name?: string;
	input?: Record<string, unknown>;
	summary?: string;
	calls?: Array<{ id?: string; name?: string; input?: Record<string, unknown> }>;
};

export type AssistantMessage = {
	id: string;
	thread_id: string;
	seq: number;
	role: AssistantMessageRole;
	content: string;
	tool_call: AssistantToolCall | null;
	status: string | null;
	created_at: string;
	cost_usd: number | null;
	model: string | null;
};

export type AssistantStreamEvent =
	| { type: 'user_persisted' }
	| { type: 'assistant_token'; content: string }
	| { type: 'tool_call'; name: string; input: Record<string, unknown> }
	| { type: 'tool_result'; name: string; output: string }
	| { type: 'action_proposed'; action_id: string; name: string; input: Record<string, unknown>; summary: string }
	| { type: 'navigate'; route: string }
	| { type: 'done'; message_id: string }
	| { type: 'error'; code: string; message: string };

export type AssistantConfirmResult = {
	ok: boolean;
	status: string;
	message: string;
	output?: string;
};

export async function getAssistantStatus(threadId?: string | null): Promise<AssistantStatus> {
	const qs = threadId ? `?thread_id=${encodeURIComponent(threadId)}` : '';
	return fetchApi<AssistantStatus>(`/assistant/status${qs}`);
}

export async function listAssistantThreads(limit = 20): Promise<AssistantThread[]> {
	const resp = await fetchApi<{ threads: AssistantThread[] }>(
		`/assistant/threads?limit=${encodeURIComponent(String(limit))}`,
	);
	return resp.threads ?? [];
}

export async function activateAssistantThread(threadId: string): Promise<AssistantThread> {
	return fetchApi<AssistantThread>(`/assistant/threads/${encodeURIComponent(threadId)}/activate`, {
		method: 'POST',
	});
}

export async function createOrGetAssistantThread(
	scope?: { kind?: string; id?: string; pageRoute?: string },
): Promise<AssistantThread> {
	return fetchApi<AssistantThread>('/assistant/threads', {
		method: 'POST',
		body: JSON.stringify({
			scope_kind: scope?.kind ?? 'global',
			scope_id: scope?.id ?? null,
			page_route: scope?.pageRoute ?? null,
		}),
	});
}

export async function listAssistantMessages(threadId: string): Promise<AssistantMessage[]> {
	const resp = await fetchApi<{ messages: AssistantMessage[] }>(
		`/assistant/threads/${encodeURIComponent(threadId)}/messages`,
	);
	return resp.messages;
}

export async function archiveAssistantThread(threadId: string): Promise<void> {
	await fetchApi<{ ok: boolean }>(`/assistant/threads/${encodeURIComponent(threadId)}/archive`, {
		method: 'POST',
	});
}

export async function confirmAssistantAction(
	threadId: string,
	actionId: string,
	approve: boolean,
): Promise<AssistantConfirmResult> {
	return fetchApi<AssistantConfirmResult>(
		`/assistant/threads/${encodeURIComponent(threadId)}/actions/${encodeURIComponent(actionId)}/confirm`,
		{ method: 'POST', body: JSON.stringify({ approve }) },
	);
}

export async function getAssistantCostCap(): Promise<number> {
	const r = await fetchApi<{ cap_usd: number }>('/assistant/cost-cap');
	return r.cap_usd;
}

export async function setAssistantCostCap(capUsd: number): Promise<number> {
	const r = await fetchApi<{ cap_usd: number }>('/assistant/cost-cap', {
		method: 'PUT',
		body: JSON.stringify({ cap_usd: capUsd }),
	});
	return r.cap_usd;
}

export async function streamAssistantSend(
	threadId: string,
	userText: string,
	pageContext: PageContext | null,
	onEvent: (event: AssistantStreamEvent) => void,
	allowActions = true,
	signal?: AbortSignal,
): Promise<void> {
	const r = await fetchApiStream(`/assistant/threads/${encodeURIComponent(threadId)}/send`, {
		method: 'POST',
		body: JSON.stringify({
			user_text: userText,
			page_context: pageContext ?? null,
			allow_actions: allowActions,
		}),
		...(signal ? { signal } : {}),
	});
	if (!r.body) {
		throw new Error('assistant send failed: response stream missing');
	}
	const reader = r.body.getReader();
	const decoder = new TextDecoder();
	let buffer = '';
	try {
		while (true) {
			const { value, done } = await reader.read();
			if (done) break;
			buffer += decoder.decode(value, { stream: true });
			let sepIdx = buffer.indexOf('\n\n');
			while (sepIdx !== -1) {
				const block = buffer.slice(0, sepIdx);
				buffer = buffer.slice(sepIdx + 2);
				const dataLine = block.split('\n').find((line) => line.startsWith('data: '));
				if (dataLine) {
					try {
						onEvent(JSON.parse(dataLine.slice('data: '.length)) as AssistantStreamEvent);
					} catch {
						// malformed event — ignore
					}
				}
				sepIdx = buffer.indexOf('\n\n');
			}
		}
	} finally {
		try {
			reader.releaseLock();
		} catch {
			// ignore
		}
	}
}
