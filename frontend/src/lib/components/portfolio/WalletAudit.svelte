<script lang="ts">
	import { checkStatement, getStatementExample, portfolioError, type StatementReport } from '$lib/api/portfolio';
	import { label, stamp, usd } from './display';

	let file: File | null = null;
	let report: StatementReport | null = null;
	let error = '';
	let busy = false;
	const button = 'min-h-10 rounded border border-sc-line2 px-3 font-medium text-sc-ink hover:bg-sc-hover disabled:opacity-50';
	async function check(example: boolean) {
		if (busy || (!file && !example)) return;
		busy = true;
		report = null;
		error = '';
		try {
			if (!example && file && file.size > 12_000_000) throw new SyntaxError();
			const statement = example ? await getStatementExample() : JSON.parse(await file!.text());
			if (statement?.schema_version !== 1 || !Array.isArray(statement.opening) || !Array.isArray(statement.closing)
				|| !Array.isArray(statement.events) || !['simulation','mainnet','testnet'].includes(statement.network))
				throw new SyntaxError();
			report = await checkStatement(statement);
		} catch (cause) {
			error = cause instanceof SyntaxError ? 'Choose a version 1 wallet statement JSON file up to 12 MB.' : portfolioError(cause);
		} finally { busy = false; }
	}
	async function download() {
		try {
			const input = await getStatementExample();
			const url = URL.createObjectURL(new Blob([JSON.stringify(input, null, 2)], {type: 'application/json'}));
			const anchor = document.createElement('a');
			anchor.href = url;
			anchor.download = 'forven-synthetic-wallets.json';
			anchor.click();
			setTimeout(() => URL.revokeObjectURL(url), 1000);
		} catch (cause) { error = portfolioError(cause); }
	}
</script>

<details class="min-w-0 rounded border border-sc-line bg-sc-panel2 px-3 py-2" data-testid="wallet-audit">
	<summary class="cursor-pointer py-2 text-[13px] font-semibold text-sc-accent">Compare an independent wallet statement</summary>
	<div class="grid min-w-0 gap-3 py-2 leading-5 [overflow-wrap:anywhere]">
		<p>Use opening and closing marked equity, disjoint unrealized P&amp;L and carry, and signed cash events. Use the wallet aliases on the trade rows for a scoped comparison. Keep addresses, keys and credentials out of the file.</p>
		<p>The connected backend checks the supplied interval without saving the statement or updating trade evidence. The rolling audit above stays separate.</p>
		<div class="flex flex-wrap items-center gap-2">
			<button class={button} disabled={busy} on:click={() => check(true)}>Check example</button>
			<button class={button} disabled={busy} on:click={download}>Download example JSON</button>
			<input aria-label="Wallet statement" type="file" class="max-w-full" accept=".json,application/json" disabled={busy}
				on:change={e => { file = e.currentTarget.files?.[0] ?? null; error = ''; report = null; }} />
			<button class={button} disabled={!file || busy} on:click={() => check(false)}>Check selected file</button>
		</div>
		{#if busy}<p role="status">Checking marks, transfers and wallet totals…</p>{/if}
		{#if error}<p role="alert">{error}</p>{/if}
		{#if report}
			<div class="border-t border-sc-line pt-3">
				<h4 role="status" class="font-semibold text-sc-ink">{label(report.network)} · {report.reconciled ? 'Statement balances' : report.reasons.map(label).join(' · ')}</h4>
				<p>{stamp(report.from_ms)} – {stamp(report.to_ms)} · {report.wallets} wallets · {report.events} unique events · Supplied tolerance {usd(report.precision_usd)}</p>
			</div>
			<dl class="grid grid-cols-2 gap-3 sm:grid-cols-4">
				{#each [['Wallet after flows', report.wallet_net_usd], ['Explained', report.explained_usd], ['Unexplained residual', report.residual_usd], ['External flows', report.components_usd.external]] as [key, amount]}
					<div><dt>{key}</dt><dd class="text-base tabular-nums text-sc-ink">{usd(amount)}</dd></div>
				{/each}
			</dl>
			<table class="w-full table-fixed text-right tabular-nums">
				<thead><tr><th class="text-left">Wallet</th><th>External</th><th>Internal</th><th>Net</th><th>Residual</th></tr></thead>
				<tbody>
					{#each report.by_wallet as row}
						<tr class="border-t border-sc-line">
							<th scope="row" class="py-2 text-left font-medium text-sc-ink">{row.wallet}</th>
							<td>{usd(row.external_usd)}</td><td>{usd(row.transfer_usd)}</td>
							<td>{usd(row.wallet_net_usd)}</td><td>{usd(row.residual_usd)}</td>
						</tr>
					{/each}
				</tbody>
			</table>
			<p>Reported flows and marks · Realized {usd(report.components_usd.realized)} · Fees {usd(report.components_usd.fees)} · Rebates {usd(report.components_usd.rebates)} · Funding {usd(report.components_usd.funding)} · Settlements {usd(report.components_usd.settlement)} · Adjustments {usd(report.components_usd.adjustment)} · Unrealized change {usd(report.unrealized_change_usd)} · Carry change {usd(report.carry_change_usd)}</p>
			{#if report.ledger}
				{@const ledger = report.ledger}
				<div>
					<h5 class="font-semibold text-sc-ink">Local closes in the statement window</h5>
					<p>{ledger.closes} matched closes · {ledger.verified} verified · Desk {usd(ledger.desk_usd)} · Verified subset {usd(ledger.verified_usd)} · {ledger.unattributed} missing wallet or network bindings.</p>
					<p>Marked wallet changes can include open positions. Matching cash totals alone cannot verify a trade.</p>
					<details>
						<summary class="cursor-pointer py-2 text-sc-accent">Inspect matched trades</summary>
						<div class="max-h-56 overflow-auto">
							{#each ledger.trades as trade}
								<p class="border-t border-sc-line py-1">{trade.trade_id} · {trade.strategy_id} · {trade.asset} · {label(trade.reason || trade.evidence)} · {usd(trade.net_usd)}</p>
							{:else}<p>No closed trades matched the supplied wallet aliases.</p>{/each}
						</div>
					</details>
				</div>
			{:else}
				<p>Synthetic arithmetic only. No local trade records were read for this check.</p>
			{/if}
		{/if}
	</div>
</details>
