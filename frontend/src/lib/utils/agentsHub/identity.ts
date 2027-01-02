// Keep icons tied to stable IDs, including when a user has renamed an agent.
const identities = new Map([
	['brain', { color: '#8bbaff', path: 'M10 3q1 8 9 9-8 1-9 9-1-8-9-9 8-1 9-9ZM19 2v6m-3-3h6' }],
	['quant-researcher', { color: '#b69aff', path: 'M9 3h6m-5 0v7l-6 9q-.8 2 2 2h12q2.8 0 2-2l-6-9V3M7.5 14.5Q10 13 12 14.5t4.5 0' }],
	['simulation-agent', { color: '#66c9ff', path: 'M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5' }],
	['strategy-developer', { color: '#59dfc2', path: 'm7 7-5 5 5 5m10-10 5 5-5 5M14.5 4l-5 16' }],
	['@skeptic', { color: '#ffbc73', path: 'M2 12q10-16 20 0-10 16-20 0ZM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z' }],
	['risk-manager', { color: '#ff8caa', path: 'M12 2c2 2 6 3 8 3v7q0 6-8 10-8-4-8-10V5q5-1 8-3ZM8.5 12l2.5 2.5 4.5-5' }],
	['full-stack-engineer', { color: '#9faec6', path: 'm4 6 6 6-6 6m9 0h7' }],
]);

const custom = { color: '#8ce0ef', path: 'm12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5m-9 5v10' };

export function agentIdentity(id: string): { color: string; path: string } {
	return identities.get(id) ?? custom;
}
