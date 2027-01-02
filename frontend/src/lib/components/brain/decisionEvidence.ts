interface Action {
	name: string;
	summary: string;
	details: string;
}

interface Evidence {
	response: string;
	actions: Action[];
	toolCalls: boolean;
}

function text(value: unknown): string {
	return typeof value === 'string' ? value.trim() : '';
}

function action(entry: unknown): Action[] {
	if (typeof entry === 'string') return [{ name: entry, summary: '', details: '' }];
	if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return [];
	const row = entry as Record<string, unknown>;
	const name = text(row.tool) || text(row.name) || text(row.action) || text(row.function) || 'Action';
	const summary = text(row.error) || text(row.summary) || text(row.status) || text(row.result);
	return [{ name, summary, details: JSON.stringify(row, null, 2) }];
}

// The worker records a response and an ordered tool log. Older cycles recorded
// the results of structured actions as an array. Neither implies a task link.
export function decisionEvidence(raw: string | null | undefined): Evidence {
	const empty = { response: '', actions: [], toolCalls: false };
	if (!raw) return empty;
	let value: unknown;
	try {
		value = JSON.parse(raw);
	} catch {
		// Long action logs can be cut off in storage. Keep the original in
		// the record view, never pass broken JSON off as Brain's response.
		return empty;
	}
	if (Array.isArray(value)) return { ...empty, actions: value.flatMap(action) };
	if (!value || typeof value !== 'object') return empty;
	const row = value as Record<string, unknown>;
	const calls = row.tool_calls;
	return {
		response: text(row.response) || text(row.summary) || text(row.message),
		actions: Array.isArray(calls) ? calls.flatMap(action) : [],
		toolCalls: Array.isArray(calls)
	};
}
