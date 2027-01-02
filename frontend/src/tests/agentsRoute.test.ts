import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const hub = vi.hoisted(() => ({
	getAgentFleet: vi.fn(),
	getAgentActivity: vi.fn(),
	getAgentYield: vi.fn(),
	getAgentWorkspace: vi.fn(),
	getAgentRow: vi.fn(),
	setAgentEnabled: vi.fn(),
	renameAgent: vi.fn(),
	dismissAgentRun: vi.fn(),
	resumeAgentRun: vi.fn(),
	listAgentRuns: vi.fn(),
	forEachRun: vi.fn(),
}));

const api = vi.hoisted(() => ({
	getApprovals: vi.fn(),
	getForvenSchedulerJobs: vi.fn(),
	updateForvenAgent: vi.fn(),
	updateForvenAgentDocument: vi.fn(),
	testForvenAgentDiscord: vi.fn(),
	getProviderHealth: vi.fn(),
	updateForvenSchedulerJob: vi.fn(),
	getForvenAuthProviders: vi.fn(),
	getForvenAgentModelOptions: vi.fn(),
	getForvenModelPolicy: vi.fn(),
	getForvenAgents: vi.fn(),
	getBrainAuxiliary: vi.fn(),
	getSettings: vi.fn(),
	updateSettingsSection: vi.fn(),
}));

const appState = vi.hoisted(() => ({ url: new URL('http://localhost/agents') }));
const subscribers = vi.hoisted(() => new Set<(value: { url: URL }) => void>());
const goto = vi.hoisted(() => vi.fn());

vi.mock('$lib/api/agentsHub', () => hub);
vi.mock('$lib/api', () => api);
vi.mock('$lib/api/forven', async (original) => ({ ...await original<typeof import('$lib/api/forven')>(), getApprovals: api.getApprovals }));
vi.mock('$lib/api/mcp', () => ({ listMCPServers: vi.fn(), listMCPGrants: vi.fn(), grantMCPServer: vi.fn(), revokeMCPServer: vi.fn() }));
vi.mock('$app/navigation', () => ({ goto, beforeNavigate: vi.fn() }));
vi.mock('$app/stores', () => ({
	page: {
		subscribe(callback: (value: { url: URL }) => void) {
			callback({ url: appState.url });
			subscribers.add(callback);
			return () => { subscribers.delete(callback); };
		},
	},
}));
vi.mock('$lib/utils/realtime', () => ({ createRealtimeRefresh: vi.fn(() => ({ start: vi.fn(), stop: vi.fn(), trigger: vi.fn() })) }));
vi.mock('$lib/utils/polling', () => ({ createPoller: vi.fn(() => ({ start: vi.fn(), stop: vi.fn(), running: false })) }));
vi.mock('$lib/stores/processTracker', () => ({ addToast: vi.fn() }));

import AgentsPage from '../routes/agents/+page.svelte';
import * as brain from '$lib/api/brain';
import * as mainnet from '$lib/api/mainnetResearch';
import * as missions from '$lib/api/researchMissions';
import * as findings from '$lib/api/researchFindings';
import { ApiError } from '$lib/api/core';
import { agentsConfig } from '$lib/stores/agentsConfig';

const iso = (minutesAgo: number) => new Date(Date.now() - minutesAgo * 60_000).toISOString();

function stats(runs = 0, ok = 0, failed = 0) {
	return {
		runs, ok, failed, blocked: 0, stopped: 0, success_rate: runs ? ok / (ok + failed) : null, median_seconds: runs ? 60 : null,
		tokens: 0, buckets: Array.from({ length: 24 }, () => ({ ok: 0, failed: 0, blocked: 0 })), types: {},
	};
}

function agent(id: string, name: string, overrides: Record<string, unknown> = {}) {
	return {
		id, name, role: `${name} role.`, model: 'minimax', model_id: 'MiniMax-M3', enabled: true, visibility: 'visible',
		is_core: true, state: 'idle', running: [], pending: 0, oldest_pending_at: null, paused_manual: 0, blocked: 0,
		failed_open: 0, window: stats(10, 9, 1), spend: { today: 1, d7: 5, d30: 20, tokens_today: 1000, tokens_d7: 5000 },
		last: null, ...overrides,
	};
}

function fleet() {
	return {
		generated_at: iso(0), window: '24h', window_start: iso(1440), bucket_seconds: 3600,
		agents: [
			agent('brain', 'Brain'),
			agent('strategy-developer', 'Strat Dev', { state: 'running', blocked: 9, running: [{ id: 7, display_id: 'T7', title: 'Create a strategy', type: 'generate_strategies', strategy_id: null, started_at: iso(3) }] }),
			agent('simulation-agent', 'Simulation Agent', { failed_open: 27 }),
		],
		totals: { agents: 3, running: 1, pending: 0, paused: 0, blocked: 9, blocked_resumable: 9, failed_open: 27, runs: 30, ok: 27, failed: 3, tokens: 0, spend_today: 3, spend_d7: 15, spend_d30: 60 },
		attention: {
			stuck: [], paused_backlog: [], scheduler: [], brain_failed: [],
			blocked: [{ kind: 'blocked', agent_id: 'strategy-developer', reason: 'Tool-call limit reached', example: 'Tool-call limit reached', count: 9, task_ids: [1, 2], resumable_ids: [1, 2], latest_at: iso(30), sample: { id: 1, display_id: 'T1', title: 'x', type: 'x', strategy_id: null } }],
			failed: [{ kind: 'failed', agent_id: 'simulation-agent', reason: 'Indicator execution failed', example: 'Indicator execution failed', count: 27, task_ids: [3], resumable_ids: [], latest_at: iso(40), sample: { id: 3, display_id: 'T3', title: 'y', type: 'y', strategy_id: null } }],
		},
		autonomy: { mode: 'auto' },
	};
}

const research = {
	enabled: false, active: false, pending: false, version: 0, start_context: null, expires_at: null, hold: null,
	last_check: null, next_check: null, report: null, previous: null,
};

let target: HTMLElement;
let instance: ReturnType<typeof mount> | null = null;

async function flush(rounds = 6): Promise<void> {
	for (let i = 0; i < rounds; i += 1) {
		await Promise.resolve();
		await tick();
		await new Promise((resolve) => setTimeout(resolve, 0));
	}
}

beforeEach(() => {
	for (const fn of [...Object.values(hub), ...Object.values(api)]) fn.mockReset();
	goto.mockReset();
	vi.spyOn(mainnet, 'getMainnetResearch').mockResolvedValue(research);
	vi.spyOn(brain, 'getBrainDecisions').mockResolvedValue({ items: [], total: 0, offset: 0, limit: 1 });
	vi.spyOn(missions, 'listResearchMissions').mockResolvedValue({
		enabled: true, items: [], next_cursor: null, disabled_reason: null, capability: {
			market: 'BTC/USDT', timeframe: '4h', rule_digest: 'a'.repeat(64), claim: 'Compare rules',
			control: 'Unchanged rule', description: 'Compare local results', minimum_trades: 30,
			provider: 'local_fixture', fixture_tokens: 16, sources: ['synthetic', 'local'],
		},
	});
	hub.getAgentFleet.mockResolvedValue(fleet());
	hub.getAgentActivity.mockResolvedValue([]);
	hub.getAgentYield.mockResolvedValue({ days: 1, since: iso(1440), strategies: [], ideas: {}, spend: {} });
	hub.listAgentRuns.mockResolvedValue([]);
	hub.setAgentEnabled.mockResolvedValue({});
	api.getForvenSchedulerJobs.mockResolvedValue([]);
	api.getProviderHealth.mockResolvedValue({ runtime: [], warnings: [] });
	api.getForvenAuthProviders.mockResolvedValue({ providers: [], auth_file: null });
	api.getForvenAgentModelOptions.mockResolvedValue({ options: [] });
	api.getForvenModelPolicy.mockResolvedValue({ fallback_chains: {} });
	api.getForvenAgents.mockResolvedValue([{ id: 'brain', name: 'Brain', model: 'minimax', model_id: 'MiniMax-M3' }]);
	api.getBrainAuxiliary.mockResolvedValue({ auxiliary: {} });
	api.getApprovals.mockResolvedValue([]);
	api.getSettings.mockResolvedValue({ backup_ai_provider: 'none', backup_ai_model: '' });
	target = document.createElement('div');
	document.body.appendChild(target);
});

afterEach(() => {
	if (instance) unmount(instance);
	instance = null;
	target.remove();
	localStorage.removeItem('forven.agents.lastOutput');
	vi.restoreAllMocks();
});

describe('Agents page', () => {
	it('drops an approval deep link when the operator switches to another tab', async () => {
		appState.url = new URL('http://localhost/agents?decision=27#decisions');
		instance = mount(AgentsPage, { target });
		await flush();
		const schedules = [...target.querySelectorAll<HTMLButtonElement>('button')]
			.find(button => button.textContent?.trim() === 'Schedules')!;
		schedules.click();
		expect(goto).toHaveBeenLastCalledWith('/agents?tab=schedules', { keepFocus: true, noScroll: true });
	});

	it('changes only the requested schedule fields and clears a resolved save error', async () => {
		appState.url = new URL('http://localhost/agents?tab=schedules');
		api.getForvenSchedulerJobs.mockResolvedValue([{
			id: 'review', name: 'Review evidence', command: 'review', enabled: true,
			schedule_type: 'interval', schedule_expr: '60000',
		}]);
		api.updateForvenSchedulerJob.mockRejectedValueOnce(new Error('Busy, retry later')).mockResolvedValue({ ok: true });
		instance = mount(AgentsPage, { target });
		await flush();
		const toggle = () => target.querySelector<HTMLButtonElement>('[aria-label="Turn off Review evidence"]')!.click();
		toggle();
		await flush();
		expect(target).toHaveTextContent('Busy, retry later');
		toggle();
		await flush();
		expect(api.updateForvenSchedulerJob).toHaveBeenLastCalledWith('review', undefined, undefined, false);
		expect(target).not.toHaveTextContent('Busy, retry later');
		target.querySelector<HTMLButtonElement>('[title="Change the schedule"]')!.click();
		await tick();
		const input = target.querySelector<HTMLInputElement>('[aria-label="Schedule"]')!;
		input.value = '7';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		await tick();
		[...target.querySelectorAll<HTMLButtonElement>('[data-testid="agents-job-row"] button')]
			.find(button => button.textContent?.trim() === 'Save')!.click();
		await flush();
		expect(api.updateForvenSchedulerJob).toHaveBeenLastCalledWith('review', 'interval', '420000', undefined);
	});

	const drawerButton = (name: string) => [...target.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')]
		.find(button => button.textContent?.trim() === name)!;

	async function openAgentSettings() {
		appState.url = new URL('http://localhost/agents?agent=simulation-agent');
		hub.getAgentWorkspace.mockResolvedValue({ documents: {}, runs: [], logs: [] });
		instance = mount(AgentsPage, { target });
		await flush();
		drawerButton('Settings').click();
		await flush();
	}

	it('routes Discord to the gateway, clearing only an explicitly confirmed legacy token', async () => {
		hub.getAgentRow.mockResolvedValue({ id: 'simulation-agent', has_discord_token: true });
		api.updateForvenAgent.mockResolvedValue({ id: 'simulation-agent', has_discord_token: false });
		api.testForvenAgentDiscord.mockResolvedValue({ channel: 'research' });
		await openAgentSettings();
		const section = target.querySelector('[data-testid="agent-discord"]')!;
		expect(section?.textContent).toContain('shared Discord bot');
		expect(section.querySelector('input[type=password]')).toBeNull();
		expect(section.querySelector('a')?.getAttribute('href')).toBe('/settings#notifications');
		drawerButton('Send channel test').click();
		await flush();
		expect(api.testForvenAgentDiscord).toHaveBeenCalledWith('simulation-agent');
		drawerButton('Remove unused token').click();
		await flush();
		drawerButton('Keep token').click();
		await flush();
		expect(api.updateForvenAgent).not.toHaveBeenCalled();
		drawerButton('Remove unused token').click();
		await flush();
		drawerButton('Confirm removal').click();
		await flush();
		expect(api.updateForvenAgent).toHaveBeenCalledWith('simulation-agent', { clear_discord_token: true });
		expect(section.textContent).not.toContain('Remove unused token');
	});

	it('keeps edits made while an earlier instruction save is pending', async () => {
		let finish!: () => void;
		api.updateForvenAgentDocument.mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
		hub.getAgentRow.mockResolvedValue({ id: 'simulation-agent', has_discord_token: false });
		await openAgentSettings();
		drawerButton('Instructions').click();
		await flush();
		const editor = target.querySelector<HTMLTextAreaElement>('[role=dialog] textarea')!;
		const edit = async (text: string) => {
			editor.value = text;
			editor.dispatchEvent(new Event('input', { bubbles: true }));
			await flush();
		};
		await edit('Submitted text');
		drawerButton('Save ROLE.md').click();
		await edit('New draft');
		finish();
		await flush();
		expect(api.updateForvenAgentDocument).toHaveBeenCalledWith('simulation-agent', 'role', 'Submitted text');
		expect(editor.value).toBe('New draft');
		expect(drawerButton('Save ROLE.md').disabled).toBe(false);
		drawerButton('Revert').click();
		await flush();
		expect(editor.value).toBe('Submitted text');
	});

	it('distinguishes an unavailable legacy token check and retries without writing', async () => {
		hub.getAgentRow.mockRejectedValueOnce(new Error('Offline')).mockResolvedValueOnce({ id: 'simulation-agent', has_discord_token: true });
		await openAgentSettings();
		expect(target.textContent).toContain('Could not check for an unused token');
		expect(drawerButton('Remove unused token')).toBeUndefined();
		drawerButton('Retry check').click();
		await flush();
		expect(drawerButton('Remove unused token')).toBeDefined();
		expect(api.updateForvenAgent).not.toHaveBeenCalled();
	});

	it('does not claim a complete count when pending approvals cannot be checked', async () => {
		appState.url = new URL('http://localhost/agents');
		api.getApprovals.mockRejectedValueOnce(new Error('Approvals offline'));
		instance = mount(AgentsPage, { target });
		await flush();
		expect(target.textContent).toContain('Decisions unavailable');
		expect(target.textContent).not.toContain('2 things need you.');
		target.querySelector<HTMLButtonElement>('[data-testid="decisions-refresh"]')!.click();
		await flush();
		expect(target.textContent).toContain('2 things need you.');
	});

	it('ignores a late response from a superseded filter', async () => {
		appState.url = new URL('http://localhost/agents?tab=tasks&status=blocked');
		let finish!: (rows: unknown[]) => void;
		const held = new Promise<unknown[]>(resolve => { finish = resolve; });
		hub.listAgentRuns.mockImplementation(({ statuses }) => statuses.includes('blocked') ? held : Promise.reject(new Error('Failed list offline')));
		instance = mount(AgentsPage, { target });
		await flush();
		[...target.querySelectorAll<HTMLButtonElement>('[aria-label="Run status"] button')].find(b => b.textContent?.startsWith('Failed'))!.click();
		await flush();
		finish([{ id: 8, display_id: 'T00008', agent_id: 'brain', status: 'blocked' }]);
		await flush();
		expect(target.textContent).toContain('Failed list offline');
		expect(target.querySelector('[data-testid="agents-run-row"]')).toBeNull();
		expect(hub.forEachRun).not.toHaveBeenCalled();
	});

	it('opens on the overview, even from the old ?tab=roster link, with the headline, roster and what needs you', async () => {
		appState.url = new URL('http://localhost/agents?tab=roster');
		instance = mount(AgentsPage, { target });
		await flush();

		const text = target.textContent ?? '';
		expect(text).toContain('3 agents: 1 working.');
		expect(text).toContain('2 things need you.');
		expect(target.querySelectorAll('[data-testid="agents-roster-row"]')).toHaveLength(3);
		expect(target.querySelectorAll('[data-testid="agents-attention-item"]')).toHaveLength(2);
		expect(text).toContain('Strat Dev · 9 blocked runs');
		expect(hub.getAgentFleet).toHaveBeenCalledWith('24h');
	});

	it('opens a real agent drawer from the default map and keeps new work on the mission form', async () => {
		appState.url = new URL('http://localhost/agents');
		instance = mount(AgentsPage, { target });
		await flush();
		const network = target.querySelector('[data-testid="agent-network"]')!;
		expect(network.querySelector('canvas')).toBeInTheDocument();
		expect(target.querySelector('a[href="/agents?tab=missions#mission-form-title"]')).toHaveTextContent('New mission');
		network.querySelector<HTMLButtonElement>('button[aria-label^="Strat Dev"]')!.click();
		expect(goto).toHaveBeenCalledWith('/agents?agent=strategy-developer', { keepFocus: true, noScroll: true });
		expect(mainnet.getMainnetResearch).toHaveBeenCalledTimes(1);
		expect(hub.setAgentEnabled).not.toHaveBeenCalled();
	});

	it('summarizes only strategies created after the previous visit inside the measured window', async () => {
		appState.url = new URL('http://localhost/agents');
		const cutoff = String(Date.now() - 30 * 60000);
		localStorage.setItem('forven.agents.lastOutput', cutoff);
		hub.getAgentYield.mockResolvedValue({
			days: 1, since: iso(1440), until: iso(0), ideas: {}, spend: {},
			strategies: [
				{ id: 'S1', agent_id: 'brain', stage: 'paper', created_at: iso(38) },
				{ id: 'S2', agent_id: 'brain', stage: 'quick_screen', created_at: iso(12) },
			],
		});
		instance = mount(AgentsPage, { target });
		await flush();
		const brief = target.querySelector('[data-testid="agents-brief"]');
		expect(brief).toHaveTextContent('Since your last visit · 1 candidate created.');
		expect(brief).not.toHaveTextContent('reached paper');
	});

	it('reports a failed provider health check and retries it without claiming zero needs', async () => {
		appState.url = new URL('http://localhost/agents');
		api.getProviderHealth.mockRejectedValueOnce(new Error('Service offline'));
		instance = mount(AgentsPage, { target });
		await flush();
		expect(target.textContent).toContain('Provider health unavailable');
		const retry = [...target.querySelectorAll('button')].find((button) => button.textContent?.includes('Retry provider check'));
		expect(retry).toBeDefined();
		retry?.click();
		await flush();
		expect(target.textContent).not.toContain('Provider health unavailable');
		expect(api.getProviderHealth).toHaveBeenCalledTimes(2);
	});

	it('ignores a late 24-hour error after switching the fleet to seven days', async () => {
		appState.url = new URL('http://localhost/agents');
		let fail!: (error: Error) => void;
		hub.getAgentFleet.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
		instance = mount(AgentsPage, { target });
		await flush();
		const week = [...target.querySelectorAll('button')].find((button) => button.textContent?.trim() === '7d');
		week?.click();
		await flush();
		fail(new Error('Outdated response'));
		await flush();
		expect(target.textContent).not.toContain('Outdated response');
		expect(target.textContent).toContain('3 agents: 1 working.');
		expect(hub.getAgentFleet).toHaveBeenLastCalledWith('7d');
		localStorage.removeItem('forven.agents.window');
	});

	it('offers no pause switch for the Brain and asks before pausing another agent', async () => {
		appState.url = new URL('http://localhost/agents');
		instance = mount(AgentsPage, { target });
		await flush();

		const view = target.querySelector('[aria-label="Agent view"]')!;
		[...view.querySelectorAll('button')].find(button => button.textContent?.trim() === 'List')!.click();
		await flush();
		const rows = [...target.querySelectorAll('[data-testid="agents-roster-row"]')];
		const buttons = (row: Element) => [...row.querySelectorAll('button')].map((button) => button.textContent?.trim());
		expect(buttons(rows[0])).not.toContain('Pause');
		const pause = [...rows[2].querySelectorAll('button')].find((button) => button.textContent?.trim() === 'Pause') as HTMLButtonElement;
		pause.click();
		await flush();

		const dialog = target.ownerDocument.querySelector('[data-testid="desk-confirm"]');
		expect(dialog?.textContent).toContain('Pause Simulation Agent?');
		expect(dialog?.textContent).toContain('Walk-forward validation backtests stop');
		(target.ownerDocument.querySelector('[data-testid="desk-confirm-go"]') as HTMLButtonElement).click();
		await flush();
		expect(hub.setAgentEnabled).toHaveBeenCalledWith('simulation-agent', false);
	});

	it('defaults Runs to All in the first position with status buckets in lifecycle order', async () => {
		appState.url = new URL('http://localhost/agents?tab=tasks');
		instance = mount(AgentsPage, { target });
		await flush();

		expect(target.querySelector('[data-testid="agents-runs"]')).not.toBeNull();
		expect(hub.listAgentRuns).toHaveBeenCalledWith({ statuses: [], agentId: undefined, limit: 400 });
		const buttons = [...target.querySelectorAll('[aria-label="Run status"] button')];
		const labels = buttons.map((button) => button.textContent?.replace(/\s*\d[\d,]*$/, '').trim());
		expect(labels).toEqual(['All', 'Running', 'Queued', 'Needs a look', 'Blocked', 'Failed', 'Done', 'Cancelled']);
		expect(buttons[0]?.getAttribute('aria-pressed')).toBe('true');
	});

	it('requires a current run before confirming a dismissal during a refresh', async () => {
		appState.url = new URL('http://localhost/agents?tab=tasks');
		const run = { id: 3, display_id: 'T3', agent_id: 'simulation-agent', status: 'blocked', type: 'analysis', error: 'Old blocker' };
		hub.listAgentRuns.mockResolvedValue([run]);
		instance = mount(AgentsPage, { target });
		await flush();
		const dismiss = [...target.querySelectorAll<HTMLButtonElement>('[data-testid="agents-run-row"] button')]
			.find(button => button.textContent?.trim() === 'Dismiss')!;
		dismiss.click();
		await flush();
		const confirm = target.querySelector<HTMLButtonElement>('[data-testid="desk-confirm-go"]')!;
		let finish!: () => void;
		hub.listAgentRuns.mockReturnValueOnce(new Promise(resolve => {
			finish = () => resolve([{ ...run, status: 'failed', error: 'New failure' }]);
		}));
		target.querySelector<HTMLButtonElement>('button[title="Refresh"]')!.click();
		await flush();
		expect(confirm).toBeDisabled();
		confirm.click();
		expect(hub.forEachRun).not.toHaveBeenCalled();
		finish();
		await flush();
		expect(confirm).toBeEnabled();
		confirm.click();
		await flush();
		expect(target).toHaveTextContent('The runs changed');
		expect(hub.forEachRun).not.toHaveBeenCalled();
	});

	it('offers Resume only after a provider receipt hold clears', async () => {
		appState.url = new URL('http://localhost/agents?tab=tasks&status=blocked');
		const held = { id: 3, display_id: 'T3', agent_id: 'simulation-agent', status: 'blocked', type: 'research', provider_receipt_hold: true };
		hub.listAgentRuns.mockResolvedValue([held]);
		instance = mount(AgentsPage, { target });
		await flush();
		const row = target.querySelector<HTMLElement>('[data-testid="agents-run-row"]')!;
		const actions = (el: Element) => [...el.querySelectorAll('button')].map(button => button.textContent?.trim());
		expect(row).toHaveTextContent('Reconcile the outstanding provider receipt');
		expect(actions(row)).toEqual(['Dismiss']);
		row.click();
		await flush();
		const details = target.querySelector('[aria-label="Run details"]')!;
		expect(details).toHaveTextContent('Reconcile the outstanding provider receipt');
		expect(actions(details)).toEqual(['Dismiss']);
		row.querySelector<HTMLInputElement>('input')!.click();
		await flush();
		const bulk = target.querySelector('[data-testid="agents-runs-bulk"]')!;
		const resume = bulk.querySelector<HTMLButtonElement>('button')!;
		expect(resume).toHaveTextContent('Resume 0');
		expect(resume).toBeDisabled();
		expect(hub.forEachRun).not.toHaveBeenCalled();

		hub.listAgentRuns.mockResolvedValueOnce([{ ...held, provider_receipt_hold: false }]);
		target.querySelector<HTMLButtonElement>('button[title="Refresh"]')!.click();
		await flush();
		expect(actions(row)).toEqual(['Resume', 'Dismiss']);
		expect(resume).toHaveTextContent('Resume 1');
		expect(resume).toBeEnabled();
	});

	it('routes comparison decisions to Missions and keeps bulk run actions scoped to eligible tasks', async () => {
		appState.url = new URL('http://localhost/agents?tab=tasks&status=blocked');
		const missionId = 'a'.repeat(32);
		const base = { agent_id: 'simulation-agent', status: 'blocked', type: 'research_comparison' };
		hub.listAgentRuns.mockResolvedValue([
			{ ...base, id: 1, display_id: 'T1', mission_id: missionId, mission_terminal: false },
			{ ...base, id: 2, display_id: 'T2', mission_id: 'b'.repeat(32), mission_terminal: true },
			{ ...base, id: 3, display_id: 'T3', type: 'analysis' },
			{ ...base, id: 4, display_id: 'T4', type: 'analysis', mission_id: 'c'.repeat(32), mission_terminal: false },
			{ ...base, id: 5, display_id: 'T5', type: 'review_experiment', agent_id: '@skeptic', mission_id: missionId, mission_terminal: false },
			{ ...base, id: 6, display_id: 'T6', type: 'review_experiment', agent_id: '@skeptic' },
			{ ...base, id: 7, display_id: 'T7', type: 'review_experiment', agent_id: '@skeptic', mission_id: missionId, mission_terminal: true, mission_dismissible: false },
			{ ...base, id: 8, display_id: 'T8', type: 'risk_audit', brain_mission_hold: 'This Brain assignment is closed.' },
		]);
		hub.forEachRun.mockResolvedValue({ ok: 1, failed: [] });
		vi.spyOn(window, 'confirm').mockReturnValue(true);
		instance = mount(AgentsPage, { target });
		await flush();

		const [active, history, ordinary, linked, review, unlinkedReview, projected, closed] = target.querySelectorAll<HTMLTableRowElement>('[data-testid="agents-run-row"]');
		const actions = (el: Element) => [...el.querySelectorAll('button')].map(button => button.textContent?.trim());
		const missionLink = (el: Element) => [...el.querySelectorAll('a')].find(link => link.textContent?.trim() === 'Open mission');
		expect(actions(active)).toEqual([]);
		expect(active.querySelector('input')?.disabled).toBe(true);
		expect(missionLink(active)?.getAttribute('href')).toBe(`/agents?tab=missions&missionId=${missionId}`);
		expect(actions(history)).toEqual(['Dismiss']);
		expect(actions(ordinary)).toEqual(['Resume', 'Dismiss']);
		expect(actions(linked)).toEqual([]);
		expect(actions(review)).toEqual([]);
		expect(review).toHaveTextContent('Skeptic');
		expect(missionLink(review)?.getAttribute('href')).toBe(`/agents?tab=missions&missionId=${missionId}`);
		expect(actions(unlinkedReview)).toEqual([]);
		expect(actions(projected)).toEqual([]);
		expect(actions(closed)).toEqual(['Dismiss']);
		expect(closed).toHaveTextContent('This Brain assignment is closed.');
		expect(projected.querySelector('input')?.disabled).toBe(true);
		active.click();
		await flush();
		const details = target.querySelector('[aria-label="Run details"]')!;
		expect(missionLink(details)?.getAttribute('href')).toBe(`/agents?tab=missions&missionId=${missionId}`);
		expect(actions(details)).toEqual([]);

		const selectAll = target.querySelector<HTMLInputElement>('[aria-label="Select all shown runs"]')!;
		selectAll.click();
		await flush();
		const bulk = () => target.querySelector('[data-testid="agents-runs-bulk"]')!;
		expect(actions(bulk())).toEqual(['Resume 1', 'Dismiss 3', 'Clear']);
		bulk().querySelectorAll('button')[0].click();
		await flush();
		expect(hub.forEachRun).toHaveBeenCalledTimes(0);
		target.querySelector<HTMLButtonElement>('[data-testid="desk-confirm-go"]')!.click();
		await flush();
		expect(hub.forEachRun.mock.calls[0][0]).toEqual([3]);
		selectAll.click();
		await flush();
		bulk().querySelectorAll('button')[1].click();
		await flush();
		expect(hub.forEachRun).toHaveBeenCalledTimes(1);
		target.querySelector<HTMLButtonElement>('[data-testid="desk-confirm-go"]')!.click();
		await flush();
		expect(hub.forEachRun.mock.calls[1][0]).toEqual([2, 3, 8]);
	});

	it('counts and filters Skeptic reviews in Runs without a roster entry or a matching row on the first page', async () => {
		appState.url = new URL('http://localhost/agents?tab=tasks&status=blocked');
		hub.getAgentFleet.mockResolvedValue({
			...fleet(), has_reviews: true, run_counts: {
				'@skeptic': { running: 1, blocked: 2, failed: 0 },
				'strategy-developer': { running: 1, blocked: 9, failed: 0 },
				'simulation-agent': { running: 0, blocked: 0, failed: 27 },
			},
		});
		instance = mount(AgentsPage, { target });
		await flush();
		const counts = () => target.querySelector('[aria-label="Run status"]')!;
		expect(counts()).toHaveTextContent(/Running\s*2/);
		expect(counts()).toHaveTextContent(/Blocked\s*11/);
		expect(counts()).toHaveTextContent(/Needs a look\s*38/);
		const select = target.querySelector<HTMLSelectElement>('select[aria-label="Agent"]')!;
		expect(select.querySelector('option[value="@skeptic"]')).toHaveTextContent('Skeptic');
		select.value = '@skeptic';
		select.dispatchEvent(new Event('change'));
		await flush();
		expect(hub.listAgentRuns).toHaveBeenLastCalledWith({ statuses: ['blocked'], agentId: '@skeptic', limit: 400 });
		expect(counts()).toHaveTextContent(/Running\s*1/);
		expect(counts()).toHaveTextContent(/Blocked\s*2/);
		expect(counts()).toHaveTextContent(/Needs a look\s*2/);
		expect(counts()).toHaveTextContent(/Failed\s*0/);
	});

	it('keeps the old Task Manager links: ?tab=tasks&status=failed lists failed runs', async () => {
		appState.url = new URL('http://localhost/agents?tab=tasks&status=failed');
		instance = mount(AgentsPage, { target });
		await flush();

		expect(target.querySelector('[data-testid="agents-runs"]')).not.toBeNull();
		expect(hub.listAgentRuns).toHaveBeenCalledWith({ statuses: ['failed', 'error'], agentId: undefined, limit: 400 });
		const failed = [...target.querySelectorAll('[aria-label="Run status"] button')].find((button) => button.textContent?.startsWith('Failed'));
		expect(failed?.getAttribute('aria-pressed')).toBe('true');
		expect(failed?.textContent).toContain('27');
	});

	it('uses in-place Runs navigation and refreshes the selected list from the toolbar', async () => {
		appState.url = new URL('http://localhost/agents?tab=tasks&status=blocked&model=old');
		instance = mount(AgentsPage, { target });
		await flush();
		const search = target.querySelector<HTMLInputElement>('[aria-label="Search runs"]')!;
		expect(search.value).toBe('old');

		appState.url = new URL('http://localhost/agents?tab=tasks&status=failed&agent=brain');
		subscribers.forEach(update => update(appState));
		await flush();
		const query = { statuses: ['failed', 'error'], agentId: 'brain', limit: 400 };
		expect(hub.listAgentRuns).toHaveBeenLastCalledWith(query);
		expect(search.value).toBe('');

		hub.listAgentRuns.mockResolvedValue([{ id: 2, display_id: 'T00002', title: 'Updated failure', agent_id: 'brain', status: 'failed' }]);
		target.querySelector<HTMLButtonElement>('button[title="Refresh"]')!.click();
		await flush();
		expect(hub.listAgentRuns).toHaveBeenCalledTimes(3);
		expect(hub.listAgentRuns).toHaveBeenLastCalledWith(query);
		expect(target.querySelector('[data-testid="agents-run-row"]')).toHaveTextContent('Updated failure');
	});

	it('lands the old Setup links on the new sections', async () => {
		for (const [tab, section] of [
			['routing', 'setup-agent-models'],
			['health', 'setup-providers'],
			['providers', 'setup-providers'],
			['models', 'setup-shortlist'],
		]) {
			appState.url = new URL(`http://localhost/agents?tab=${tab}`);
			instance = mount(AgentsPage, { target });
			await flush();
			expect(target.querySelector(`[data-testid="${section}"]`), tab).not.toBeNull();
			unmount(instance);
			instance = null;
		}
	});

	it('shows mainnet research on Overview independently of paper missions and rechecks on Refresh', async () => {
		const list = vi.spyOn(missions, 'listResearchMissions').mockRejectedValue(new ApiError(404, 'off'));
		vi.mocked(mainnet.getMainnetResearch).mockResolvedValueOnce({ ...research, enabled: true });
		appState.url = new URL('http://localhost/agents');
		instance = mount(AgentsPage, { target });
		await flush();
		expect(target.textContent).toContain('Mainnet research');
		[...target.querySelectorAll('button')].find(button => button.textContent?.trim() === 'Refresh')!.click();
		await flush();
		expect(mainnet.getMainnetResearch).toHaveBeenCalledTimes(2);
		expect(target.textContent).not.toContain('Mainnet research');
		expect(list).toHaveBeenCalledWith('active');
		expect(target.querySelector('a[href*="mission-form-title"]')).toBeNull();
	});

	it('populates Missions from separate sources when directed work is disabled and removes inaccessible data on refresh', async () => {
		vi.mocked(missions.listResearchMissions).mockResolvedValue({
			enabled: false, items: [], next_cursor: null, disabled_reason: 'Set FORVEN_RESEARCH_MISSIONS=1', capability: {} as missions.MissionCapability,
		});
		vi.mocked(mainnet.getMainnetResearch).mockResolvedValueOnce({ ...research, enabled: true, active: true, investigating: true,
			report: { start: iso(10080), end: iso(1), live_verified: 2, live_unverified: 1, paper_members: null,
				findings: [{ key: 'live:receipts', title: 'Check receipt coverage', evidence: '2 of 3', action: 'Check the missing receipt.', repeated: false }] },
		});
		const update = vi.spyOn(mainnet, 'updateMainnetResearch');
		const item = { id: 42, situation_summary: 'Compare turnover across windows', created_at: iso(12) } as brain.BrainDecisionRow;
		vi.mocked(brain.getBrainDecisions).mockResolvedValue({ items: [item], total: 1, limit: 1, offset: 0 });
		const read = vi.spyOn(brain, 'getBrainDecision').mockResolvedValueOnce({ ...item, linked_tasks: [{
			id: 26, display_id: 'T00026', title: 'Measure churn', agent_id: 'simulation-agent', status: 'done',
			type: 'research_comparison', model_id: null, provider: null, strategy_id: null, created_at: iso(12), completed_at: iso(8), cost_usd: null,
		}] });
		appState.url = new URL('http://localhost/agents?tab=missions');
		instance = mount(AgentsPage, { target });
		await flush();
		const control = target.querySelector('[data-testid=mission-control]')!;
		expect(control).toHaveTextContent('Check receipt coverage');
		expect(control).toHaveTextContent('Create a strategy');
		expect(control.querySelector('a[href^="/tasks/T00026"]')).toHaveTextContent('Simulation Agent');
		expect(control.querySelector('a[href*="d_id=42"]')).toHaveTextContent('Brain decision #42');
		expect(read).toHaveBeenCalledWith(42);
		expect(target.textContent).not.toMatch(/New work is unavailable|FORVEN_RESEARCH_MISSIONS|No saved missions yet/);
		expect(target.querySelector('#mission-form-title')).toBeNull();
		vi.mocked(mainnet.getMainnetResearch).mockRejectedValueOnce(new ApiError(403, 'private'));
		read.mockRejectedValueOnce(new ApiError(403, 'private'));
		[...target.querySelectorAll('button')].find(button => button.textContent?.trim() === 'Refresh missions')!.click();
		await flush();
		expect(control.textContent).not.toMatch(/Measure churn|Check receipt coverage|private/);
		expect(control).toHaveTextContent('Create a strategy');
		expect(update).not.toHaveBeenCalled();
	});

	it('keeps the workspace usable during research outages and recovers on refresh', async () => {
		vi.mocked(mainnet.getMainnetResearch).mockRejectedValueOnce(new Error('no connection'));
		appState.url = new URL('http://localhost/agents?tab=missions');
		instance = mount(AgentsPage, { target });
		await flush();
		expect(target.textContent).toContain('Could not refresh research status.');
		expect(target.querySelector('#mission-form-title')).not.toBeNull();
		vi.mocked(mainnet.getMainnetResearch).mockResolvedValueOnce({ ...research, enabled: true, active: true });
		[...target.querySelectorAll('button')].find(button => button.textContent?.trim() === 'Refresh missions')!.click();
		await flush();
		expect(target.textContent).not.toContain('Could not refresh research status.');
		expect(target.querySelector('[data-testid=investigation-board]')).toHaveTextContent('Daily checks');
	});

	it('keeps the selected mission private on denied access and clears its ID when switching to Runs', async () => {
		const list = vi.spyOn(missions, 'listResearchMissions').mockRejectedValue(new ApiError(403, 'private detail'));
		appState.url = new URL('http://localhost/agents?tab=missions&missionId=private');
		instance = mount(AgentsPage, { target });
		await flush();
		expect(list).toHaveBeenCalledTimes(1);
		const nav = target.querySelector('nav[aria-label="Agents sections"]')!;
		expect(nav.querySelector('[aria-current="page"]')?.textContent?.trim()).toBe('Missions');
		expect(target.querySelector('[data-testid="research-missions"]')?.textContent).toContain('Operator access');
		expect(target.textContent).not.toContain('private detail');
		[...nav.querySelectorAll('button')].find(button => button.textContent?.trim().startsWith('Runs'))!.click();
		expect(goto).toHaveBeenCalledExactlyOnceWith('/agents?tab=tasks', { keepFocus: true, noScroll: true });
	});

	it('opens discovery links independently of the roster and removes both private IDs on tab changes', async () => {
		const id = 'f'.repeat(64);
		const read = vi.spyOn(findings, 'getResearchFinding').mockRejectedValue(new ApiError(403, 'private detail'));
		appState.url = new URL(`http://localhost/agents?tab=discoveries&missionId=parent&finding=${id}`);
		instance = mount(AgentsPage, { target });
		await flush();
		expect(read).toHaveBeenCalledExactlyOnceWith(id);
		const nav = target.querySelector('nav[aria-label="Agents sections"]')!;
		expect(nav.querySelector('[aria-current="page"]')).toHaveTextContent('Discoveries');
		expect(target.querySelector('[data-testid="research-discoveries"]')).toHaveTextContent('Operator access');
		expect(target.textContent).not.toContain('private detail');
		expect(hub.getAgentFleet).not.toHaveBeenCalled();
		expect(api.getForvenAgentModelOptions).not.toHaveBeenCalled();
		expect(api.getProviderHealth).not.toHaveBeenCalled();
		expect(api.getForvenSchedulerJobs).not.toHaveBeenCalled();
		[...nav.querySelectorAll('button')].find(button => button.textContent?.trim() === 'Missions')!.click();
		expect(goto).toHaveBeenCalledExactlyOnceWith('/agents?tab=missions', { keepFocus: true, noScroll: true });
	});

	it('suspends the roster and provider feeds only while reading Discoveries', async () => {
		vi.spyOn(findings, 'listResearchFindings').mockResolvedValue({
			enabled: false, disabled_reason: 'History is off.', items: [], next_cursor: null, publication_hold: '',
		});
		appState.url = new URL('http://localhost/agents?tab=discoveries');
		instance = mount(AgentsPage, { target });
		await flush();
		const visit = async (tab: string) => {
			appState.url = new URL('http://localhost/agents?tab=' + tab);
			subscribers.forEach(update => update(appState));
			await flush();
		};
		await visit('overview');
		expect(hub.getAgentFleet).toHaveBeenCalledTimes(1);
		expect(api.getProviderHealth).toHaveBeenCalledTimes(1);
		await visit('discoveries');
		expect(target.querySelector('[data-testid="research-discoveries"]')).toHaveTextContent('History is off.');
		expect(hub.getAgentFleet).toHaveBeenCalledTimes(1);
		expect(api.getProviderHealth).toHaveBeenCalledTimes(1);
		await visit('overview');
		expect(hub.getAgentFleet).toHaveBeenCalledTimes(2);
		expect(api.getProviderHealth).toHaveBeenCalledTimes(2);
		expect(target.querySelector('[data-testid="research-discoveries"]')).toBeNull();
	});

	it('keeps unsaved setup preferences when a switch to Missions is declined', async () => {
		const discard = vi.spyOn(window, 'confirm').mockReturnValue(false);
		api.getForvenAgentModelOptions.mockResolvedValue({ options: [
			{ key: 'offline:sample', provider: 'offline', model_id: 'sample', label: 'Sample', enabled: true },
		] });
		await agentsConfig.load();
		appState.url = new URL('http://localhost/agents?tab=models');
		instance = mount(AgentsPage, { target });
		await flush();
		const buttons = () => [...target.querySelectorAll('button')];
		buttons().find(button => button.textContent?.trim() === 'Remove them')!.click();
		await tick();
		buttons().find(button => button.textContent?.trim() === 'Missions')!.click();
		expect(discard).toHaveBeenCalledTimes(1);
		expect(goto).not.toHaveBeenCalled();
		expect(target.querySelector('[data-testid="setup-shortlist"]')?.textContent).toContain('Save shortlist');
	});

	it('guards pending setup edits after using the current setup tab with a retained filter', async () => {
		const discard = vi.spyOn(window, 'confirm').mockReturnValue(true);
		api.getForvenAgentModelOptions.mockResolvedValue({ options: [
			{ key: 'offline:sample', provider: 'offline', model_id: 'sample', label: 'Sample', enabled: true },
		] });
		await agentsConfig.load();
		appState.url = new URL('http://localhost/agents?tab=models&status=failed');
		instance = mount(AgentsPage, { target });
		await flush();
		const button = (name: string) => [...target.querySelectorAll('button')].find(el => el.textContent?.trim() === name)!;
		button('Remove them').click();
		await tick();
		target.querySelector<HTMLButtonElement>('[aria-label="Agent setup"]')!.click();
		expect(discard).not.toHaveBeenCalled();
		expect(goto).toHaveBeenCalledWith('/agents?tab=models', { keepFocus: true, noScroll: true });
		appState.url = new URL('http://localhost/agents?tab=models');
		subscribers.forEach(update => update(appState));
		await flush();
		expect(button('Save shortlist')).toBeEnabled();
		discard.mockReturnValue(false);
		goto.mockClear();
		button('Missions').click();
		await tick();
		expect(discard).toHaveBeenCalledOnce();
		expect(goto).not.toHaveBeenCalled();
	});

	it('does not lose Shortlist edits made while a save is pending', async () => {
		const entry = (name: string, enabled: boolean) => ({ key: 'openai:' + name, provider: 'openai', model_id: name, label: name, enabled });
		api.getForvenAuthProviders.mockResolvedValue({ providers: [{ provider: 'openai', connected: true }] });
		api.getForvenAgentModelOptions.mockResolvedValue({ options: [entry('first', true), entry('second', false)] });
		await agentsConfig.load();
		let finish!: () => void;
		api.updateSettingsSection.mockReturnValueOnce(new Promise<void>(resolve => { finish = resolve; }));
		appState.url = new URL('http://localhost/agents?tab=models');
		instance = mount(AgentsPage, { target });
		await flush();
		const button = (name: string) => [...target.querySelectorAll('button')].find(el => el.textContent?.trim() === name)!;
		const search = target.querySelector<HTMLInputElement>('[aria-label="Find a model"]')!;
		search.value = 'openai';
		search.dispatchEvent(new Event('input'));
		await flush();
		target.querySelector<HTMLInputElement>('[aria-label="Shortlist first"]')!.click();
		await flush();
		button('Save shortlist').click();
		await flush();
		target.querySelector<HTMLInputElement>('[aria-label="Shortlist second"]')!.click();
		await flush();
		finish();
		await flush();
		expect(api.updateSettingsSection).toHaveBeenCalledExactlyOnceWith('agent-model-keys', { agent_model_keys: [] });
		expect(button('Save shortlist')).toBeEnabled();
		expect(target.querySelector('[data-testid="setup-shortlist-save"]')).toHaveTextContent('1 to add');
	});

	it('adopts the recovered model shortlist when there are no local edits', async () => {
		api.getForvenAuthProviders.mockResolvedValue({ providers: [{ provider: 'openai', connected: true }] });
		api.getForvenAgentModelOptions.mockRejectedValueOnce(new Error('Model list unavailable'));
		api.getForvenAgentModelOptions.mockResolvedValue({ options: [{ key: 'openai:sample', provider: 'openai', model_id: 'sample', label: 'Sample', enabled: true }] });
		appState.url = new URL('http://localhost/agents?tab=models');
		instance = mount(AgentsPage, { target });
		await flush();
		const shortlist = target.querySelector('[data-testid="setup-shortlist"]')!;
		expect(shortlist.querySelector('[role="alert"]')).toHaveTextContent('Model list unavailable');
		[...shortlist.querySelectorAll('button')].find(button => button.textContent?.trim() === 'Refresh model lists')!.click();
		await flush();
		expect(shortlist.querySelector('[aria-label="Shortlist sample"]')).toBeChecked();
		expect(shortlist.querySelector('[data-testid="setup-shortlist-save"]')).toBeNull();
	});
});
