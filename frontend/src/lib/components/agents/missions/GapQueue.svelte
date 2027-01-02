<script lang="ts">
	import { onMount } from 'svelte';
	import { getBrainGaps, supplyGapSource, type GapPage, type BrainGap } from '$lib/api/brainMissions';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';
	import { missionHref } from './display';

	const statuses: Record<string, string> = {
		investigating: 'AI investigation', operator: 'Needs operator', collecting: 'Collecting', reviewing: 'Under review',
		waiting: 'Waiting', pending: 'Pending', resolved: 'Resolved'
	};
	const kinds: Record<string, string> = {
		market_data: 'Market data', validation: 'Validation evidence', telemetry: 'Account and trade records',
		software: 'Software issues', research: 'Research limitations', other: 'Other'
	};
	let kind = '';
	let group = '';
	let groupOffset = 0;
	export let initialQuery = '';
	let viewQuery = initialQuery;
	let status = '';
	let search = initialQuery;
	let query = initialQuery;
	let offset = 0;
	let requestedOffset = 0;
	let page: GapPage | null = null;
	let drafts: Record<string, string> = {};
	let loading = false;
	let error = '';
	let submitError = '';
	let saving = false;
	let request = 0;
	let disposed = false;

	export async function refresh(start = requestedOffset): Promise<void> {
		if (disposed) return;
		const revision = ++request;
		requestedOffset = start;
		loading = true;
		submitError = '';
		try {
			const result = kind || group
				? await getBrainGaps(status, query, start, kind, group)
				: await getBrainGaps(status, query, start);
			if (revision !== request) return;
			page = result;
			offset = start;
			error = '';
		} catch {
			if (revision !== request) return;
			page = null;
			error = 'Could not load the data gaps.';
		} finally {
			if (revision === request) loading = false;
		}
	}

	function showGroup(id = ''): void {
		if (id) groupOffset = offset;
		group = id;
		page = null;
		void refresh(id ? 0 : groupOffset);
	}

	function filterReports(): void {
		group = '';
		page = null;
		void refresh(0);
	}

	async function submit(item: BrainGap): Promise<void> {
		const draft = drafts[item.id];
		const source = draft?.trim();
		if (disposed || loading || saving || !source || !page?.items.includes(item)) return;
		saving = true;
		submitError = '';
		try {
			await supplyGapSource(item, source);
			if (disposed) return;
			if (drafts[item.id] === draft) drafts[item.id] = '';
			await refresh();
		} catch {
			submitError = 'Could not save that source. Check the reference and refresh the gap before retrying.';
		} finally {
			saving = false;
		}
	}

	$: if (initialQuery !== viewQuery) {
		viewQuery = initialQuery;
		search = initialQuery;
		query = initialQuery;
		kind = '';
		filterReports();
	}

	onMount(() => {
		void refresh();
		const timer = setInterval(() => {
			if (!document.hidden && !saving && !loading) void refresh();
		}, 30000);
		return () => {
			disposed = true;
			request++;
			clearInterval(timer);
		};
	});
</script>

<form class="filters" on:submit|preventDefault={() => { query = search.trim(); filterReports(); }}>
	<select aria-label="Gap status" bind:value={status} disabled={loading || saving} on:change={(event) => {
		status = event.currentTarget.value;
		filterReports();
	}}>
		<option value="">All statuses</option>
		{#each Object.entries(statuses) as [value, name]}
			<option {value}>{name} ({page?.counts[value] ?? 0})</option>
		{/each}
	</select>
	<select aria-label="Issue type" bind:value={kind} disabled={loading || saving} on:change={(event) => {
		kind = event.currentTarget.value;
		filterReports();
	}}>
		<option value="">All issue types</option>
		{#each Object.entries(kinds) as [value, label]}
			<option {value}>{label}</option>
		{/each}
	</select>
	<input type="search" aria-label="Search data gaps" placeholder="Gap ID, title or dataset" bind:value={search} />
	<button disabled={loading || saving}>Search</button>
	{#if page}
		<span>{#if !group && !query && page.group_total != null}{page.group_total} groups · {/if}{page.report_total ?? page.total} matching reports · {page.counts.operator ?? 0} need operator input overall</span>
	{/if}
</form>
{#if group}<button disabled={loading || saving} on:click={() => showGroup()}>← Back to groups</button>{/if}
{#if error}<p role="alert">{error}</p>{/if}
{#if submitError}<p role="alert">{submitError}</p>{/if}
{#if page}
	<p>Full Auto checks local sources and eligible collector jobs. The Brain investigates missing evidence before escalating. Only verified findings close a gap.</p>
	{#each page.items as item (item.id)}
		<article>
			{#if item.kind}<small>{kinds[item.kind] ?? item.kind}</small>{/if}
			{#if item.group_id && (item.members ?? 0) > 1}
				<header>
					<strong>{item.group_label}</strong>
					<button disabled={loading || saving} on:click={() => showGroup(item.group_id)}>View {item.members} reports</button>
				</header>
				<p>{item.open_members} open · {(item.members ?? 0) - (item.open_members ?? 0)} resolved within these filters. Each report has its own evidence and decision.</p>
			{:else}
			<header><strong>{item.title}</strong><b class:operator={item.status === 'operator'} class:resolved={item.status === 'resolved'}>{statuses[item.status] ?? item.status}</b></header>
			<small>{[item.id, ...item.missions].join(' · ')}</small>
			{#if item.job_id}<a href="/data/jobs">Job {item.job_id} ↗</a>{/if}
			{#if item.decision_id}
				<a href={`/brain?tab=decisions&d_id=${item.decision_id}`}>Brain decision #{item.decision_id} ↗</a>
			{/if}
			{#if item.task_id}
				<a href={taskHref({ id: item.task_id }, missionHref())}>{taskDisplayId(item.task_id)} ↗</a>
			{/if}
			<p>{item.missing_dataset}</p>
			{#if item.missing_fields.length}<small>{item.missing_fields.join(', ')}</small>{/if}
			{#if item.field_checks?.length}
				<details>
					<summary>Field coverage · {item.field_checks.filter(c => !c.reason).length} of {item.field_checks.length} checks measured</summary>
					<p>Local measurements alone do not close a report.</p>
					{#each item.field_checks as check}
						<p><strong>{check.fields.join(', ')}</strong> · {check.reason ?? 'Measured'}</p>
						{#if check.source}<code>{check.source}</code>{/if}
						{#if check.first && check.end}<p>{check.window} · {check.first} to {check.end} (exclusive)</p>{/if}
					{/each}
				</details>
			{/if}
			{#if item.plan}
				<div class="plan">
					<strong>Brain investigation{item.plan_model ? ' · ' + item.plan_model : ''}</strong>
					<p>{item.plan.reason}</p>
					{#if item.plan.sources.length}
						<small>Sources in priority order</small>
						<ol>{#each item.plan.sources as source}<li><code>{source}</code></li>{/each}</ol>
					{/if}
				</div>
			{/if}
			{#if item.source}<p>Last checked <code>{item.source}</code></p>{/if}
			{#if item.reason && item.reason !== item.plan?.reason}<p>{item.reason}</p>{/if}
			{#if !item.stopped && ['pending', 'operator', 'waiting', 'investigating'].includes(item.status)}
				<details>
					<summary>Supply local evidence</summary>
					<form on:submit|preventDefault={() => void submit(item)}>
						<input required maxlength="240" aria-label={'Source for ' + item.id} bind:value={drafts[item.id]}
							placeholder="workspace:reports/audit.md or series:ohlcv:BTC/USDT@4h" />
						<button disabled={loading || saving || !drafts[item.id]?.trim()}>Queue verification</button>
					</form>
				</details>
			{/if}
			{/if}
		</article>
	{:else}
		<p>No matching gaps.</p>
	{/each}
	{#if offset || page.total > 20}
		<footer>
			<button disabled={loading || saving || offset === 0} on:click={() => void refresh(offset - 20)}>Previous</button>
			<span>Page {offset / 20 + 1}</span>
			<button disabled={loading || saving || offset + 20 >= page.total} on:click={() => void refresh(offset + 20)}>Next</button>
		</footer>
	{/if}
{/if}

<style>
	form, header, footer { display: flex; flex-wrap: wrap; gap: .6rem; align-items: center; }
	.filters, details form { margin: .7rem 0; }
	header { justify-content: space-between; }
	article { border-top: 1px solid var(--border, #263449); padding: .9rem 0; overflow-wrap: anywhere; }
	strong { font-size: .95rem; }
	small, p, span { font-size: .82rem; opacity: .87; }
	p { margin: .35rem 0; white-space: pre-line; }
	input, select, button { border: 1px solid var(--border, #344963); border-radius: .4rem; padding: .4rem .6rem; color: inherit; background: var(--bg, #101a28); font-size: .85rem; }
	input { min-width: 10rem; flex: 1; }
	summary, button, select { cursor: pointer; }
	button:disabled { opacity: .55; cursor: default; }
	b, a, summary, button { font-size: .82rem; color: var(--accent, #66c8ff); }
	a { margin-left: .6rem; }
	.plan { margin: .6rem 0; padding: .6rem .8rem; border-left: 2px solid #4a93c6; background: #142235; }
	.plan ol { list-style: decimal; padding-left: 1.2rem; font-size: .8rem; }
	.operator { color: #ffcc81; }
	.resolved { color: #74e6bd; }
</style>
