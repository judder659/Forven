<script lang="ts">
	import { onMount, tick } from 'svelte';
	import LeaveDraft from '$lib/components/ui/LeaveDraft.svelte';
	import ProprChallenge from '$lib/components/propr/ProprChallenge.svelte';
	import ProprPerformance from '$lib/components/propr/ProprPerformance.svelte';
	import ProprMirrorPanel from '$lib/components/propr/ProprMirrorPanel.svelte';
	import ProprConnection from '$lib/components/propr/ProprConnection.svelte';
	import ProprVenue from '$lib/components/propr/ProprVenue.svelte';
	import { createProprReader } from '$lib/components/propr/proprReader';
	import { fmtUsd, fmtWhen } from '$lib/components/propr/format';

	const reader = createProprReader();
	const tabs = [
		['performance', 'Performance'], ['venue', 'Positions & orders'],
		['mirror', 'Strategy mirror'], ['connection', 'Connection']
	] as const;
	type Tab = typeof tabs[number][0];
	let tab: Tab = 'performance';
	let navigation: HTMLElement;
	async function selectView(next: Tab) {
		tab = next;
		await tick();
		if (navigation?.getBoundingClientRect().bottom > window.innerHeight * 0.60) {
			navigation.scrollIntoView({ block: 'start' });
		}
	}
	let keyDirty = false;
	let rosterDirty = false;
	let notice = '';
	let now = Date.now();
	let generation = 0;
	onMount(() => {
		const stop = reader.start();
		const clock = setInterval(() => now = Date.now(), 5_000);
		return () => { clearInterval(clock); stop(); };
	});

	$: local = $reader.access.data;
	$: overview = $reader.overview.data;
	$: mirror = $reader.mirror.data;
	$: scorecard = $reader.performance.data;
	$: halt = mirror?.halt;
	$: unconfirmed = Object.entries(mirror?.state ?? {}).filter(([, position]) => position.status === 'entry_unconfirmed');
	$: unresolved = Object.entries(mirror?.state ?? {}).filter(([, position]) =>
		position.status === 'close_failed' || position.bracket_cancel_pending || position.bracket_resize_pending);
	$: unmanaged = Object.keys(mirror?.unmanaged ?? {});
	$: if (generation !== $reader.generation) {
		generation = $reader.generation;
		keyDirty = false;
		rosterDirty = false;
		notice = '';
	}
	$: active = !local?.api_key_configured && tab !== 'mirror' ? 'connection' : tab;
	$: reader.showRecords(active === 'mirror');
	$: accessStale = !!$reader.access.error || now - $reader.access.checked > 60_000;
	$: venueStale = accessStale || !!$reader.overview.error || now - $reader.overview.checked > 60_000;
	$: mirrorStale = accessStale || !!$reader.mirror.error || now - $reader.mirror.checked > 60_000;
	$: cardErrors = Object.keys(scorecard?.ledger_errors ?? {});
	$: cardStale = accessStale || !!$reader.performance.error || !!cardErrors.length || (!!scorecard && now - $reader.performance.checked > 90_000);
	$: status = { ...local, ...overview?.status, enabled: local?.enabled === true,
		api_key_configured: local?.api_key_configured, credential_revision: local?.credential_revision };
	$: connected = !!overview && !venueStale && status.connected && !status.account_error && !!status.account_id;
	$: account = status.account_type;
	$: refreshing = $reader.access.busy || $reader.overview.busy || $reader.mirror.busy || $reader.performance.busy;
	$: count = overview?.positions?.length;
	$: errors = [
		{ id: 'overview', label: 'venue', message: $reader.overview.error, previous: !!overview, busy: $reader.overview.busy },
		{ id: 'mirror', label: 'mirror', message: $reader.mirror.error, previous: !!mirror, busy: $reader.mirror.busy },
		{ id: 'performance', label: 'performance', message: $reader.performance.error, previous: !!scorecard, busy: $reader.performance.busy }
	] as const;
</script>

<svelte:head><title>Propr | Forven</title></svelte:head>

<LeaveDraft changed={() => rosterDirty || keyDirty} />
<div class="mx-auto grid w-full min-w-0 max-w-[1760px] gap-4 p-3 text-[13px] text-sc-ink2 [overflow-wrap:anywhere] sm:p-5" data-testid="propr-page">
	<header class="flex min-w-0 flex-wrap items-center justify-between gap-3">
		<div class="flex min-w-0 flex-wrap items-center gap-2.5">
			<h1 class="mr-1 text-[22px] font-semibold tracking-tight text-sc-ink">Propr</h1>
			{#if local?.enabled}
				<span class="badge" class:ok={connected} class:warning={!connected && !$reader.overview.busy}>
					<span class="h-1.5 w-1.5 rounded-full bg-current"></span>
					{!local.api_key_configured ? 'No API key' : connected ? 'Connected' : $reader.overview.busy ? 'Checking venue' : 'Connection unverified'}
				</span>
				{#if connected && account}
					<span class="badge" class:warning={account === 'paper'} class:real={account !== 'paper'}>
						{account === 'paper' ? 'Paper account' : 'Real account · ' + account}
					</span>
				{/if}
				{#if mirror}
					<span class="badge" class:ok={!mirrorStale && mirror.enabled} class:warning={mirrorStale}>
						{mirrorStale ? 'Mirror unverified' : mirror.enabled ? 'Mirror on' : 'Mirror off'} · {Object.keys(mirror.strategies).length} selected
					</span>
				{/if}
			{/if}
		</div>
		{#if local?.enabled}
			<div class="flex flex-wrap items-center gap-3">
				{#if overview && $reader.overview.checked}
					<span class="text-xs text-sc-ink3">{venueStale ? 'Last check' : 'Venue checked'} · {fmtWhen($reader.overview.checked)}</span>
				{/if}
				<button class="terminal-button flex items-center gap-2" on:click={reader.refresh} disabled={refreshing} aria-label="Refresh Propr">
					<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" class:animate-spin={refreshing}>
						<path d="M20 11a8 8 0 1 0-2 6M20 4v7h-7" stroke-linecap="round" stroke-linejoin="round"/>
					</svg>
					{refreshing ? 'Refreshing…' : 'Refresh'}
				</button>
			</div>
		{/if}
	</header>

	{#if $reader.access.error}
		<div class="problem" role="alert">
			<span>{$reader.access.error}</span>
			<button class="terminal-button" on:click={reader.refresh} disabled={$reader.access.busy}>Retry access</button>
		</div>
	{/if}
	{#if !local && !$reader.access.error}
		<div class="terminal-card grid gap-3 p-4" role="status">Checking Propr access…
			<div class="grid grid-cols-2 gap-3 md:grid-cols-4">
				{#each [1,2,3,4] as id (id)}<div class="skeleton h-16"></div>{/each}
			</div>
		</div>
	{:else if local && !local.enabled}
		<section class="terminal-card grid justify-items-center gap-2 p-8 text-center">
			<h2 class="text-base font-semibold text-sc-ink">Propr integration is not enabled</h2>
			<p>This installation has the integration switched off. Your other trading desks remain available.</p>
			<a class="terminal-button mt-2" href="/">Return to dashboard</a>
		</section>
	{:else if local}
		{#each errors as item (item.id)}
			{#if item.message}
				<div role="alert" class="problem">
					<span>{item.message} {item.previous && (!$reader.overview.data?.status.connection_error || item.id !== 'overview') ? 'Showing the last available data.' : ''}</span>
					<button class="terminal-button" on:click={() => reader.retry(item.id)} disabled={item.busy}>Retry {item.label}</button>
				</div>
			{/if}
		{/each}
		{#if notice}<div class="problem" role="status">{notice}<button class="terminal-button" on:click={() => notice = ''}>Dismiss</button></div>{/if}
		{#if halt?.halted}
			<div role="alert" class="problem danger">
				<span><strong>New Propr entries blocked.</strong> {halt.reasons?.join('. ') || 'Review your challenge limits before resuming.'}</span>
			</div>
		{:else if halt?.recovery_mode}
			<div role="alert" class="problem">
				<span><strong>Reduced position size.</strong> {halt.recovery_reason ?? ''} Remaining risk budget {fmtUsd(halt.drawdown_room_usd)}.</span>
			</div>
		{/if}
		{#if halt?.daily_rule_fully_enforced === false}
			<div class="problem" role="alert">The opening balance was unavailable. Daily loss uses the first mirror reading for this UTC day. Verify the daily limit at Propr.</div>
		{/if}
		{#if unmanaged.length || unconfirmed.length || unresolved.length}
			<div class="problem danger" role="alert">
				<div class="min-w-0 flex-1 basis-64 space-y-1">
					{#if unmanaged.length}<p><strong>Positions outside the mirror</strong> · {unmanaged.join(', ')}. Verify ownership and protection at Propr.</p>{/if}
					{#if unresolved.length}
						<p><strong>Check exits and protective orders at Propr.</strong> An exit, cancellation or stop adjustment is unconfirmed.</p>
						{#each unresolved as [id, st] (id)}<p>{st.asset} · {id} · {st.status === 'close_failed' ? 'Exit unconfirmed' : 'Protection needs review'}</p>{/each}
					{/if}
					{#if unconfirmed.length}
						<p><strong>New mirror entries paused.</strong> Check these fills and protective stops at Propr. Avoid submitting the order again.</p>
						{#each unconfirmed as [id, st] (id)}<p>{st.asset} · {id} {st.entry_order_id ? '· Order ' + st.entry_order_id : ''}</p>{/each}
					{/if}
				</div>
				{#if local.api_key_configured}<button class="terminal-button" on:click={() => selectView('venue')}>Review positions</button>{/if}
			</div>
		{/if}
		{#if local.api_key_configured}
			<ProprChallenge {overview} {mirror} {now} {venueStale} {mirrorStale} checked={$reader.overview.checked} />
		{/if}
		<nav bind:this={navigation} aria-label="Propr views" class="grid scroll-mt-3 min-w-0 grid-cols-2 gap-1 rounded-lg border border-sc-line bg-sc-panel p-1 sm:flex">
			{#each tabs as [name, label] (name)}
				{#if local.api_key_configured || name === 'connection' || name === 'mirror'}
					<button aria-pressed={active === name} on:click={() => selectView(name)} class="view">
						{label}
						{#if name === 'venue' && count !== undefined && !venueStale}<span class="ml-1 font-plex-mono text-[11px]">{count}</span>{/if}
						{#if (name === 'mirror' && rosterDirty) || (name === 'connection' && keyDirty)} · Unsaved{/if}
					</button>
				{/if}
			{/each}
		</nav>
		{#if $reader.pending && (active === 'performance' || active === 'mirror')}
			<div class="flex items-center gap-2 text-xs text-sc-ink3" role="status">
				<span class="h-2 w-2 shrink-0 rounded-full bg-sc-accent motion-safe:animate-pulse"></span>
				{scorecard ? 'Refreshing results in the background. Showing the last completed check.' : 'Building performance from venue fills. Other views are ready to use.'}
			</div>
		{/if}
		{#if cardErrors.length}
			<div class="problem" role="alert">
				<span>Incomplete performance data · {cardErrors.join(', ')}. Totals may include earlier records.</span>
				<button class="terminal-button" on:click={() => reader.retry('performance')} disabled={$reader.performance.busy}>Retry performance</button>
			</div>
		{/if}
		{#key generation}
			<div hidden={active !== 'performance'} class="min-w-0 space-y-4">
				{#if scorecard}
					<ProprPerformance {scorecard} />
				{:else if !$reader.performance.error && local.api_key_configured}
					<div class="terminal-card grid gap-3 p-4" role="status">
						<h2 class="text-sm font-semibold text-sc-ink">Performance by strategy</h2>
						<span class="text-xs text-sc-ink3">Waiting for measured results…</span>
						{#each [1,2,3] as id (id)}<div class="skeleton h-8"></div>{/each}
					</div>
				{/if}
			</div>
			<div hidden={active !== 'venue'} class="min-w-0">
				{#if overview}
					<ProprVenue {overview} stale={venueStale} refresh={() => reader.reloadAfterWrite('venue')} retry={() => reader.retry('overview')} />
				{:else if !$reader.overview.error}<div role="status" class="terminal-card p-4">Reading positions, orders and trades…</div>{/if}
			</div>
			<div hidden={active !== 'mirror'} class="min-w-0">
				{#if mirror}
					<ProprMirrorPanel {mirror} status={venueStale ? local : status} stale={mirrorStale} {scorecard} {cardStale} pending={$reader.pending}
						refresh={() => reader.reloadAfterWrite('mirror')} bind:dirty={rosterDirty} bind:notice />
				{:else if !$reader.mirror.error}<div class="terminal-card p-4" role="status">Reading the strategy mirror…</div>{/if}
			</div>
			<div hidden={active !== 'connection'} class="min-w-0">
				{#if rosterDirty}
					<p class="problem mb-3">Save or discard the strategy roster edits before changing accounts.</p>
				{/if}
				<ProprConnection status={venueStale ? local : status} stale={accessStale || mirrorStale || !mirror || rosterDirty} refresh={() => reader.reloadAfterWrite('key')} mirrorEnabled={!!mirror?.enabled} bind:dirty={keyDirty} />
			</div>
		{/key}
	{/if}
</div>
<style lang="postcss">
	.badge { @apply inline-flex items-center gap-1.5 rounded-md border border-sc-line2 bg-sc-panel px-2 py-1 text-xs font-medium text-sc-ink2; }
	.ok { @apply border-emerald-500/30 bg-emerald-500/5 text-emerald-400; }
	.warning { @apply border-amber-500/40 bg-amber-500/5 text-amber-400; }
	.real, .danger { @apply border-red-500/40 bg-red-500/5 text-red-400; }
	.problem { @apply flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2.5 text-sc-ink; }
	.problem.danger { @apply border-red-500/50 bg-red-500/10; }
	.skeleton { @apply rounded-md bg-sc-panel2 motion-safe:animate-pulse; }
	.view { @apply rounded-md px-2 py-2 text-xs font-medium text-sc-ink2 transition-colors hover:bg-sc-panel2 hover:text-sc-ink sm:px-4 sm:text-[13px]; }
	.view[aria-pressed="true"] { @apply bg-sc-raise text-sc-accent; }
	[hidden] { display: none; }
	@media (prefers-reduced-motion: reduce) { svg { animation: none; } }
</style>
