<script lang="ts">
	import type { PaperSummary, PaperSessionSummaryRow } from '$lib/api/dashboard';
	import { formatUsd } from '$lib/utils/liveDashboard';
	import { measuredNet, coverageNote } from '$lib/utils/netMeasurement';
	import { plural } from '$lib/utils/agentsHub/format';
	import AgentIcon from '../agents/AgentIcon.svelte';

	export let paper: PaperSummary | null;
	export let resumeManual: string | null;
	export let unavailable: boolean;
	let expanded = false;

	function sessionHref(session: PaperSessionSummaryRow) {
		const target = session.session_id || session.strategy_id;
		if (!target) return '/paper-trades';
		const params = new URLSearchParams({ select: target });
		if (session.session_id && session.strategy_id && session.session_id !== session.strategy_id) {
			params.set('deskStrategy', session.strategy_id);
		}
		return '/paper-trades?' + params;
	}

	$: active = !!paper?.totals.session_count;
	$: rows = (paper?.sessions ?? []).map(session => ({
		session,
		net: session.closed_count ? measuredNet({ ...session, net_pnl_usd: session.realized_pnl_usd }) : null,
	})).sort((a, b) => b.session.open_count - a.session.open_count || b.session.closed_count - a.session.closed_count);
	$: max = rows.reduce((value, row) => Math.max(value, Math.abs(row.net ?? 0)), 0);
</script>

<section data-testid="no-live">
	<div class="intro">
		<div class="text">
			<div class="label"><AgentIcon name="discoveries" size={17} />{active ? 'Paper trading' : 'Research workspace'}</div>
			<h2>{active ? 'Review your paper strategies' : resumeManual ? 'Resume your manual backtest' : unavailable ? 'Paper results unavailable' : !paper ? 'Checking paper trades…' : 'Start with a simulated backtest'}</h2>
			<p>{active ? 'Open a session to see the trades behind its results.' : resumeManual ? 'Return to your saved settings and review the last run.' : unavailable || !paper ? 'Your backtests and strategy library are still available.' : 'Test a built-in strategy on three months of hourly BTC data. The example works offline without an AI provider or exchange account.'}</p>
			<div class="actions">
				{#if active}<a class="primary" href="/paper-trades">Review paper trades →</a>{/if}
				<a class:primary={!active} class:secondary={active} href={resumeManual ?? '/backtest/new?example=1'}>
					{resumeManual ? 'Resume backtest →' : 'Try an example →'}
				</a>
				<a href="/lab/backtests">Backtest history</a>
			</div>
		</div>
		{#if rows.length}
			<div class="results" aria-label="Paper session results">
				<div class="row head"><strong>Open positions first</strong><span>Realized P&amp;L</span></div>
				{#each rows.slice(0, expanded ? rows.length : 4) as { session, net }}
					<a class="row session" href={sessionHref(session)}>
						<span>
							<strong>{session.strategy_name || session.strategy_id}</strong>
							<small>{session.symbol} · {session.timeframe} · {session.open_count} open · {plural(session.closed_count, 'close')}</small>
						</span>
						{#if net != null}
							<div class="bars" aria-hidden="true"><i class:loss={net < 0} style:width={(max ? Math.abs(net) / max * 50 : 0) + '%'}></i></div>
							<b class:gain={net > 0} class:loss={net < 0}>{formatUsd(net, true)}</b>
						{:else}
							<span class="unknown">{coverageNote(session) || (session.closed_count ? 'Unavailable' : 'No closes')}</span>
						{/if}
					</a>
				{/each}
				{#if rows.length > 4}
					<button type="button" aria-expanded={expanded} on:click={() => expanded = !expanded}>{expanded ? 'Show fewer' : 'View all ' + rows.length + ' sessions'}</button>
				{/if}
			</div>
		{:else}
			<nav aria-label="Research shortcuts">
				<a href="/data"><AgentIcon name="overview" />Explore market data<AgentIcon name="chevron" size={14} /></a>
				<a href="/strategy-creator"><AgentIcon name="plus" />Create a strategy<AgentIcon name="chevron" size={14} /></a>
				<a href="/lab"><AgentIcon name="tasks" />Open the Forge<AgentIcon name="chevron" size={14} /></a>
			</nav>
		{/if}
	</div>
</section>

<style>
	section { border: 1px solid #293952; border-radius: 14px; background: radial-gradient(ellipse at 8% 0, #142f50, transparent 68%), #101824; }
	.intro { display: grid; grid-template-columns: minmax(0,1fr) minmax(0,1fr); gap: clamp(18px,3vw,46px); padding: clamp(16px,2.3vw,32px); }
	.text { align-self: start; }
	.label, .actions, nav a, .row { display: flex; align-items: center; gap: 10px; }
	.label { color: #96c7ff; font-weight: 500; font-size: 13px; }
	h2 { color: #f3f7ff; font-size: clamp(20px,2.1vw,28px); line-height: 1.25; letter-spacing: -.025em; font-weight: 600; margin: 12px 0; }
	p { max-width: 55ch; font-size: 14px; line-height: 1.6; color: #b7c7db; }
	.actions { flex-wrap: wrap; margin-top: 20px; gap: 12px 16px; }
	a, button { font-size: 13px; font-weight: 500; color: #92c5ff; }
	a:hover, button:hover { color: #c6e1ff; }
	.primary, .secondary { padding: 9px 13px; border-radius: 8px; }
	.primary { background: #92c5ff; color: #07182c; font-weight: 600; }
	.primary:hover { color: #07182c; background: #badbff; }
	.secondary { border: 1px solid #345171; }
	nav { display: grid; align-content: center; gap: 8px; }
	nav a { padding: 13px; border-radius: 9px; border: 1px solid #293952; background: #0c1523; color: #deebfd; }
	nav a:hover { background: #17263b; }
	nav :global(svg:last-child) { margin-left: auto; }
	nav :global(svg) { color: #8dbfff; }
	.row { justify-content: space-between; font-size: 12px; padding: 9px 0; }
	.head { padding-top: 0; color: #a4b5cc; }
	.session { display: grid; grid-template-columns: minmax(0,1.6fr) minmax(65px,1fr) minmax(75px,auto); border-top: 1px solid #28364a; }
	.session strong { display: block; color: #e4edfc; font-size: 14px; font-weight: 500; }
	.session:hover strong { color: #8dbfff; }
	small, .unknown { color: #a4b5cc; font-size: 12px; font-weight: 400; }
	.unknown { grid-column: 2/-1; text-align: right; }
	.bars { position: relative; height: 6px; border-radius: 4px; background: #202e42; }
	.bars::after { content: ''; position: absolute; left: 50%; top: -3px; height: 12px; width: 1px; background: #51627a; }
	i { position: absolute; left: 50%; background: #59dabc; border-radius: 3px; height: 100%; }
	i.loss { left: auto; right: 50%; background: #ff95a5; }
	b { color: #b7c7db; text-align: right; font-weight: 500; font-size: 13px; }
	b.loss { color: #ff9da5; }
	b.gain { color: #59dabc; }
	button { margin-top: 8px; }
	@container home (max-width: 850px) {
		.intro { grid-template-columns: minmax(0,1fr); }
	}
	@container home (max-width: 490px) {
		.session { grid-template-columns: minmax(0,1fr) minmax(70px,30%); gap: 8px; }
		.bars { grid-row: 2; grid-column: 1/-1; }
	}
</style>
