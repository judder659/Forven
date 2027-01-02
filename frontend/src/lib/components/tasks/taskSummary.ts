import type { TaskContainer, TaskTranscriptMessage } from '$lib/api/lifecycle';
import { parseUtc } from '$lib/utils/forge/time';
import { fmtSeconds, fmtSpend } from '$lib/utils/agentsHub/format';
import type { SpendDetails } from '$lib/api/agentsHub';

export type ToolCall = Record<string, unknown>;

export function text(value: unknown): string {
	return typeof value === 'string' ? value.trim() : '';
}

export function agentLabel(value: unknown): string {
	const id = text(value);
	if (id === '@skeptic') return 'Skeptic';
	return id.replace(/[-_]/g, ' ').replace(/\b[a-z]/g, c => c.toUpperCase()) || 'Unassigned';
}

export function duration(start: unknown, end: unknown): string {
	const from = parseUtc(start);
	const to = parseUtc(end);
	if (from === null || to === null || to < from) return '—';
	return to - from < 1000 ? (to - from) + 'ms' : fmtSeconds((to - from) / 1000);
}

export function toolDuration(value: unknown): string {
	const ms = value == null || value === '' ? NaN : Number(value);
	if (!Number.isFinite(ms) || ms < 0) return '';
	return ms >= 1000 ? (ms / 1000).toFixed(1) + 's' : ms + 'ms';
}

export function toolName(call: ToolCall): string {
	return text(call.tool_name) || text(call.tool) || 'Tool call';
}

export function resultText(task: TaskContainer): string {
	const output = task.output_data;
	if (typeof output === 'string') return output.trim();
	if (!output || typeof output !== 'object') return '';
	const row = output as Record<string, unknown>;
	return text(row.response) || text(row.summary) || text(row.conclusion) || text(row.result);
}

// A tool invocation can be the most recent recorded step without still being
// in progress. Only describe the event actually present in the trace.
export function lastStep(calls: ToolCall[], messages: TaskTranscriptMessage[]): string {
	const call = calls.at(-1);
	const msg = messages.at(-1);
	if (call && (!msg || (parseUtc(call.created_at ?? call.started_at) ?? 0) >= (parseUtc(msg.created_at) ?? 0))) {
		return 'Last tool · ' + toolName(call);
	}
	if (!msg) return '';
	if (msg.role === 'tool' && msg.tool_name) return 'Last tool · ' + msg.tool_name;
	if (msg.role === 'assistant') return 'Agent response recorded';
	if (msg.role === 'event') return text(msg.content).slice(0, 160);
	return '';
}

const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 });

export function taskCost(task: TaskContainer): string {
	if (task.spend_details && typeof task.spend_details === 'object') {
		return fmtSpend(task.spend_details as SpendDetails);
	}
	const parts: string[] = [];
	if (task.cost_status === 'free') parts.push('Free');
	else if (task.cost_status === 'unavailable') parts.push('Unavailable');
	else if (task.cost_status === 'no_usage') parts.push('No usage');
	else if (Number(task.cost_usd) > 0) parts.push(usd.format(Number(task.cost_usd)) + (task.cost_status === 'estimated' ? ' estimated' : ''));
	if (task.cost_status === 'pending') parts.push('Receipt pending');
	if (Number(task.reserved_cost_usd) > 0) parts.push(usd.format(Number(task.reserved_cost_usd)) + ' reserved');
	return parts.join(' · ') || 'Unavailable';
}
