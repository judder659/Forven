import type { TaskAuditEvent, TaskTranscriptMessage } from '$lib/api';
import { toolDuration } from './taskSummary';
import { parseUtc } from '$lib/utils/forge/time';

type Field = { name: string; value: string; prose: boolean };

export interface TraceEntry {
	key: string;
	step: number;
	group: string;
	title: string;
	meta: string;
	time: string;
	error: boolean;
	fields: Field[];
}

function format(value: unknown): string {
	if (typeof value !== 'string') return JSON.stringify(value, null, 2) ?? '';
	const trimmed = value.trim();
	if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
		try {
			return JSON.stringify(JSON.parse(trimmed), null, 2);
		} catch {
			// The log can contain a truncated JSON response or code.
		}
	}
	return value;
}

function field(name: string, value: unknown, prose = false): Field[] {
	if (value == null || value === '') return [];
	return [{ name, value: format(value), prose }];
}

function time(value: unknown): string {
	const stamp = parseUtc(value);
	return stamp === null ? String(value ?? '') : new Date(stamp).toISOString().slice(0, 19).replace('T', ' ') + ' UTC';
}

function hasError(value: unknown): boolean {
	if (typeof value === 'string') {
		if (/^\s*error\s*:/i.test(value)) return true;
		if (!value.trimStart().startsWith('{')) return false;
		try { value = JSON.parse(value); } catch { return false; }
	}
	if (!value || typeof value !== 'object') return false;
	const result = value as Record<string, unknown>;
	return Boolean(result.error) || result.ok === false || result.success === false;
}

function messageRow(message: TaskTranscriptMessage, index: number): TraceEntry {
	const group = message.role === 'user' ? 'Prompt' : message.role === 'assistant' ? 'Assistant'
		: message.role === 'tool' ? 'Tool' : message.role === 'event' ? 'Event' : message.role || 'Message';
	const meta = [
		message.tool_round == null ? '' : 'Round ' + (message.tool_round + 1),
		[message.provider, message.model_id].filter(Boolean).join(' / '),
		message.input_tokens == null ? '' : message.input_tokens.toLocaleString() + ' in',
		message.output_tokens == null ? '' : message.output_tokens.toLocaleString() + ' out',
	];
	return {
		key: 'message:' + message.id, step: index + 1, group,
		title: [group, message.tool_name].filter(Boolean).join(' · '),
		meta: meta.filter(Boolean).join(' · '), time: time(message.created_at),
		error: hasError(message.tool_result) || (message.role === 'tool' && hasError(message.content)),
		fields: [
			...field('Message', message.content, message.role !== 'tool'),
			...field('Arguments', message.tool_args),
			...field('Result', message.tool_result),
			...field('Reasoning', message.reasoning, true),
			...field('Tool call ID', message.tool_call_id),
		],
	};
}

function callRow(call: Record<string, unknown>, index: number): TraceEntry {
	const group = String(call.tool_name || call.tool || 'Tool');
	const { error, input_json, output_summary, ...rest } = call;
	return {
		key: 'call:' + (call.id ?? index), step: index + 1, group, title: group,
		meta: toolDuration(call.duration_ms),
		time: time(call.started_at || call.created_at),
		error: Boolean(error) || hasError(output_summary),
		fields: [
			...field('Error', error || null),
			...field('Input', input_json),
			...field('Output', output_summary),
			...field('Call details', rest),
		],
	};
}

function auditRow(event: TaskAuditEvent, index: number): TraceEntry {
	const group = String(event.event || event.action || 'Event');
	const { from, to, reason, error, ...rest } = event;
	const change = from || to ? (from || '—') + ' → ' + (to || '—') : '';
	return {
		key: 'event:' + index, step: index + 1, group, title: group.replace(/_/g, ' '),
		meta: change, time: time(event.timestamp || event.created_at),
		error: hasError(event) || /^(failed|error)$/i.test(to || '') || /(?:^|_)(failed|error)$/i.test(group),
		fields: [
			...field('Error', error || null),
			...field('Reason', reason, true),
			...field('Event details', rest),
		],
	};
}

export function traceEntries(tab: string, transcript: TaskTranscriptMessage[], calls: Record<string, unknown>[], audit: TaskAuditEvent[]): TraceEntry[] {
	if (tab === 'transcript') return transcript.map(messageRow);
	if (tab === 'tools') return calls.map(callRow);
	return audit.map(auditRow);
}

/** Locate a match even deep in a prompt without mounting the entire transcript. */
export function tracePreview(entry: TraceEntry, search: string): string | null {
	const query = search.trim().toLowerCase();
	const fields = entry.fields;
	if (query && ![entry.title, entry.meta, entry.time, entry.group, '#' + entry.step]
		.some(value => value.toLowerCase().includes(query))) {
		for (const { name, value } of fields) {
			const found = value.toLowerCase().indexOf(query);
			if (found === -1 && !name.toLowerCase().includes(query)) continue;
			const start = Math.max(0, found - 42);
			return name + ' · ' + (start ? '…' : '') + value.slice(start, start + 190);
		}
		return null;
	}
	const first = fields.find(item => item.name === 'Error')
		?? fields.find(item => item.name === 'Result' || item.name === 'Output')
		?? fields.find(item => !['Reasoning', 'Event details', 'Call details', 'Tool call ID'].includes(item.name));
	return first?.value.slice(0, 190) ?? '';
}
