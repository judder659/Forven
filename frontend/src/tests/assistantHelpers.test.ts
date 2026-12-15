import { beforeEach, describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import {
	buildContextualSuggestions,
	getActionMeta,
	getToolDisplay,
} from '../lib/utils/assistantHelpers';
import {
	assistantUI,
	DEFAULT_ASSISTANT_WIDTH,
	MAX_ASSISTANT_WIDTH,
	MIN_ASSISTANT_WIDTH,
	openAssistant,
	setAssistantWidth,
	toggleAssistantWide,
	WIDE_ASSISTANT_WIDTH,
} from '../lib/stores/assistantUI';

describe('assistantHelpers', () => {
	it('humanizes known and unknown tool names', () => {
		expect(getToolDisplay('get_gate_report').label).toBe('Checked gate report');
		expect(getToolDisplay('assistant_run_backtest').activeLabel).toContain('backtest');
		expect(getToolDisplay('assistant_custom_lookup').label).toBe('Custom lookup');
	});

	it('shows the exact target sent by the promotion tool schema', () => {
		const action = getActionMeta('promote_strategy', { strategy_id: 'S42', new_status: 'paper' });
		expect(action.details).toEqual([
			{ label: 'Strategy', value: 'S42' },
			{ label: 'Target stage', value: 'paper' },
		]);
	});

	it('builds structured action metadata with risk tone', () => {
		const live = getActionMeta('promote_strategy', {
			strategy_id: 'S00719',
			target_stage: 'live_graduated',
		});
		expect(live.badge).toBe('Live Promotion');
		expect(live.tone).toBe('rose');
		expect(live.details).toEqual([
			{ label: 'Strategy', value: 'S00719' },
			{ label: 'Target stage', value: 'live_graduated' },
		]);

		const reg = getActionMeta('assistant_register_strategy_file', {
			file_path: 'forven/strategies/custom/demo.py',
		});
		expect(reg.badge).toBe('Custom Code Import');
		expect(reg.tone).toBe('rose');
	});

	it('interpolates entity label into strategy_detail suggestions', () => {
		const list = buildContextualSuggestions({
			route: '/lab/strategy/S00719',
			page_kind: 'strategy_detail',
			entity: { type: 'strategy', id: 'S00719', label: 'BTC MeanRev' },
		});
		expect(list[0]).toContain('BTC MeanRev');
	});
});

describe('assistantUI store', () => {
	beforeEach(() => {
		if (typeof window !== 'undefined' && window.localStorage) {
			window.localStorage.clear();
		}
		setAssistantWidth(DEFAULT_ASSISTANT_WIDTH);
	});

	it('bumps prefillKey without sendKey when autoSend is false', () => {
		const before = get(assistantUI);
		openAssistant('Check S00719 gates', false);
		const after = get(assistantUI);
		expect(after.open).toBe(true);
		expect(after.prefill).toBe('Check S00719 gates');
		expect(after.prefillKey).toBe(before.prefillKey + 1);
		expect(after.sendKey).toBe(before.sendKey);
	});

	it('clamps and toggles panel width', () => {
		setAssistantWidth(100);
		expect(get(assistantUI).width).toBe(MIN_ASSISTANT_WIDTH);
		setAssistantWidth(9999);
		expect(get(assistantUI).width).toBe(MAX_ASSISTANT_WIDTH);

		setAssistantWidth(DEFAULT_ASSISTANT_WIDTH);
		toggleAssistantWide();
		expect(get(assistantUI).width).toBe(WIDE_ASSISTANT_WIDTH);
		toggleAssistantWide();
		expect(get(assistantUI).width).toBe(DEFAULT_ASSISTANT_WIDTH);
	});
});
