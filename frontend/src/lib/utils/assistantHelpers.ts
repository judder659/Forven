import type { PageContext } from '$lib/stores/pageContext';

export type ToolDisplay = {
	label: string;
	activeLabel: string;
};

const TOOL_DISPLAY_MAP: Record<string, ToolDisplay> = {
	get_portfolio_status: { label: 'Checked portfolio & risk', activeLabel: 'Checking portfolio & risk…' },
	get_pipeline_status: { label: 'Checked pipeline', activeLabel: 'Checking pipeline…' },
	get_market_regime: { label: 'Checked market regime', activeLabel: 'Checking market regime…' },
	get_strategy_detail: { label: 'Read strategy details', activeLabel: 'Reading strategy details…' },
	get_gate_report: { label: 'Checked gate report', activeLabel: 'Checking gate report…' },
	get_app_guide: { label: 'Looked up app guide', activeLabel: 'Looking up app guide…' },
	open_app_page: { label: 'Opened app page', activeLabel: 'Opening page…' },
	navigate: { label: 'Opened app page', activeLabel: 'Opening page…' },
	list_strategies: { label: 'Listed strategies', activeLabel: 'Listing strategies…' },
	get_recent_trades: { label: 'Checked recent trades', activeLabel: 'Checking recent trades…' },
	get_settings_overview: { label: 'Read settings', activeLabel: 'Reading settings…' },
	get_ops_overview: { label: 'Checked system ops', activeLabel: 'Checking system ops…' },
	list_hypotheses: { label: 'Checked ideas & hypotheses', activeLabel: 'Checking hypotheses…' },
	list_bots: { label: 'Checked Bot Factory', activeLabel: 'Checking Bot Factory…' },
	list_agent_tasks: { label: 'Checked agent tasks', activeLabel: 'Checking agent tasks…' },
	list_local_datasets: { label: 'Checked local datasets', activeLabel: 'Checking datasets…' },
	get_local_ohlcv: { label: 'Read market candles', activeLabel: 'Reading market candles…' },
	read_file: { label: 'Read workspace file', activeLabel: 'Reading file…' },
	recall_similar_situation: { label: 'Searched prior memory', activeLabel: 'Searching memory…' },
	list_hypothesis_artifacts: { label: 'Checked research notes', activeLabel: 'Checking research notes…' },
	forven_get_results: { label: 'Read backtest results', activeLabel: 'Reading backtest results…' },
	assistant_create_strategy: { label: 'Created draft strategy', activeLabel: 'Creating draft strategy…' },
	assistant_run_backtest: { label: 'Ran backtest', activeLabel: 'Running backtest…' },
	assistant_enqueue_candidate: { label: 'Enqueued for gauntlet', activeLabel: 'Submitting to gauntlet…' },
	promote_strategy: { label: 'Promote strategy', activeLabel: 'Promoting strategy…' },
	assign_agent_task: { label: 'Assign agent task', activeLabel: 'Assigning agent task…' },
	assistant_register_strategy_file: { label: 'Register strategy file', activeLabel: 'Registering strategy file…' },
};

export function getToolDisplay(name?: string): ToolDisplay {
	if (!name) return { label: 'Ran lookup', activeLabel: 'Working…' };
	if (TOOL_DISPLAY_MAP[name]) return TOOL_DISPLAY_MAP[name];
	const pretty = name
		.replace(/^assistant_/, '')
		.replace(/^forven_/, '')
		.replace(/_/g, ' ');
	return {
		label: pretty.charAt(0).toUpperCase() + pretty.slice(1),
		activeLabel: `Running ${pretty}…`,
	};
}

export type ActionMeta = {
	badge: string;
	tone: 'amber' | 'rose' | 'sky';
	details: Array<{ label: string; value: string }>;
};

export function getActionMeta(name?: string, input?: Record<string, unknown>): ActionMeta {
	const data = input ?? {};
	const details: Array<{ label: string; value: string }> = [];

	if (name === 'promote_strategy') {
		const sid = String(data.strategy_id ?? data.id ?? '').trim();
		const stage = String(data.new_status ?? data.target_stage ?? data.to_status ?? data.stage ?? '').trim();
		const reason = String(data.reason ?? '').trim();
		if (sid) details.push({ label: 'Strategy', value: sid });
		if (stage) details.push({ label: 'Target stage', value: stage });
		if (reason) details.push({ label: 'Reason', value: reason });
		return {
			badge: stage.toLowerCase().includes('live') ? 'Live Promotion' : 'Stage Promotion',
			tone: stage.toLowerCase().includes('live') ? 'rose' : 'amber',
			details,
		};
	}

	if (name === 'assistant_register_strategy_file') {
		const fp = String(data.file_path ?? data.module_name ?? '').trim();
		if (fp) details.push({ label: 'File', value: fp });
		return {
			badge: 'Custom Code Import',
			tone: 'rose',
			details,
		};
	}

	if (name === 'assign_agent_task') {
		const agent = String(data.agent_id ?? '').trim();
		const title = String(data.title ?? data.task_type ?? '').trim();
		if (agent) details.push({ label: 'Agent', value: agent });
		if (title) details.push({ label: 'Task', value: title });
		return {
			badge: 'Agent Task',
			tone: 'sky',
			details,
		};
	}

	for (const [k, v] of Object.entries(data).slice(0, 4)) {
		if (v === undefined || v === null || v === '') continue;
		const str = typeof v === 'string' ? v : JSON.stringify(v);
		details.push({
			label: k.replace(/_/g, ' '),
			value: str.length > 80 ? str.slice(0, 80) + '…' : str,
		});
	}
	return { badge: 'Confirm Action', tone: 'amber', details };
}

export function buildContextualSuggestions(pc: PageContext | null | undefined): string[] {
	const kind = pc?.page_kind || 'dashboard';
	const entityLabel = pc?.entity?.label || pc?.entity?.id;
	switch (kind) {
		case 'strategy_detail':
			return [
				entityLabel ? `How is ${entityLabel} doing?` : 'How is this strategy doing?',
				'Why is it stuck at this stage?',
				'How could I improve it?',
			];
		case 'live_trading':
			return ['How is the live book doing?', 'Any risk warnings right now?', 'Check open live positions'];
		case 'paper_trading':
			return ['How is the paper book doing?', 'Any open positions?', 'How do I set a stop-loss manually?'];
		case 'lab':
			return ['Create a BTC mean-reversion strategy', "What's in the pipeline?", 'How does a strategy reach paper?'];
		case 'data_engine':
			return ['What datasets do we have?', 'Any data gaps?', 'How do I add a new data feed?'];
		case 'pipeline':
			return ["What's in the pipeline?", 'Anything waiting on me?'];
		case 'risk':
			return ["How's the portfolio?", 'Explain the kill-switch rules', 'What does emergency halt do?'];
		case 'bot_factory':
			return ['How do bots differ from strategies?', 'Walk me through taking a bot live', 'How are my bots doing?'];
		case 'approvals':
			return ['What approvals are pending?', 'What do the approval modes mean?'];
		case 'agents':
			return ['What does each agent do?', 'How do I change your model?', 'Any agent tasks running?'];
		case 'settings':
			return ['Explain the gate presets', 'Walk me through going live safely', 'What does each section control?'];
		case 'brain':
			return ['What has the Brain decided lately?', 'How does the Brain work?'];
		case 'integrations':
			return ['How do I connect Claude to Forven?', 'What are agent tool servers?'];
		case 'diagnostics':
			return ['Is everything healthy?', 'Anything waiting on me?'];
		case 'strategy_creator':
			return ['How does the Strategy Creator work?', 'What happens after Send to Forge?'];
		case 'backtest':
			return ['How do I read these results?', 'Backtest one of my strategies'];
		case 'tasks':
			return ['Any agent tasks running?', "What's this task doing?"];
		default:
			return ["How's the portfolio?", 'What can I do on this page?', 'What needs my attention?'];
	}
}

export function formatRelativeTime(iso: string): string {
	try {
		const then = new Date(iso).getTime();
		if (!Number.isFinite(then)) return '';
		const diffSec = Math.max(0, Math.floor((Date.now() - then) / 1000));
		if (diffSec < 60) return 'just now';
		const diffMin = Math.floor(diffSec / 60);
		if (diffMin < 60) return `${diffMin}m ago`;
		const diffHr = Math.floor(diffMin / 60);
		if (diffHr < 24) return `${diffHr}h ago`;
		const diffDay = Math.floor(diffHr / 24);
		if (diffDay < 7) return `${diffDay}d ago`;
		return new Date(iso).toLocaleDateString();
	} catch {
		return '';
	}
}
