import { asRecord } from '$lib/api/core';
import type { TaskContainer } from '$lib/api/lifecycle';

function text(value: unknown): string {
	return typeof value === 'string' ? value.trim() : '';
}

function strings(value: unknown): string[] {
	return Array.isArray(value) ? value.map(text).filter(Boolean) : [];
}

function excerpt(value: string): string {
	const first = value.trim().split(/\r?\n/, 1)[0].trim();
	if (first.length <= 250) return first;
	return first.slice(0, 247).replace(/\s+\S*$/, '') + '…';
}

// The creation scheduler stores the assigned markets and design in input_data,
// but the question itself is only saved in a named section of the description.
// Do not infer a market/timeframe from generic examples in the build protocol.
function researchBrief(description: string, kind: string) {
	const body = description.match(/^Research question[ \t]*\r?\n([^\r\n]+)/m)?.[1]?.trim();
	if (!body) return null;
	if (kind === 'challenge') {
		const challenge = body.split(' This was selected from ')[0];
		return { objective: excerpt(challenge), context: '' };
	}
	const brief = body.replace(/^Develop an original mechanism around this question\.\s*/, '');
	const end = brief.indexOf('?');
	if (end < 0) return { objective: excerpt(brief), context: '' };
	return {
		objective: excerpt(brief.slice(0, end + 1)),
		context: excerpt(brief.slice(end + 1).split('Use only locally observable inputs.')[0]),
	};
}

function coverageSnapshot(value: unknown) {
	const coverage = asRecord(value);
	if (!coverage) return null;
	const n = coverage.live_count;
	const live = typeof n === 'number' && Number.isSafeInteger(n) && n >= 0 ? n : null;
	const share = coverage.long_trade_share;
	const long = typeof share === 'number' && share >= 0 && share <= 1 ? Math.round(share * 100) : null;
	const direction = coverage.direction_priority === 'long_deficit' ? 'Long exposure underrepresented'
		: coverage.direction_priority === 'short_deficit' ? 'Short exposure underrepresented'
			: coverage.direction_priority === 'balanced' ? 'Balanced trade direction' : '';
	const missing = strings(coverage.underrepresented_coins);
	const crowded = strings(coverage.overcrowded_coins);
	if (live === null && !direction && long === null && !missing.length && !crowded.length) return null;
	return { live, long, direction, missing, crowded };
}

export function taskAssignment(task: TaskContainer) {
	const data = asRecord(task.input_data);
	const creation = task.type === 'generate_strategies';
	const discovery = creation ? asRecord(data?.discovery) : null;
	const idea = creation ? asRecord(data?.operator_idea) : null;
	const outside = creation && data?.outside_idea === true;
	const description = [task.description, data?.prompt, task.prompt]
		.find((value): value is string => typeof value === 'string' && !!value.trim()) ?? '';
	const brief = discovery ? researchBrief(description, text(discovery.kind)) : null;
	const proposal = text(idea?.text) || text(idea?.market_thesis) || text(idea?.mechanism) || text(idea?.title);
	const objective = brief?.objective || excerpt(proposal || text(data?.objective) || text(data?.question) || description);
	const context = brief?.context || (idea && proposal !== text(idea.mechanism) ? excerpt(text(idea.mechanism)) : '');
	const market = text(data?.target_symbol) || strings(idea?.target_assets).join(', ');
	const timeframe = text(data?.target_timeframe) || text(discovery?.timeframe) || strings(idea?.target_timeframes).join(', ');
	const comparison = text(discovery?.comparison_market);
	const facts = [
		{ label: outside ? 'Fallback market' : 'Target market', value: market },
		{ label: 'Timeframe', value: timeframe },
		{ label: 'Comparison only', value: comparison },
	].filter(item => item.value);
	const heading = brief ? 'Research question' : idea ? 'Submitted idea' : outside ? 'Outside idea' : 'Assignment';
	return {
		heading, objective, context, facts, description,
		target: outside ? '' : text(data?.target_symbol).split('/')[0],
		coverage: creation ? coverageSnapshot(data?.portfolio_coverage) : null,
	};
}
