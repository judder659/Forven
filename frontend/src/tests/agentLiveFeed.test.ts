import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { FleetAgent } from '$lib/api/agentsHub';

const getTaskTranscript = vi.fn();

vi.mock('$lib/api', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/api')>();
	return {
		...actual,
		getTaskTranscript: (...args: unknown[]) => getTaskTranscript(...args),
	};
});

import AgentLiveFeed from '$lib/components/agents/AgentLiveFeed.svelte';

function makeAgent(overrides: Partial<FleetAgent> = {}): FleetAgent {
	return {
		id: 'strategy-developer',
		name: 'Strat Dev',
		role: 'Develop strategies',
		model: 'openai',
		model_id: 'gpt-6-luna',
		enabled: true,
		visibility: 'visible',
		is_core: true,
		state: 'running',
		running: [
			{
				id: 67,
				display_id: 'T00067',
				title: 'Create a strategy from a new idea',
				type: 'strategy_creation',
				strategy_id: null,
				started_at: '2026-12-30T20:00:00Z',
			},
		],
		pending: 0,
		oldest_pending_at: null,
		paused_manual: 0,
		blocked: 0,
		failed_open: 0,
		window: {
			runs: 1,
			ok: 1,
			failed: 0,
			blocked: 0,
			stopped: 0,
			success_rate: 1,
			median_seconds: 60,
			tokens: 1000,
			buckets: [],
			types: {},
		},
		spend: { today: 0, d7: 0, d30: 0, tokens_today: 0, tokens_d7: 0 },
		last: null,
		...overrides,
	};
}

beforeEach(() => {
	getTaskTranscript.mockReset();
});

afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

describe('AgentLiveFeed', () => {
	it('loads and renders the active run transcript and switches to Tools view', async () => {
		getTaskTranscript.mockResolvedValue({
			task_display_id: 'T00067',
			messages: [
				{
					id: 1,
					task_display_id: 'T00067',
					agent_id: 'strategy-developer',
					seq: 1,
					tool_round: 0,
					role: 'assistant',
					content: 'Inspecting BTC/USDT 1h dataset coverage.',
					reasoning: 'Checking data readiness first.',
					tool_name: null,
					tool_call_id: null,
					tool_args: null,
					tool_result: null,
					provider: 'openai',
					model_id: 'gpt-6-luna',
					input_tokens: 400,
					output_tokens: 120,
					created_at: '2026-12-30T20:00:05Z',
				},
				{
					id: 2,
					task_display_id: 'T00067',
					agent_id: 'strategy-developer',
					seq: 2,
					tool_round: 0,
					role: 'tool',
					content: null,
					reasoning: null,
					tool_name: 'check_data_readiness',
					tool_call_id: 'call_1',
					tool_args: '{"symbol":"BTC/USDT"}',
					tool_result: '{"ready":true}',
					provider: 'openai',
					model_id: 'gpt-6-luna',
					input_tokens: null,
					output_tokens: null,
					created_at: '2026-12-30T20:00:06Z',
				},
			],
			tool_calls: [
				{
					id: 10,
					tool_name: 'check_data_readiness',
					duration_ms: 420,
					input_json: '{"symbol":"BTC/USDT"}',
					output_summary: '{"ready":true}',
					started_at: '2026-12-30T20:00:05Z',
				},
			],
		});

		const view = render(AgentLiveFeed, { props: { agent: makeAgent(), now: Date.parse('2026-12-30T20:00:42Z') } });

		await waitFor(() => {
			expect(getTaskTranscript).toHaveBeenCalledWith('T00067');
			expect(view.getByText('Inspecting BTC/USDT 1h dataset coverage.')).toBeVisible();
		});

		expect(view.getByText('Live')).toBeVisible();
		expect(view.getByText('T00067')).toBeVisible();
		expect(view.getByText('Round 1')).toBeVisible();

		await fireEvent.click(view.getByTestId('live-step-2'));
		expect(view.getByText('Arguments')).toBeVisible();
		expect(view.getByText('Result')).toBeVisible();

		await fireEvent.click(view.getByRole('tab', { name: 'Tools (1)' }));
		expect(view.getByText('check_data_readiness')).toBeVisible();
	});

	it('falls back to the last finished run when idle and shows empty state when no runs exist', async () => {
		getTaskTranscript.mockResolvedValue({
			task_display_id: 'T00066',
			messages: [],
			tool_calls: [],
		});

		const idleWithLast = makeAgent({
			state: 'idle',
			running: [],
			last: {
				id: 66,
				display_id: 'T00066',
				title: 'Previous idea',
				type: 'strategy_creation',
				strategy_id: null,
				status: 'done',
				completed_at: '2026-12-30T19:50:00Z',
				error: null,
			},
		});

		const view = render(AgentLiveFeed, { props: { agent: idleWithLast } });
		await waitFor(() => {
			expect(getTaskTranscript).toHaveBeenCalledWith('T00066');
		});
		expect(view.getByText('Last run · done')).toBeVisible();

		await view.rerender({ agent: makeAgent({ state: 'idle', running: [], last: null }) });
		expect(view.getByText('No active run')).toBeVisible();
	});
});
