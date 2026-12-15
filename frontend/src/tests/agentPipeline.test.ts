import { beforeEach, describe, expect, it, vi } from 'vitest';

const fetchApi = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', () => ({ fetchApi }));

import ForvenAgent from '$lib/api/agent';

describe('Research clients', () => {
	beforeEach(() => { fetchApi.mockReset(); });

	it('reads validation, probation, session and data status through typed API helpers', async () => {
		fetchApi.mockResolvedValue({});
		await ForvenAgent.getRobustnessResult('R 1');
		await ForvenAgent.getProbation();
		await ForvenAgent.getProbation('S 1');
		await ForvenAgent.getSession('ADZ 1');
		await ForvenAgent.getDataReadiness('S 1');
		await ForvenAgent.getDataReadiness({ symbol: 'BTC/USDT', timeframe: '1h' });
		expect(fetchApi.mock.calls.map(([url]) => url)).toEqual([
			'/robustness/results/R%201', '/probation', '/probation/strategies/S%201',
			'/ai-dropzone/sessions/ADZ%201', '/data/readiness/strategy/S%201', '/data/readiness',
		]);
		expect(JSON.parse(fetchApi.mock.calls[5][1].body)).toEqual({ symbol: 'BTC/USDT', timeframe: '1h' });
	});

	it('refuses ambiguous IDs before issuing read or write requests', async () => {
		for (const invalid of ['.', '..', 'x/y', 'x\\y', ' ']) {
			expect(() => ForvenAgent.getResult(invalid)).toThrow('single ID');
			expect(() => ForvenAgent.closeSession(invalid)).toThrow('single ID');
			await expect(ForvenAgent.promote(invalid, 'paper')).rejects.toThrow('single ID');
		}
		expect(fetchApi).not.toHaveBeenCalled();
	});

	it('leaves the transition decision to one restricted server request', async () => {
		for (const target of ['live_graduated', 'probation', 'deployed', 'other']) {
			await expect(ForvenAgent.promote('S1', target)).rejects.toThrow('operator');
		}
		expect(fetchApi).not.toHaveBeenCalled();
		fetchApi.mockResolvedValue({ ok: false, gate_reason_code: 'missing_evidence' });
		await expect(ForvenAgent.promote('S1', 'paper', { fromStatus: 'gauntlet' }))
			.resolves.toEqual({ ok: false, gate_reason_code: 'missing_evidence' });
		expect(fetchApi).toHaveBeenCalledOnce();
		const [url, request] = fetchApi.mock.calls[0];
		expect(url).toBe('/strategies/S1/promote');
		expect(JSON.parse(request.body)).toEqual({
			to_status: 'paper', from_status: 'gauntlet', reason: 'in_app_agent', force: false, agent_request: true,
		});
	});

	it('reads the server gate for this ID without guessing the next stage', async () => {
		const report = {
			ok: true, strategy_id: 'S 1', stage: 'paper', target_stage: 'probation',
			promotion_ready: true, agent_may_promote: false, next_actions: ['Operator only'],
		};
		fetchApi.mockResolvedValue(report);
		await expect(ForvenAgent.getGateReport('S 1')).resolves.toEqual(report);
		expect(fetchApi).toHaveBeenCalledOnce();
		expect(fetchApi).toHaveBeenCalledWith('/lifecycle/strategies/S%201/gate-report', expect.objectContaining({ method: 'GET' }));
	});

	it('rejects cross-strategy or obsolete replies and never masks an outage', async () => {
		fetchApi.mockResolvedValueOnce({ ok: true, strategy_id: 'S2', agent_may_promote: true })
			.mockResolvedValueOnce({ ready: true }).mockRejectedValueOnce(new Error('Server offline'));
		await expect(ForvenAgent.getGateReport('S1')).rejects.toThrow('did not match');
		await expect(ForvenAgent.getGateReport('S1')).rejects.toThrow('did not match');
		await expect(ForvenAgent.getGateReport('S1')).rejects.toThrow('Server offline');
		expect(fetchApi).toHaveBeenCalledTimes(3);
	});

	it('gets queue counts independently of the cached evidence board', async () => {
		const inventory = { workers: { state: 'stale', active: null }, workflows: { queued: 7 } };
		fetchApi.mockResolvedValue(inventory);
		await expect(ForvenAgent.getPipelineActivity()).resolves.toEqual(inventory);
		expect(fetchApi).toHaveBeenCalledWith('/lifecycle/pipeline/activity', expect.objectContaining({ method: 'GET' }));
	});

	it('reuses the canonical workflow and never guesses an advance from prose', async () => {
		fetchApi.mockResolvedValueOnce({ strategy_id: 'S1', stage: 'quick_screen' })
			.mockResolvedValueOnce({ strategy_id: 'S1', enqueued: false, message: 'Gauntlet rejected this request.' });
		const verdict = await ForvenAgent.enqueueCandidate('idea.py', 'BTC/USDT-1h', { sessionId: 'ADZ-1' });
		expect(verdict.enqueued).toBe(false);
		expect(fetchApi.mock.calls.map(([url]) => url)).toEqual([
			'/strategies/intake/register-file', '/lifecycle/strategies/S1/enqueue',
		]);
		expect(JSON.parse(fetchApi.mock.calls[1][1].body)).toEqual({ dataset_id: 'BTC/USDT-1h', session_id: 'ADZ-1' });
	});

	it('never treats intake failure or missing backtest evidence as a failed measurement', async () => {
		fetchApi.mockResolvedValue({ strategy_id: 'S1', stage: 'archived', untestable_reason: 'untestable:lookahead' });
		const verdict = await ForvenAgent.enqueueCandidate('idea.py', 'BTC/USDT-1h');
		expect(verdict).toMatchObject({ enqueued: false, error: 'untestable:lookahead' });
		expect(fetchApi).toHaveBeenCalledOnce();
		const result = ForvenAgent.compactResult({ ok: false, error: 'Data unavailable', reason_code: 'coverage', retryable: false });
		expect(result).toMatchObject({ ok: false, reason_code: 'coverage', retryable: false });
		expect(ForvenAgent.compactResult([])).toMatchObject({ ok: false, error: expect.stringMatching(/Diagnostics/) });
		expect(ForvenAgent.quickScreen(result)).toEqual({ pass: null, reasons: ['Data unavailable'] });
	});

	it('polls each pending strategy only and respects terminal stages and the deadline', async () => {
		vi.useFakeTimers();
		try {
			const base = { ok: true, agent_may_promote: false };
			fetchApi.mockResolvedValueOnce({ ...base, strategy_id: 'S1', lifecycle_status: 'active', stage: 'rejected' })
				.mockResolvedValueOnce({ ...base, strategy_id: 'S2', stage: 'live_graduated' })
				.mockResolvedValue({ ...base, strategy_id: 'S3', stage: 'quick_screen', status: 'queued' });
			const request = ForvenAgent.waitForPaper(['S1', 'S2', 'S1', 'S3'], { timeoutMs: 1000, intervalMs: 90_000 });
			await vi.advanceTimersByTimeAsync(1000);
			await expect(request).resolves.toMatchObject({ S1: { stage: 'rejected' }, S2: { stage: 'live_graduated' }, S3: { stage: 'quick_screen', gate_status: 'queued', timed_out: true } });
			expect(fetchApi).toHaveBeenCalledTimes(3);
			expect(vi.getTimerCount()).toBe(0);
		} finally {
			vi.useRealTimers();
		}
	});

	it('stops at a gate decision even while the lifecycle still reads quick_screen', async () => {
		fetchApi.mockResolvedValue({
			ok: true, strategy_id: 'S1', stage: 'quick_screen', lifecycle_status: 'active', status: 'blocked_merit',
			agent_may_promote: false, next_actions: ['Review the evidence'],
			workflow: { id: 'gw1', status: 'failed_gate', current_step: 'quick_screen_gate' },
		});
		const rows = await ForvenAgent.waitForPaper(['S1'], { timeoutMs: 200 });
		expect(fetchApi).toHaveBeenCalledOnce();
		expect(rows.S1).toMatchObject({
			stage: 'quick_screen', status: 'active', gate_status: 'blocked_merit',
			workflow: { id: 'gw1' }, next_actions: ['Review the evidence'],
		});
		expect(rows.S1.timed_out).toBeUndefined();
	});

	it('continues scheduled retries and returns a specific manual decision without reporting paper', async () => {
		vi.useFakeTimers();
		try {
			const report = {
				ok: true, strategy_id: 'S1', stage: 'gauntlet', status: 'waiting_evidence',
				gate_reason_code: 'missing_evidence', agent_may_promote: false,
			};
			const blockers = [{ validation_reruns: { timeframe_sweep: 'exhausted' }, retryable: false }];
			const next_action = { key: 'run_validation_suite', label: 'Review timeframe coverage' };
			fetchApi.mockResolvedValueOnce({ ...report, manual_action_required: false })
				.mockResolvedValueOnce({ ...report, manual_action_required: true, next_action, blockers });
			const result = ForvenAgent.waitForPaper(['S1'], { timeoutMs: 400, intervalMs: 100 });
			await vi.advanceTimersByTimeAsync(400);
			expect((await result).S1).toMatchObject({
				stage: 'gauntlet', gate_reason_code: report.gate_reason_code, next_action, blockers,
				manual_action_required: true, wait_outcome: 'manual_action_required',
			});
			expect(fetchApi).toHaveBeenCalledTimes(2);
		} finally {
			vi.useRealTimers();
		}
	});

	it('keeps the latest stage on missing evidence and drops stale instructions', async () => {
		vi.useFakeTimers();
		try {
			const report = { strategy_id: 'S1', agent_may_promote: false };
			fetchApi.mockResolvedValueOnce({ ...report, ok: true, stage: 'gauntlet', next_action: { key: 'wait' } })
				.mockResolvedValueOnce({ ...report, ok: false, error: 'evidence_unavailable' });
			const result = ForvenAgent.waitForPaper(['S1'], { timeoutMs: 200, intervalMs: 100 });
			await vi.advanceTimersByTimeAsync(200);
			const { S1 } = await result;
			expect(S1).toMatchObject({ stage: 'gauntlet', wait_outcome: 'timed_out', timed_out: true, error: 'evidence_unavailable' });
			expect(S1.next_action).toBeUndefined();
			expect(fetchApi).toHaveBeenCalledTimes(2);
		} finally {
			vi.useRealTimers();
		}
	});

	it('retains paper execution holds without granting authority on a current report', async () => {
		const execution = { kind: 'engine_changed', paper_revalidation: { status: 'queued' } };
		fetchApi.mockResolvedValue({
			ok: true, strategy_id: 'S1', stage: 'paper', execution, agent_may_promote: false,
		});
		const { S1 } = await ForvenAgent.waitForPaper(['S1'], { timeoutMs: 300 });
		expect(S1).toMatchObject({ stage: 'paper', execution, wait_outcome: 'paper' });
		expect(S1).not.toHaveProperty('agent_may_promote');
		expect(fetchApi).toHaveBeenCalledOnce();
	});

	it('stops when the server is missing its credentials', async () => {
		const detail = 'API key not configured';
		fetchApi.mockRejectedValue(Object.assign(new Error(detail), { status: 503, payload: { detail } }));
		await expect(ForvenAgent.waitForPaper(['S1'], { timeoutMs: 100 })).rejects.toThrow(detail);
		expect(fetchApi).toHaveBeenCalledOnce();
	});

	it('gets the separate stage and status from old containers only on an unsupported route', async () => {
		fetchApi.mockRejectedValueOnce(Object.assign(new Error('Missing route'), { status: 404 }))
			.mockResolvedValueOnce({ configuration: { status: 'active' }, strategy: { stage: 'rejected' } });
		await expect(ForvenAgent.getStatus('S1')).resolves.toEqual({ id: 'S1', stage: 'rejected', status: 'active' });
		expect(fetchApi).toHaveBeenCalledTimes(2);
	});

	it('returns all IDs without a false promotion when the deadline is already reached', async () => {
		const rows = await ForvenAgent.waitForPaper(['S1', 'S2'], { timeoutMs: 0 });
		expect(rows).toMatchObject({ S1: { timed_out: true, stage: null }, S2: { timed_out: true, status: null } });
		expect(fetchApi).not.toHaveBeenCalled();
	});

	it('propagates authorization errors without retrying to timeout', async () => {
		fetchApi.mockRejectedValueOnce(Object.assign(new Error('Unauthorized'), { status: 403 }));
		await expect(ForvenAgent.waitForPaper(['S1'])).rejects.toThrow('Unauthorized');
		expect(fetchApi).toHaveBeenCalledOnce();
	});
});
