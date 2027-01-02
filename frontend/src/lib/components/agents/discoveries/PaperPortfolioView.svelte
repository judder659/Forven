<script lang="ts">
	import { onMount } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import {
		decidePaperProposal, getPaperObservation, listPaperProposals, observePaperPortfolio,
		type Dismissal, type PaperObservation, type PaperPage, type PaperProposal,
	} from '$lib/api/researchPortfolio';
	import DeskConfirmDialog, { type ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
	import { accessDenied, label, missionHref, money, timestamp } from '../missions/display';
	import PaperEvidence from './PaperEvidence.svelte';

	export let query: URLSearchParams;
	const home = '/agents?tab=discoveries&paper=1';
	const detail = query.has('proposal');
	const source = query.get('observation');
	const reasons = {
		already_investigating: 'Already investigating',
		insufficient_evidence: 'Insufficient evidence',
		outside_scope: 'Outside scope',
	};
	const outcomes = {
		unresolved: 'Unresolved. No comparable full week has been verified.',
		persisted: 'The same issue persisted in the frozen week.',
		not_repeated: 'The issue did not repeat in the frozen week.',
	};
	let page: PaperPage | null = null;
	let observation: PaperObservation | null = null;
	let selected: Dismissal | '' = '';
	let review: ConfirmSpec | null = null;
	let busy = false;
	let message = '';
	let failure = '';
	let alive = false;
	let generation = 0;
	let expiry: ReturnType<typeof setTimeout>;
	const href = (item: PaperProposal) => home + '&proposal=' + encodeURIComponent(item.id)
		+ (item.state === 'drafted' ? '&version=' + item.version : '');

	function clear() {
		clearTimeout(expiry);
		page = observation = review = null;
		selected = '';
	}

	function describe(error: unknown) {
		if (accessDenied(error)) return 'Operator access is required to see this paper report.';
		if (error instanceof ApiError && error.status === 409) return 'This evidence changed or expired. Check the current paper record before deciding.';
		if (error instanceof ApiError && error.status === 408) return 'The paper check timed out. No partial observation was saved.';
		if (error instanceof ApiError && error.status === 423) return 'The profile is busy. Check the latest report before retrying.';
		return 'Paper research or the requested record is unavailable. Check the profile and paper research switches.';
	}

	export async function refresh() {
		if (!alive || busy || document.hidden) return;
		const token = ++generation;
		clear();
		failure = '';
		try {
			const data = source === null ? await listPaperProposals(query) : await getPaperObservation(source);
			if (!alive || token !== generation || document.hidden) return;
			if ('items' in data) {
				page = data;
				const ends = data.items.filter(item => item.state === 'open' && !item.stale).map(item => Date.parse(item.expires_at));
				if (ends.length) {
					const remaining = Math.min(...ends) - Date.now();
					expiry = setTimeout(() => { if (!busy) void refresh(); }, Math.min(Math.max(remaining, 30_000), 86_400_000));
				}
			} else observation = data;
		} catch (error) {
			if (alive && token === generation) failure = describe(error);
		}
	}

	async function write<T>(operation: () => Promise<T>, success: string | ((result: T) => string)) {
		if (busy || !page || !alive || document.hidden) return;
		busy = true;
		generation++;
		message = '';
		try {
			const result = await operation();
			message = typeof success === 'string' ? success : success(result);
		} catch (error) {
			if (accessDenied(error)) {
				clear();
				failure = describe(error);
				return;
			}
			message = error instanceof ApiError ? describe(error) : 'Save unconfirmed. Check the latest report before deciding again.';
		} finally {
			busy = false;
			review = null;
		}
		await refresh();
	}

	function checkLatest() {
		void write(() => observePaperPortfolio(false), result => result.previous_changed
			? 'Latest week saved. The previous week changed. Choose Compare two weeks to check both again.'
			: 'Latest week checked.');
	}

	function inspect(item: PaperProposal, reason?: Dismissal) {
		if (busy || !item.issue || item.stale || item.state !== 'open') return;
		review = {
			title: reason ? 'Dismiss this proposal?' : 'Create a paper mission draft?',
			warn: reason ? 'A new proposal requires two complete new weeks after today.'
				: 'This saves a draft only. Starting the observation requires a separate decision in Missions.',
			rows: [
				['Question', item.issue.title], ['Version', String(item.version)],
				['Paper cohort', item.issue.members.join(', ')], ['Model cost', money(item.issue.cost_microusd)],
				reason ? ['Reason', reasons[reason]] : ['Prediction', item.issue.prediction],
			],
			cta: reason ? 'Dismiss proposal' : 'Create draft',
			run: () => write(() => decidePaperProposal(item, reason), reason ? 'Dismissal recorded.' : 'Draft saved. No work started.'),
		};
	}

	onMount(() => {
		alive = true;
		void refresh();
		const recheck = () => {
			if (document.hidden) {
				generation++;
				clear();
				message = '';
			} else if (!busy) void refresh();
		};
		window.addEventListener('focus', recheck);
		window.addEventListener('pageshow', recheck);
		document.addEventListener('visibilitychange', recheck);
		return () => {
			alive = false;
			clearTimeout(expiry);
			window.removeEventListener('focus', recheck);
			window.removeEventListener('pageshow', recheck);
			document.removeEventListener('visibilitychange', recheck);
		};
	});
</script>

<div class="grid min-w-0 gap-4 text-[13px] leading-relaxed text-sc-ink2 [overflow-wrap:anywhere]">
	<header class="flex flex-wrap items-center justify-between gap-2">
		<h2 class="text-lg font-semibold text-sc-ink">{source !== null ? 'Paper evidence' : detail ? 'Paper proposal' : 'Paper portfolio'}</h2>
		{#if source !== null || detail || query.has('paperCursor')}
			<a class="terminal-button" href={home}>Back to paper portfolio</a>
		{:else}
			<a class="terminal-button" href="/agents?tab=discoveries">Back to Discoveries</a>
		{/if}
	</header>
	{#if message}<p role="status">{message}</p>{/if}
	{#if failure}
		<p role="alert">{failure}</p>
	{:else if observation}
		<PaperEvidence report={observation} />
	{:else if !page}
		<p role="status">Checking current paper evidence…</p>
	{:else}
		{#if page.reason}<p role="status">{page.reason}</p>{/if}
		{#if page.enabled && !detail}
			<section class="grid gap-2">
				<p>Check the last complete UTC week of paper trades. A proposal requires the same issue in two consecutive weeks with the same strategies and revisions.</p>
				<div class="flex flex-wrap gap-2">
					<button class="terminal-button min-h-10" type="button" disabled={busy} on:click={checkLatest}>Check latest week</button>
					<button class="terminal-button-primary min-h-10" type="button" disabled={busy} on:click={() => void write(() => observePaperPortfolio(true), 'Both weeks checked.')}>Compare two weeks</button>
				</div>
				<p class="text-xs text-sc-ink3">Checks save a local report. No agent runs, orders or changes to portfolio weights.</p>
				{#if !page.proposals_enabled}<p>Proposal creation and review are switched off.</p>{/if}
				{#if busy}<p role="status">Checking recorded paper inputs…</p>{/if}
			</section>
		{/if}
		{#if page.proposals_enabled}
			{#if !detail}<h3 class="text-base font-medium text-sc-ink">Research proposals</h3>{/if}
			{#each page.items as item (item.id)}
				{@const issue = item.issue}
				<article class="terminal-card grid min-w-0 gap-2 p-4">
					<span class="text-xs text-sc-ink3">{label(item.state)} · Version {item.version}</span>
					{#if item.stale || !issue}
						<p>Evidence changed or expired. Return to the portfolio and check fresh inputs.</p>
					{:else}
						<h3 class="text-base font-semibold text-sc-ink">{issue.title}</h3>
						<p>{issue.start.slice(0, 10)} to {issue.end.slice(0, 10)} UTC · {issue.members.join(', ')}</p>
						<p>{issue.evidence}</p>
						{#if detail}
							<p>Previous week · {issue.previous_evidence}</p>
							<nav aria-label="Underlying paper evidence" class="flex flex-wrap gap-4">
								<a class="text-sc-accent underline" href={home + '&observation=' + issue.prior_id}>First week</a>
								<a class="text-sc-accent underline" href={home + '&observation=' + issue.current_id}>Second week and simulations</a>
							</nav>
							<dl class="grid min-w-0 gap-2">
								{#each [['Another explanation', issue.alternative], ['Prior research', issue.contrary], ['Test', issue.test],
									['Control', issue.control], ['Prediction', issue.prediction], ['What would disprove it', issue.falsifier],
									['When to stop', issue.stop], ['Model cost ceiling', money(issue.cost_microusd)]] as field}
									<div><dt class="font-medium text-sc-ink">{field[0]}</dt><dd>{field[1]}</dd></div>
								{/each}
							</dl>
							<p>{issue.authority}</p>
						{:else}
							<a class="justify-self-start text-sc-accent underline" href={href(item)}>Review proposal</a>
						{/if}
					{/if}
					{#if item.prior_mission_id}
						<a class="text-sc-accent underline" href={missionHref(item.prior_mission_id)}>Previous mission for this issue</a>
					{/if}
					{#if item.prior_decision}
						<p>Previously dismissed · {reasons[item.prior_decision.reason]} · Eligible for recheck from {timestamp(item.prior_decision.recheck_at)}</p>
					{/if}
					{#if item.mission_id}
						{#if item.follow_up_id}
							<a class="text-sc-accent underline" href={home + '&observation=' + item.follow_up_id}>Inspect the frozen follow-up week</a>
						{/if}
						{#if item.follow_up}<p>Forward check · {outcomes[item.follow_up]}</p>{/if}
						<a class="terminal-button justify-self-start" href={missionHref(item.mission_id)}>Open linked mission</a>
					{:else if item.reason}
						<p>{reasons[item.reason]} · Recheck from {timestamp(item.recheck_at)}</p>
					{:else if detail && item.state === 'open' && !item.stale && issue}
						<p>Review and start by {timestamp(item.expires_at)}. Evidence is checked again before each decision.</p>
						<div class="flex min-w-0 flex-wrap items-end gap-2">
							<button class="terminal-button-primary min-h-10" type="button" disabled={busy} on:click={() => inspect(item)}>Create mission draft</button>
							<label class="grid min-w-0 gap-1">Dismissal reason
								<select class="terminal-input w-full min-w-0" bind:value={selected} disabled={busy}>
									<option value="">Select a reason</option>
									{#each Object.entries(reasons) as [key, text]}<option value={key}>{text}</option>{/each}
								</select>
							</label>
							<button type="button" class="terminal-button min-h-10" disabled={busy || !selected} on:click={() => selected && inspect(item, selected)}>Dismiss proposal</button>
						</div>
					{/if}
				</article>
			{:else}
				<p>No proposals on this page.</p>
			{/each}
			{#if page.next_cursor}<a class="text-sc-accent underline" href={home + '&paperCursor=' + page.next_cursor}>Older proposals</a>{/if}
		{/if}
		{#if !detail && page.observation}<PaperEvidence report={page.observation} />{/if}
	{/if}
</div>

{#if review}
	<DeskConfirmDialog spec={review} {busy} on:cancel={() => review = null} on:confirm={() => void review?.run()} />
{/if}
