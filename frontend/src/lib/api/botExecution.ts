import {
	botClearFields,
	getBot, getBotLiveGate, goLiveBot, goPaperBot, startBot,
	type BotConfig, type BotConfigUpdate, type BotLiveGate, type BotFlattenResult,
} from './bot_factory';
import { getForvenDashboard, getForvenRisk, getSettings } from './forven';
import { listWallets, type WalletsSnapshot } from './wallets';
import { accountPolicy } from '$lib/utils/tradingDesk/gates';
import { liveNetwork } from '$lib/utils/liveDashboard';
import { readPositionCap } from '$lib/stores/operatorReview';

/** Diff the two editor snapshots, never a normalized form against a database row.
 * Resaving a legacy default must not create a new version or invalidate a replay. */
export function botEdits(before: Record<string, unknown>, after: Record<string, unknown>): BotConfigUpdate {
	const patch: BotConfigUpdate = {};
	for (const [key, value] of Object.entries(after)) {
		if (JSON.stringify(value) === JSON.stringify(before[key])) continue;
		if (value == null) {
			const clear = botClearFields.find(field => field === key);
			if (!clear) throw new Error('Fill in all required settings before saving.');
			(patch.clear_fields ??= []).push(clear);
		} else {
			Object.assign(patch, { [key]: value });
		}
	}
	return patch;
}

/** A config write may share a timestamp with an earlier write. Compare the
 * saved inputs too, excluding counters, balances and other volatile telemetry.
 * The paper roster intentionally omits private prompts and most settings. */
export function savedBotIdentity(bot: BotConfig, roster = false): string {
	const common = [bot.id, bot.name, bot.updated_at, bot.execution_mode, bot.live_wallet, bot.bot_type,
		bot.model, bot.run_id, bot.pid, bot.runtime_status, bot.status, bot.decision_cadence, bot.timeframe,
		bot.cooldown_seconds, bot.capital_allocation, bot.max_position_pct, bot.max_concurrent_positions,
		bot.max_llm_calls_per_day, bot.max_llm_cost_per_day, bot.asset_mode, bot.locked_pairs, bot.reasoning_verbosity];
	if (roster) return JSON.stringify(common);
	return JSON.stringify([common, bot.stop_loss_pct, bot.take_profit_pct, bot.max_drawdown_pct, bot.max_consecutive_errors,
		bot.rule_params, bot.strategy, bot.soul, bot.context, bot.guardrails, bot.session_hours, bot.data_sources,
		bot.taker_fee_bps, bot.slippage_bps, bot.funding_rate_bps_per_day]);
}

export function requirePaper(bot: BotConfig, id: string): BotConfig {
	if (!id || bot?.id !== id || bot.execution_mode !== 'paper') {
		throw new Error('Paper mode could not be verified. Refresh Bot Factory before editing this bot.');
	}
	return bot;
}

export async function disarmBot(id: string): Promise<BotConfig> {
	requirePaper(await goPaperBot(id), id);
	return requirePaper(await getBot(id), id);
}

export function armingBlock(bot: BotConfig): string | null {
	if (bot.bot_type !== 'ai') return 'Only AI traders can be armed. This bot runs on paper.';
	if (bot.execution_mode !== 'paper' || bot.pid || bot.run_id
		|| !['stopped', 'error'].includes(bot.runtime_status || bot.status)) {
		return 'Stop this bot and verify paper mode before arming.';
	}
	if (typeof bot.stop_loss_pct !== 'number' || !(bot.stop_loss_pct > 0 && bot.stop_loss_pct < 100)) {
		return 'Save a stop-loss above 0% and below 100% in the editor. Replay the saved settings before arming.';
	}
	return null;
}

export function gatePassed(gate: BotLiveGate | null, id: string): boolean {
	return gate?.bot_id === id && gate.passed === true && Array.isArray(gate.checks)
		&& gate.checks.length > 0 && gate.checks.every(check => check?.ok === true);
}

export function walletRoute(snapshot: WalletsSnapshot | null, label: string): string | null {
	if (!snapshot) return null;
	if (label) return snapshot.registered.find(w => w.label === label)?.address || null;
	if (!snapshot.master_wallet) return null;
	return JSON.stringify([snapshot.master_wallet, snapshot.books.enabled, snapshot.books.long_only,
		snapshot.book_wallets.map(w => [w.label, w.address])]);
}

interface Review {
	bot: BotConfig;
	network: ReturnType<typeof liveNetwork>;
	account: string | null | undefined;
	route: string | null;
	wallet: string;
	cap: string;
	phrase: string;
}

/** The server still owns the gate. Bind the operator's review to the bot and
 * destination on screen and recheck both immediately before sending the POST. */
export async function armReviewedBot(review: Review, stillCurrent: () => boolean): Promise<BotConfig> {
	const { bot, network, account, route, wallet, cap, phrase } = review;
	const amount = readPositionCap(cap);
	if (armingBlock(bot) || !network || !route || phrase !== 'GO LIVE' || amount === undefined || !stillCurrent()) {
		throw new Error('Review the saved bot, network, wallet, ceiling and confirmation.');
	}
	const [fresh, dashboard, risk, gate, wallets, settings] = await Promise.all([
		getBot(bot.id), getForvenDashboard(), getForvenRisk(), getBotLiveGate(bot.id), listWallets(true),
		network === 'mainnet' ? getSettings() : Promise.resolve(null),
	]);
	if (savedBotIdentity(fresh) !== savedBotIdentity(bot) || armingBlock(fresh)
		|| liveNetwork(dashboard) !== network || dashboard.account?.account_scope !== account
		|| walletRoute(wallets, wallet) !== route || (network === 'mainnet' && settings?.mainnet_armed !== true)
		|| !gatePassed(gate, bot.id) || accountPolicy(dashboard, risk) !== true || !stillCurrent()) {
		throw new Error('Account or bot checks changed. Refresh the bot and review its settings again.');
	}
	const result = await goLiveBot(bot.id, phrase, amount, wallet || null);
	if (result.id !== bot.id || result.execution_mode !== 'live' || (result.live_wallet ?? '') !== wallet) {
		throw new Error('Arming could not be verified. Refresh the bot and check its mode before retrying.');
	}
	return result;
}

/** A paper Start click must never silently start an armed bot after a refresh. */
export async function startReviewedBot(
	bot: BotConfig,
	current: () => boolean,
	liveReview?: 'paper-roster' | { network: ReturnType<typeof liveNetwork>; account: string | null | undefined },
): Promise<void> {
	const roster = liveReview === 'paper-roster';
	const fresh = await getBot(bot.id);
	if (savedBotIdentity(fresh, roster) !== savedBotIdentity(bot, roster) || !current()) {
		throw new Error('The saved bot changed. Review its mode before starting.');
	}
	if (fresh.execution_mode !== 'paper') {
		if (fresh.execution_mode !== 'live' || roster || !liveReview?.network || fresh.bot_type !== 'ai') {
			throw new Error('Review the exchange network and execution mode before starting this bot.');
		}
		const [dashboard, risk, settings] = await Promise.all([
			getForvenDashboard(), getForvenRisk(),
			liveReview.network === 'mainnet' ? getSettings() : Promise.resolve(null),
		]);
		if (liveNetwork(dashboard) !== liveReview.network || dashboard.account?.account_scope !== liveReview.account
			|| (liveReview.network === 'mainnet' && settings?.mainnet_armed !== true)
			|| accountPolicy(dashboard, risk) !== true || !current()) {
			throw new Error('Account checks are incomplete or changed. Check Risk before starting.');
		}
	}
	await startBot(fresh.id);
}

/** A stopped process is not evidence of a confirmed close. */
export function stopReceipt(
	result: { status: string; flattened?: BotFlattenResult[] }, live: boolean,
): { message: string; tone: 'success' | 'warning' | 'error' } {
	if (result?.status !== 'stopped') {
		return { message: 'Stop not confirmed. Check this bot and its open positions.', tone: 'error' };
	}
	if (live && !Array.isArray(result.flattened)) {
		return { message: 'Bot stopped. Position status unavailable. Check Positions before retrying.', tone: 'warning' };
	}
	const rows = result.flattened ?? [];
	const closed = rows.filter(f => f?.state === 'closed').length;
	const pending = rows.filter(f => f?.state === 'pending').length;
	const failed = rows.length - closed - pending;
	if (failed || pending) {
		return {
			message: `Bot stopped. ${closed} closed, ${pending} awaiting exchange confirmation, ${failed} failed or unverified. Check Positions before retrying.`,
			tone: failed ? 'error' : 'warning',
		};
	}
	return { message: closed ? `Bot stopped. ${closed} live position(s) closed.` : 'Bot stopped', tone: 'success' };
}
