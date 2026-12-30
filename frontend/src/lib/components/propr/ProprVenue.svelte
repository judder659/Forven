<script lang="ts">
	import { cancelProprOrder, closeProprPosition, type ProprOverview } from '$lib/api/propr';
	import ConfirmDialog, { type ConfirmDialogSpec } from '$lib/components/ConfirmDialog.svelte';

	export let overview: ProprOverview;
	export let stale: boolean;
	export let refresh: () => void;
	export let retry: () => void;

	type Section = 'positions' | 'orders' | 'trades';
	type Raw = Record<string, unknown>;
	type Cell = { value: string; tone?: string };
	type Action = { snapshot?: string } & (
		| { kind: 'close'; asset: string; side: 'long' | 'short'; quantity: number; positionId: string }
		| { kind: 'cancel'; asset: string; orderId: string; type: string; side: string; status: string;
			quantity: string; price: string; filled: string; reduceOnly: boolean });
	type Item = { cells: Cell[]; action?: Action | null };
	type Review = { snapshot: ProprOverview; account: string; action: Action; spec: ConfirmDialogSpec };

	const sections = [
		{ key: 'positions', title: 'Positions', empty: 'No open positions.',
			labels: ['Asset', 'Side', 'Size', 'Entry', 'Mark', 'Liquidation', 'Unrealized P&L'] },
		{ key: 'orders', title: 'Open orders', empty: 'No open orders in the latest venue results.',
			labels: ['Asset', 'Type', 'Side', 'Quantity', 'Price / trigger', 'Status'] },
		{ key: 'trades', title: 'Recent trades', empty: 'No trades reported by Propr yet.',
			labels: ['Asset', 'Time (UTC)', 'Type', 'Side', 'Quantity', 'Price', 'Fee', 'Realized P&L'] },
	] as const;
	const missing = '—';
	const decimals = new Intl.NumberFormat('en-US', { maximumSignificantDigits: 17 });
	const dollars = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
	const dateTime = new Intl.DateTimeFormat('en-GB', {
		timeZone: 'UTC', month: 'short', day: 'numeric', year: 'numeric',
		hour: '2-digit', minute: '2-digit', second: '2-digit',
	});
	let review: Review | null = null;
	let busy = false;
	let submitted: ProprOverview | null = null;
	let notice = '';
	let warning = false;
	let shown = 12;

	function text(row: Raw, ...keys: string[]): string {
		for (const key of keys) {
			const value = row[key];
			if (typeof value === 'string' && value.trim()) return value.trim();
			if (typeof value === 'number' && Number.isFinite(value)) return String(value);
		}
		return '';
	}

	function amount(row: Raw, ...keys: string[]): number | null {
		for (const key of keys) {
			const raw = text(row, key);
			if (!/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(raw)) continue;
			const n = Number(raw);
			if (Number.isFinite(n)) return n;
		}
		return null;
	}

	const quantity = (value: number | null) => value === null ? missing : decimals.format(value);
	const money = (value: number | null) => value === null ? missing
		: `${value < 0 ? '−' : ''}$${(Math.abs(value) < 0.01 && value !== 0 ? decimals : dollars).format(Math.abs(value))}`;
	const pnl = (n: number | null): Cell => ({
		value: money(n), tone: n === null || !n ? '' : n > 0 ? 'text-emerald-500' : 'text-red-400',
	});
	const cell = (value: string): Cell => ({ value: value || missing });

	function when(row: Raw): string {
		const raw = text(row, 'executedAt', 'executed_at', 'createdAt', 'created_at', 'timestamp');
		const ms = /^\d{10}$/.test(raw) ? Number(raw) * 1000 : /^\d{13}$/.test(raw) ? Number(raw) : Date.parse(raw);
		return Number.isFinite(ms) ? dateTime.format(ms) : missing;
	}

	function position(row: Raw, asset: string): Item {
		const size = amount(row, 'quantity', 'size', 'szi');
		// Match the venue adapter's position_side, including its signed-size
		// fallback. The same side and absolute size drive display and review.
		const raw = text(row, 'positionSide', 'side').toLowerCase();
		const side = raw === 'short' || raw === 'long' ? raw : !size ? null : size < 0 ? 'short' : 'long';
		const absolute = size === null ? null : Math.abs(size);
		return {
			cells: [
				cell(asset), cell(side === 'short' ? 'Short' : side === 'long' ? 'Long' : missing),
				cell(quantity(absolute)), cell(quantity(amount(row, 'entryPrice', 'entry_price'))),
				cell(quantity(amount(row, 'markPrice', 'mark_price'))),
				cell(quantity(amount(row, 'liquidationPrice', 'liquidation_price'))),
				pnl(amount(row, 'unrealizedPnl', 'unrealized_pnl')),
			],
			action: side && absolute && /^\w[\w.:/-]*$/.test(asset) && !/^(0|null|undefined)$/i.test(asset)
				? { kind: 'close', asset, side, quantity: absolute, positionId: text(row, 'positionId', 'position_id', 'id'),
					snapshot: text(row, 'review_snapshot') || undefined }
				: null,
		};
	}

	function order(row: Raw, asset: string): Item | null {
		const status = text(row, 'status').toLowerCase().replace(/[\s-]/g, '_');
		if (['filled', 'cancelled', 'canceled', 'rejected', 'expired', 'closed', 'failed'].includes(status)) return null;
		const label = status === 'partially_filled' || status === 'partiallyfilled' ? 'Partially filled'
			: status === 'open' || status === 'new' ? 'Open' : status === 'pending' ? 'Pending' : 'Unverified';
		const rawId = row.orderId ?? row.order_id ?? row.id;
		const orderId = typeof rawId === 'string' || Number.isSafeInteger(rawId) ? String(rawId) : '';
		const type = text(row, 'type', 'orderType', 'order_type').replaceAll('_', ' ');
		const side = text(row, 'side');
		const size = quantity(amount(row, 'quantity', 'size'));
		const price = amount(row, 'price');
		const trigger = amount(row, 'triggerPrice', 'trigger_price');
		const priceLabel = [price !== null && quantity(price), trigger !== null && `Trigger ${quantity(trigger)}`]
			.filter(Boolean).join(' · ') || missing;
		const reduceOnly = ['true', '1'].includes(String(row.reduceOnly ?? row.reduce_only).toLowerCase());
		return {
			cells: [cell(asset), cell(type), cell(side), cell(size), cell(priceLabel), cell(label)],
			action: label !== 'Unverified' && /^[\w-][\w.:-]*$/.test(orderId) && !/^(0|null|undefined)$/i.test(orderId)
				? { kind: 'cancel', asset, orderId, type, side, status: label, quantity: size, price: priceLabel,
					filled: text(row, 'cumulativeQuantity', 'filled_size'), reduceOnly,
					snapshot: text(row, 'review_snapshot') || undefined }
				: null,
		};
	}

	function read(snapshot: ProprOverview, key: Section): Item[] | null {
		const rows = snapshot[key];
		if (!Array.isArray(rows) || snapshot.errors?.[key]) return null;
		const items: Item[] = [];
		for (const row of rows) {
			if (!row || typeof row !== 'object' || Array.isArray(row)) return null;
			const asset = text(row, 'asset', 'coin', 'base');
			if (key === 'positions') items.push(position(row, asset));
			else if (key === 'orders') {
				const active = order(row, asset);
				if (active) items.push(active);
			} else {
				items.push({ cells: [
					cell(asset), cell(when(row)), cell(text(row, 'type')), cell(text(row, 'side')),
					cell(quantity(amount(row, 'quantity', 'size'))), cell(quantity(amount(row, 'price'))),
					cell(quantity(amount(row, 'fee'))), pnl(amount(row, 'realizedPnl', 'realized_pnl')),
				] });
			}
		}
		return items;
	}

	function account(snapshot: ProprOverview): string | null {
		const s = snapshot.status;
		// The opt-in to open new positions is independent of the exit lane.
		if (s?.enabled !== true || s.closes_allowed !== true || s.account_error || s.connection_error
			|| snapshot.errors?.status || s.connected === false || s.api_key_configured === false
			|| typeof s.account_id !== 'string' || !s.account_id.trim()) return null;
		if (typeof s.credential_revision !== 'string') return null;
		const revision = s.credential_revision;
		return JSON.stringify([s.account_id, s.attempt_id, s.account_type, s.user_id, s.base_url, revision]);
	}

	function current(pending: Review, snapshot: ProprOverview, outdated: boolean): boolean {
		if (outdated || snapshot !== pending.snapshot || account(snapshot) !== pending.account) return false;
		const rows = read(snapshot, pending.action.kind === 'close' ? 'positions' : 'orders');
		return !!rows?.some((row) => JSON.stringify(row.action) === JSON.stringify(pending.action));
	}

	$: groups = sections.map((section) => ({ ...section, items: read(overview, section.key) }));
	$: allowed = account(overview);
	$: locked = stale || !allowed || busy || submitted === overview;
	$: if (review && !busy && !current(review, overview, stale)) dismissExpiredReview();

	function dismissExpiredReview(): void {
		review = null;
		warning = true;
		notice = 'The venue snapshot changed. Check the latest details and confirm again.';
	}

	function ask(action: Action): void {
		if (locked || review || !allowed) return;
		const s = overview.status;
		const rows: [string, string][] = [
			['Propr account', `${s.account_type || 'Type unverified'} · …${s.account_id!.slice(-4)}`],
			['Asset', action.asset || missing],
		];
		let spec: ConfirmDialogSpec;
		if (action.kind === 'close') {
			rows.push(['Position', action.side], ['Size to close', quantity(action.quantity)]);
			spec = {
				title: `Close ${action.asset} ${action.side}?`, cta: 'Confirm close', danger: true, rows,
				warn: 'This submits a reduce-only order for the displayed size. Check the fill and any remaining exposure at Propr.',
			};
		} else {
			rows.push(['Order ID', action.orderId], ['Status', action.status], ['Type', action.type || missing],
				['Side', action.side || missing], ['Quantity', action.quantity], ['Price / trigger', action.price]);
			spec = {
				title: 'Cancel this order?', cta: 'Confirm cancellation', danger: true, rows,
				warn: `${action.reduceOnly ? 'This is a reduce-only order. ' : ''}Cancellation can remove stop-loss or take-profit protection. Review the position and remaining orders at Propr.`,
			};
		}
		notice = '';
		review = { action, snapshot: overview, account: allowed, spec };
	}

	async function confirm(): Promise<void> {
		const pending = review;
		if (!pending || busy || submitted === overview) return;
		if (!current(pending, overview, stale)) return dismissExpiredReview();
		busy = true;
		const action = pending.action;
		const { account_id, credential_revision, attempt_id } = pending.snapshot.status;
		const reviewed = { account_id: account_id!, credential_revision: credential_revision!, attempt_id: attempt_id ?? null,
			...(action.snapshot ? { snapshot: action.snapshot } : {}) };
		const uncertain = 'The venue outcome is unconfirmed. Check positions and orders at Propr before trying again.';
		warning = true;
		try {
			if (action.kind === 'close') {
				const response = await closeProprPosition(action.asset, action.side, action.quantity, reviewed);
				const result = response?.result;
				const filled = result && amount(result, 'filled_size');
				const price = result && amount(result, 'exit_price');
				if (response?.ok && result && !result.error && filled && filled > 0 && filled <= action.quantity
					&& price && price > 0
					&& (!result.account_id || result.account_id === pending.snapshot.status.account_id)) {
					warning = filled < action.quantity;
					notice = `${warning ? 'Partial fill' : 'Fill reported'} · ${quantity(filled)} of ${quantity(action.quantity)} ${action.asset} at ${money(price)}. Check the refreshed position.`;
				}
			} else {
				const response = await cancelProprOrder(action.orderId, reviewed);
				const result = response?.result;
				if (response?.ok && result && !result.error && (!result.order_id || result.order_id === action.orderId)) {
					if (result.already_filled_or_cancelled === true) {
						notice = 'Propr reports that this order was already filled or cancelled. Check the latest fills and remaining protection.';
					} else if (result.cancelled === true) {
						warning = false;
						notice = 'Cancellation confirmed. Check the remaining protective orders.';
					}
				}
			}
		} catch (error) {
			// A lost response is ambiguous. Do not echo the upstream error or replay an order.
			notice = (error as { status?: number })?.status === 409
				? 'The account or order changed, or a mirror run is in progress. Review the refreshed position and orders.'
				: uncertain;
		} finally {
			if (!notice) notice = uncertain;
			review = null;
			busy = false;
			submitted = overview;
		}
		if (account(overview) !== pending.account) {
			warning = true;
			notice = 'The account changed. Verify the earlier action directly at Propr.';
		}
		try {
			await refresh();
		} catch {
			warning = true;
			notice += ' The venue did not refresh. Retry the snapshot before acting.';
		}
	}
</script>

<div class="venue grid min-w-0 gap-4 text-[13px] text-sc-ink2 [overflow-wrap:anywhere]">
	{#if notice}
		<div role={warning ? 'alert' : 'status'} class="rounded-md border border-sc-line2 bg-sc-panel px-3 py-2">
			{notice}
		</div>
	{/if}
	{#if stale || !allowed || submitted === overview}
		<div class="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2">
			<span class="min-w-0 flex-1 basis-52">
				{#if stale}
					This venue snapshot is out of date. Refresh before acting or check Propr directly.
				{:else if !allowed}
					Exit access could not be verified. Check the account connection or manage open positions directly at Propr.
				{:else}
					Refresh the venue snapshot before sending another request.
				{/if}
			</span>
			<button type="button" class="terminal-button" disabled={busy} on:click={() => retry()}>Refresh venue</button>
		</div>
	{/if}
	{#each groups as group (group.key)}
		{@const items = group.items}
		{@const actions = group.key !== 'trades'}
		<section class="terminal-card min-w-0" aria-labelledby={`venue-${group.key}`}>
			<header class="flex flex-wrap items-center gap-2 border-b border-sc-line px-4 py-3">
				<h2 class="text-sm font-semibold text-sc-ink" id={`venue-${group.key}`}>{group.title}</h2>
				{#if items}
					<span class="rounded border border-sc-line2 bg-sc-panel2 px-1.5 text-xs tabular-nums">{items.length}</span>
				{/if}
				{#if group.key === 'orders' && items?.length}
					<span class="text-xs text-sc-ink3">Latest order window</span>
				{/if}
			</header>
			{#if !items}
				<div role="alert" class="flex flex-wrap items-center justify-between gap-2 p-4">
					<span>{group.title} unavailable. Check the connection and retry.</span>
					<button type="button" class="terminal-button" disabled={busy} on:click={() => retry()}>Retry {group.title.toLowerCase()}</button>
				</div>
			{:else if !items.length}
				<p class="px-4 py-5 text-sc-ink3">{group.empty}</p>
			{:else}
				<table class="w-full text-left text-xs tabular-nums" aria-label={group.title}>
					<thead class="text-sc-ink3">
						<tr>
							{#each group.labels as label}<th scope="col">{label}</th>{/each}
							{#if actions}<th scope="col">Action</th>{/if}
						</tr>
					</thead>
					<tbody>
						{#each (actions ? items : items.slice(0, shown)) as item}
							<tr class="border-t border-sc-line first:border-0">
								{#each item.cells as field, index}
									<td class={field.tone || (index === 0 ? 'font-semibold text-sc-ink' : '')} data-label={group.labels[index]}>{field.value}</td>
								{/each}
								{#if actions}
									<td class="action">
										{#if item.action}
											<button class="terminal-button" type="button" disabled={locked || !!review}
												on:click={() => item.action && ask(item.action)}>
												{item.action.kind === 'close' ? 'Close position' : 'Cancel order'}
											</button>
										{:else}
											<span class="text-sc-ink3">Incomplete details. Check Propr.</span>
										{/if}
									</td>
								{/if}
							</tr>
						{/each}
					</tbody>
				</table>
				{#if !actions && items.length > 12}
					<div class="flex flex-wrap items-center justify-between gap-2 border-t border-sc-line px-4 py-2">
						<span class="text-xs text-sc-ink3">{Math.min(shown, items.length)} of {items.length} recent trades</span>
						<button class="terminal-button" type="button" on:click={() => (shown = shown >= items.length ? 12 : shown + 12)}>
							{shown >= items.length ? 'Show fewer' : 'Show more'}
						</button>
					</div>
				{/if}
			{/if}
		</section>
	{/each}
</div>

{#if review}
	<ConfirmDialog spec={review.spec} {busy} on:cancel={() => { if (!busy) review = null; }} on:confirm={confirm} />
{/if}

<style>
	.venue { container-type: inline-size; }
	th, td { padding: 0.65rem 0.5rem; vertical-align: middle; }
	th { font-weight: 500; }
	:is(th, td):first-child { padding-left: 1rem; }
	:is(th, td):last-child { padding-right: 1rem; }
	:is(th, td):nth-child(n+3) { text-align: right; }
	.action { width: 1%; }
	.action button { white-space: nowrap; }

	/* Respond to the width left by the app sidebar, including compact desktops. */
	@container (max-width: 51rem) {
		table, tbody { display: block; }
		thead { position: absolute; clip-path: inset(50%); width: 1px; height: 1px; overflow: hidden; }
		tbody tr {
			display: grid;
			grid-template-columns: repeat(2, minmax(0, 1fr));
			gap: 0.65rem 0.85rem;
			padding: 0.85rem 1rem;
		}
		tbody tr td:nth-child(n) { padding: 0; text-align: left; min-width: 0; }
		td[data-label]::before {
			content: attr(data-label);
			display: block;
			margin-bottom: 0.125rem;
			color: var(--text-secondary);
			font-size: 0.6875rem;
			font-weight: normal;
		}
		.action { width: auto; grid-column: 1 / -1; }
		.action button { width: 100%; min-height: 2.5rem; }
	}
</style>
