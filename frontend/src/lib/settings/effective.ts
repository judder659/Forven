// RISK-BOUND-1: the backend reports (GET /api/settings -> risk_effective) every
// saved risk value the enforcement path replaces, e.g. caps locked on mainnet.
// Fields show the value in force next to the saved one.

export interface EffectiveRiskValue {
  effective: unknown;
  reason: string;
  sharedSlots?: boolean;
}

export interface EffectiveRiskReport {
  on_mainnet: boolean | null;
  leverage_cap: number | null;
  master_wallet_uses_slots?: boolean;
  locked: Record<string, EffectiveRiskValue>;
}

export function effectiveRiskReport(settings: unknown): EffectiveRiskReport | null {
  const report = (settings as { risk_effective?: unknown } | null)?.risk_effective;
  if (!report || typeof report !== 'object') return null;
  return report as EffectiveRiskReport;
}

// An explicit null means the active wallet network is unconfirmed. Only
// older responses without a network report may use the saved preference.
export function effectiveMainnet(settings: { hyperliquid_testnet?: unknown }): boolean | null | undefined {
  const mainnet = effectiveRiskReport(settings)?.on_mainnet;
  if (mainnet === null || typeof mainnet === 'boolean') return mainnet;
  const testnet = settings?.hyperliquid_testnet;
  return typeof testnet === 'boolean' ? !testnet : undefined;
}

export function effectiveValueFor(settings: unknown, backendPath: string): EffectiveRiskValue | null {
  const report = effectiveRiskReport(settings);
  const lock = report?.locked?.[backendPath];
  if (backendPath === 'max_concurrent_positions' && report?.master_wallet_uses_slots === true) {
    const fallback = typeof lock?.effective === 'number'
      ? `Outside netting the limit is ${lock.effective} positions.`
      : 'The saved position count applies outside netting.';
    return {
      effective: 'shared slots',
      sharedSlots: true,
      reason: `The main wallet checks open trades against slot capacity and portfolio limits. ${fallback}`,
    };
  }
  return lock ?? null;
}

export function formatEffective(value: unknown): string {
  if (typeof value === 'boolean') return value ? 'On' : 'Off';
  if (typeof value === 'number') return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(4)));
  return String(value ?? '—');
}
