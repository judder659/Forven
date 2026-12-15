import { afterEach, describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import { SETTINGS_MANIFEST } from '../lib/settings/manifest';
import { clearDirty, groupDirtyByBackendSection, markField, originalValues, pendingValues } from '../lib/settings/dirty';
import { seedOriginals } from '../lib/settings/values';

afterEach(() => {
  clearDirty();
  originalValues.set({});
});

describe('retired controls', () => {
  it('keeps legacy settings out of complete form payloads and preserves active fields', () => {
    const retired = ['rolling_backtest_days', 'allow_unsupported_backtest_risk_controls'];
    expect(SETTINGS_MANIFEST.filter((entry) => retired.includes(entry.backendPath))).toEqual([]);
    seedOriginals({ rolling_backtest_days: 91, allow_unsupported_backtest_risk_controls: true });
    for (const entry of SETTINGS_MANIFEST) {
      if (entry.backendSection === 'risk' || entry.backendSection === 'backtesting-defaults') {
        markField(entry.id, entry.default);
      }
    }
    markField('risk.regime_gate_block_long', 'TREND_DOWN');
    markField('backtesting-defaults.backtest_fee_bps', 6);
    expect(groupDirtyByBackendSection(get(pendingValues))).toEqual({
      risk: { regime_gate_block_long: 'TREND_DOWN' },
      'backtesting-defaults': { backtest_fee_bps: 6 },
    });
  });
});
