import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import { get } from 'svelte/store';
import PipelineStanceBlock from '../lib/components/settings/blocks/PipelineStanceBlock.svelte';
import {
  clearDirty, dirtyFields, groupDirtyByBackendSection, markField, originalValues, pendingValues,
} from '../lib/settings/dirty';
import { seedOriginals } from '../lib/settings/values';

const percentPaths = [
  'quick_screen.max_drawdown_pct', 'gauntlet.max_drawdown_pct', 'gauntlet.mc_max_dd_p95',
  'paper_trading.max_drawdown_pct', 'live_graduated.decay_kill_switch_pct',
  'paper_pool.retire_max_drawdown_pct', 'robustness_thresholds.wfa_fold_pass_rate_min',
  'robustness_thresholds.param_jitter_pass_rate_min',
];
const presetId = 'pipeline.pipeline_preset';
const tradeId = 'pipeline.quick_screen.min_trades';
let target: HTMLElement;
let instance: ReturnType<typeof mount> | undefined;

beforeEach(() => {
  clearDirty();
  originalValues.set({});
  target = document.createElement('div');
  document.body.appendChild(target);
});

afterEach(async () => {
  if (instance) await unmount(instance);
  instance = undefined;
  target.remove();
});

function pendingPayload(): Record<string, unknown> {
  return groupDirtyByBackendSection(get(pendingValues)).pipeline;
}

describe('pipeline settings', () => {
  it.each([0.25, 1, 25, 99.99])('writes %s percent as a fraction without changing the display', (value) => {
    for (const path of percentPaths) markField('pipeline.' + path, value);
    const patch = pendingPayload();
    for (const path of percentPaths) {
      const [section, field] = path.split('.');
      expect((patch[section] as Record<string, number>)[field], path).toBeCloseTo(value / 100);
      expect(get(pendingValues)['pipeline.' + path]).toBe(value);
    }
  });

  it('keeps percentages stored as points and unitless safety floors unchanged', () => {
    markField('pipeline.quick_screen.min_total_return_pct', 1);
    markField('pipeline.safety_floors.live_max_drawdown_pct', 0.15);
    expect(pendingPayload()).toEqual({
      quick_screen: { min_total_return_pct: 1 },
      safety_floors: { live_max_drawdown_pct: 0.15 },
    });
  });

  it('warns about an undersized saved jitter cap without increasing the operator budget', async () => {
    const settings = { robustness_thresholds: { param_jitter_max_iterations: 8 } };
    seedOriginals(settings);
    instance = mount(PipelineStanceBlock, { target, props: { settings } });
    await tick();
    const alert = target.querySelector('[role=status]')!;
    expect(alert.textContent).toContain('Max reruns');
    expect(alert.textContent).toContain('10');
    expect(get(dirtyFields).size).toBe(0);
    markField('pipeline.robustness_thresholds.param_jitter_max_iterations', 10);
    await tick();
    expect(target.querySelector('[role=status]')).toBeNull();
    expect(pendingPayload()).toEqual({ robustness_thresholds: { param_jitter_max_iterations: 10 } });
  });

  it('calls out ambiguous legacy ceilings without editing them', async () => {
    const settings = {
      live_graduated: { decay_kill_switch_pct: 100 }, quick_screen: { max_drawdown_pct: 100 },
      robustness_thresholds: { param_jitter_pass_rate_min: 100 },
    };
    seedOriginals(settings);
    instance = mount(PipelineStanceBlock, { target, props: { settings } });
    await tick();
    const alert = target.querySelector('[role=status]')!;
    expect(alert.textContent).toContain('quick-screen drawdown, live decay');
    expect(alert.textContent).not.toContain('jitter');
    expect(get(dirtyFields).size).toBe(0);
    markField('pipeline.live_graduated.decay_kill_switch_pct', 1);
    markField('pipeline.quick_screen.max_drawdown_pct', 20);
    await tick();
    expect(target.querySelector('[role=status]')).toBeNull();
  });

  it('remembers the last saved stance after clearing edits and recognizes a return to the original value', async () => {
    const settings = {
      pipeline_preset: 'default', quick_screen: { min_trades: 20 },
      pipeline_presets: {
        strict: { quick_screen: { min_trades: 30 } },
        default: { quick_screen: { min_trades: 20 } },
      },
    };
    seedOriginals(settings);
    instance = mount(PipelineStanceBlock, { target, props: { settings } });
    await tick();
    const picker = target.querySelector('select')!;
    picker.value = 'strict';
    picker.dispatchEvent(new Event('change', { bubbles: true }));
    await tick();
    expect(get(pendingValues)[tradeId]).toBe(30);
    markField(tradeId, 20);
    await tick();
    expect(get(dirtyFields).has(tradeId)).toBe(false);
    expect(get(pendingValues)[presetId]).toBe('custom');
    expect(picker.value).toBe('custom');
    originalValues.update((previous) => ({ ...previous, [presetId]: 'strict', [tradeId]: 30 }));
    clearDirty();
    await tick();
    expect(picker.value).toBe('strict');
  });
});
