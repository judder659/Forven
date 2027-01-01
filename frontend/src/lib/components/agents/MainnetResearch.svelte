<script lang="ts">
	import { createEventDispatcher, onMount } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import {
		getMainnetResearch, updateMainnetResearch,
		type MainnetResearchChange, type MainnetResearchStatus,
	} from '$lib/api/mainnetResearch';
	import DeskConfirmDialog, { type ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
	import { parseUtc } from '$lib/utils/forge/time';
	import { createPoller } from '$lib/utils/polling';
	import { accessDenied, count, label, money, timestamp } from './missions/display';
	import MainnetStudyDetails from './MainnetStudyDetails.svelte';

	export let controlsOnly = false;
	const dispatch = createEventDispatcher<{ status: MainnetResearchStatus | null; issue: string }>();
	let status: MainnetResearchStatus | null = null;
	let confirm: ConfirmSpec | null = null;
	let busy = false;
	let mounted = false;
	let problem = '';
	// A profile change may suspend checks before the operator grant expires.
	$: canStop = status?.active || (parseUtc(status?.expires_at) ?? 0) > Date.now();
	$: discovery = status?.automation;
	$: canEnable = status?.active && status.investigating === true && !status.hold && !status.pending
		&& !discovery?.enabled && !!status.automation_context
		&& (!discovery?.model || discovery.model === 'gpt-6.2-sol');

	// Only poll hosts that advertise this capability. The scheduler belongs to
	// the local runtime. Opening this page never starts a check or a grant.
	onMount(() => {
		mounted = true;
		const poller = createPoller(() => status || problem ? refresh() : undefined, 30_000, false);
		poller.start();
		void refresh();
		return () => { mounted = false; poller.stop(); };
	});

	export async function refresh(): Promise<void> {
		if (!confirm) await request();
	}

	async function request(change?: MainnetResearchChange): Promise<void> {
		if (busy || (change && (problem || !status))) return;
		busy = true;
		try {
			let next = change ? await updateMainnetResearch(change) : await getMainnetResearch();
			// Only a fresh status read can supply the context for another grant.
			if (change?.action === 'stop' && next?.enabled && !next.hold) next = await getMainnetResearch();
			status = next?.enabled === true ? next : null;
			problem = '';
		} catch (error) {
			if (accessDenied(error) || (error instanceof ApiError && error.status === 404)) {
				status = null;
				problem = '';
			} else if (error instanceof ApiError && error.status === 409) {
				problem = 'Research status changed. Refresh before trying again.';
			} else if (!problem) {
				problem = change ? 'Could not confirm the change. Refresh to check the current state.'
					: 'Could not refresh research status.';
			}
		} finally {
			busy = false;
			confirm = null;
			if (mounted) {
				dispatch('issue', problem);
				dispatch('status', problem ? null : status);
			}
		}
	}

	function stateLabel(current: MainnetResearchStatus): string {
		if (current.active) return current.investigating ? 'Investigations on' : 'Daily checks on';
		return current.hold ? 'On hold' : 'Off';
	}

	function control(action: 'stop' | 'check' | 'disarm'): void {
		if (status) void request({ action, expected_version: status.version });
	}

	function reviewDiscovery(): void {
		if (!canEnable || !status?.automation_context) return;
		const { version, automation_context } = status;
		confirm = {
			title: 'Enable strategy discovery?',
			warn: 'Only favorable results with a clean review can enter the normal strategy creation and validation pipeline. Discovery cannot trade, promote strategies or change settings. Disabling it stops future discovery, leaving submitted ideas in the pipeline.',
			rows: [
				['Scope', 'Current investigation · Full Auto'],
				['Schedule', 'Rolling daily checks and ongoing local BTC 4h comparisons with and without a volume filter'],
				['Review', 'Up to one blinded review per week via OpenAI OAuth using comparison measurements'],
				['Model', 'GPT-6.2 Sol by name, revision may change'],
				['Usage', 'Token-based cost estimates may differ from your bill'],
			],
			cta: 'Confirm discovery',
			run: () => request({ action: 'automate', expected_version: version, start_context: automation_context }),
		};
	}

	function reviewStart(investigate = false): void {
		if (!status?.start_context || (investigate && status.investigating !== false)) return;
		const { version, start_context } = status;
		confirm = {
			title: investigate ? 'Start a mainnet investigation?' : 'Start daily mainnet research?',
			rows: [
				['Schedule', 'Daily for 14 days in Full Auto'],
				['First check', 'Within one minute'],
				['Access', investigate ? 'One study · Seven new UTC days' : 'Read-only, local data'],
			],
			warn: investigate
				? 'Forven will check daily and test one recurring paper issue, high paper turnover or a gap in live receipts or paper measurements. A short summary of evidence coverage, topics and study status may go to your configured model during scheduled Brain cycles. This adds no model calls or permission to place orders, promote strategies or change settings.'
				: 'Checks run locally without model calls. They cannot place orders, promote strategies or change settings.',
			cta: investigate ? 'Start investigations' : 'Start daily checks',
			run: () => request({ action: investigate ? 'investigate' : 'start', expected_version: version, start_context }),
		};
	}
</script>

{#if status}
	<section id="mainnet-research" tabindex="-1" aria-label="Mainnet research" class="min-w-0 rounded-md border border-sc-line bg-sc-panel px-3.5 py-3 text-[12px] text-sc-ink2">
		<div class="flex flex-wrap items-center justify-between gap-2">
			<div class="grid gap-1">
				<div class="flex flex-wrap items-center gap-2">
					<h2 class="text-[13px] font-medium text-sc-ink">Mainnet research</h2>
					<span class="rounded bg-sc-panel2 px-1.5 text-[11px]" role="status">
						{problem ? 'Status unknown' : stateLabel(status)}
					</span>
				</div>
				{#if problem}
					<p>{problem}</p>
				{:else if status.hold}
					<p>{status.hold}</p>
				{:else if status.active}
					<p class="text-sc-ink3">
						{status.last_check ? 'Last check ' + timestamp(status.last_check) : 'First check pending'}
						{#if !status.pending && status.next_check} · Next {timestamp(status.next_check)}{/if}
					</p>
				{:else}
					<p class="text-sc-ink3">Check live receipts and paper strategies daily.{#if status.investigating === false} Investigations also test a paper issue or evidence gap and brief Brain.{/if}</p>
				{/if}
			</div>
			<div class="flex flex-wrap items-center gap-2">
				{#if problem}
					<button type="button" class="terminal-button" disabled={busy} on:click={refresh}>Refresh status</button>
				{:else if canStop}
					{#if status.active}
						<button type="button" class="terminal-button" disabled={busy || status.pending} on:click={() => control('check')}>{status.pending ? 'Check pending' : 'Check now'}</button>
					{/if}
					<button type="button" class="terminal-button" disabled={busy} on:click={() => control('stop')}>Stop checks</button>
				{:else if !status.hold && status.start_context}
					<button type="button" class="terminal-button" disabled={busy} on:click={() => reviewStart()}>{status.investigating === false ? 'Observe only' : 'Start research'}</button>
					{#if status.investigating === false}
						<button type="button" class="terminal-button" disabled={busy} on:click={() => reviewStart(true)}>Investigate</button>
					{/if}
				{/if}
			</div>
		</div>
		{#if canStop && status.expires_at && !problem}
			<p class="mt-1 text-sc-ink3">{status.active ? (status.investigating ? 'One study · Scheduled Brain summaries' : 'Read-only') : 'Checks suspended'} · {discovery?.enabled && status.active ? 'Rolling checks' : 'Expires ' + timestamp(status.expires_at)}</p>
		{/if}
		{#if !problem && (discovery?.enabled || canEnable || (status.investigating && discovery))}
			<div class="mt-2 flex flex-wrap items-center justify-between gap-2 border-t border-sc-line pt-2">
				<div class="min-w-0 flex-1 basis-56 [overflow-wrap:anywhere]">
					<h3 class="font-medium text-sc-ink">Strategy discovery · {discovery?.enabled ? (status.active ? 'On' : 'Suspended') : 'Off'}</h3>
					{#if discovery}
						<p>{[label(discovery.state), discovery.detail].filter(Boolean).join(' · ')}</p>
						{#if discovery.enabled}
							<p class="text-sc-ink3">{[
								discovery.model,
								discovery.next_check && 'Next ' + timestamp(discovery.next_check),
								discovery.expires_at && 'Discovery expires ' + timestamp(discovery.expires_at),
							].filter(Boolean).join(' · ')}</p>
						{/if}
						{#if discovery.task_id != null || discovery.tokens != null || discovery.estimated_microusd != null}
							<p class="text-sc-ink3">
								{#if discovery.task_id != null}Task {discovery.task_id} · {/if}
								Tokens {count(discovery.tokens)} · Estimated cost {money(discovery.estimated_microusd)}
							</p>
						{/if}
					{/if}
				</div>
				{#if discovery?.enabled}
					<button type="button" class="terminal-button" disabled={busy} on:click={() => control('disarm')}>Disable discovery</button>
				{:else if canEnable}
					<button type="button" class="terminal-button" disabled={busy} on:click={reviewDiscovery}>Enable discovery</button>
				{/if}
			</div>
		{/if}
		{#if !controlsOnly && status.report && !problem}
			{#if status.report.study}
				<MainnetStudyDetails study={status.report.study} current={status.active && status.investigating === true} />
			{/if}
			<details class="mt-2 border-t border-sc-line pt-2">
				<summary class="cursor-pointer text-sc-ink">
					View evidence · {status.report.findings.length} {status.report.findings.length === 1 ? 'finding' : 'findings'}
				</summary>
				<details class="mt-2 text-sc-ink3">
					<summary class="cursor-pointer">How coverage is measured</summary>
					<div class="mt-1 grid gap-1">
						<p>Only closes matched to the same mainnet wallet at entry and exit count toward coverage. Verification uses local ledger receipts. The trading desk may also use archived receipts.</p>
						<p>Each check covers up to 200,000 ledger rows, 8,192 live rows, 512 matched closes and 64 paper strategies. The limits for signal data and receipts are 32 MiB and 8 MiB respectively.</p>
						<p>Missing or oversized inputs can leave counts unconfirmed. A report shows up to 10 findings. An empty sample cannot establish complete coverage.</p>
					</div>
				</details>
				{#each [status.report, status.previous] as report, index}
					{#if report}
						<div class="mt-3 grid gap-1 [overflow-wrap:anywhere]">
							<h3 class="font-medium text-sc-ink">{index ? 'Previous' : 'Latest'} · {timestamp(report.start)} – {timestamp(report.end)}</h3>
							<p class="text-sc-ink3">Verified live closes {count(report.live_verified)} · Unverified live closes {count(report.live_unverified)} · Paper strategies {count(report.paper_members)}</p>
							{#if index && report.study}
								<MainnetStudyDetails study={report.study} />
							{/if}
							{#each report.findings as finding}
								<div class="mt-1 rounded bg-sc-panel2 px-3 py-2">
									<h4 class="font-medium text-sc-ink">{finding.title}{#if finding.repeated} <span class="text-sc-ink3">· Repeated</span>{/if}</h4>
									<p>{finding.evidence}</p>
									<p class="mt-1 text-sc-ink3">Suggested next step · {finding.action}</p>
								</div>
							{:else}
								<p>No findings for this period.</p>
							{/each}
						</div>
					{/if}
				{/each}
			</details>
		{/if}
	</section>
	{#if confirm}
		<DeskConfirmDialog spec={confirm} {busy} on:cancel={() => (confirm = null)} on:confirm={confirm.run} />
	{/if}
{:else if controlsOnly && problem}
	<p role="status">{problem} <button type="button" class="terminal-button" disabled={busy} on:click={refresh}>Refresh status</button></p>
{/if}
