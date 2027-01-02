<script lang="ts">
	import { onMount, onDestroy } from 'svelte';
	import { getBrainDecision, type BrainDecisionDetail, type BrainDecisionLinkedTask } from '$lib/api/brain';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';
	import { dialogFocus } from '$lib/utils/dialogFocus';
	import { parseUtc } from '$lib/utils/forge/time';
	import { label, runStatusLabel } from '../agents/missions/display';
	import AgentAvatar from '../agents/AgentAvatar.svelte';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { agentLabel } from '../tasks/taskSummary';
	import BrainResearchQuestions from './BrainResearchQuestions.svelte';
	import { decisionEvidence } from './decisionEvidence';

	export let decisionId: number;
	export let onClose: () => void;
	export let returnTo: string | undefined = undefined;

	let detail: BrainDecisionDetail | null = null;
	let loading = true;
	let error = '';
	let expanded = false;
	let copied = false;
	let copyFailed = false;
	let requestRevision = 0;
	let copyTimer: ReturnType<typeof setTimeout> | null = null;
	let summary: HTMLElement;
	let tasks: HTMLElement;
	let actions: HTMLElement;
	let record: HTMLElement;

	function linkedResearchId(row: BrainDecisionDetail | null, id: number): string | null {
		if (row?.id !== id || !row.decision || typeof row.decision !== 'object') return null;
		const key = (row.decision as Record<string, unknown>).decision_id;
		return typeof key === 'string' && /^[a-f0-9]{32}$/.test(key) && row.cycle_id === 'research-' + key ? key : null;
	}

	function decisionFields(decision: unknown) {
		const row = decision && typeof decision === 'object' ? decision as Record<string, unknown> : {};
		const text = (key: string) => typeof row[key] === 'string' ? row[key].trim() : '';
		return {
			reason: text('reasoning') || text('rationale') || text('summary'),
			source: text('source'),
			action: text('action_type') || text('decision'),
			observations: Array.isArray(row.observations) ? row.observations.filter((item): item is string => typeof item === 'string') : []
		};
	}

	// A partial subtotal should never read as the cost of the whole cycle.
	function linkedCost(rows: BrainDecisionLinkedTask[]): string {
		const priced = rows.filter(t => t.cost_usd != null);
		if (!priced.length) return '';
		const known = priced.reduce((sum, task) => sum + (task.cost_usd ?? 0), 0);
		return '$' + known.toFixed(4) + (priced.length === rows.length ? ' recorded' : ' across ' + priced.length + ' priced');
	}

	function formatTimestamp(value: string | null | undefined): string {
		const ts = parseUtc(value);
		return ts === null ? '—' : new Date(ts).toLocaleString();
	}

	function jump(section: HTMLElement) {
		section.focus({ preventScroll: true });
		section.scrollIntoView?.({ block: 'start' });
	}

	async function copyLink() {
		const request = requestRevision;
		const url = new URL(window.location.href);
		url.searchParams.set('tab', 'decisions');
		url.searchParams.set('d_id', String(decisionId));
		copyFailed = false;
		try {
			await navigator.clipboard.writeText(url.toString());
		} catch {
			if (request !== requestRevision) return;
			const ta = document.createElement('textarea');
			ta.value = url.toString();
			ta.style.position = 'fixed';
			ta.style.opacity = '0';
			document.body.appendChild(ta);
			ta.select();
			try {
				copyFailed = !document.execCommand('copy');
			} catch {
				copyFailed = true;
			}
			document.body.removeChild(ta);
		}
		if (request !== requestRevision) return;
		copied = !copyFailed;
		if (copyTimer) clearTimeout(copyTimer);
		copyTimer = setTimeout(() => { copied = false; }, 2000);
	}

	async function load(id: number) {
		const request = ++requestRevision;
		loading = true;
		detail = null;
		error = '';
		expanded = copied = copyFailed = false;
		try {
			const updated = await getBrainDecision(id);
			if (request !== requestRevision) return;
			if (updated?.id !== id || !Array.isArray(updated.linked_tasks)) throw new Error('Decision record unavailable.');
			detail = updated;
		} catch (e) {
			if (request !== requestRevision) return;
			error = e instanceof Error ? e.message : String(e);
		} finally {
			if (request === requestRevision) loading = false;
		}
	}

	function handleEsc(e: KeyboardEvent) {
		if (e.key === 'Escape') onClose();
	}

	$: void load(decisionId);
	$: researchId = linkedResearchId(detail, decisionId);
	$: evidence = decisionEvidence(detail?.action_taken);
	$: decision = decisionFields(detail?.decision);
	$: context = detail?.situation_summary?.trim() ?? '';
	$: lead = evidence.response || decision.reason || context;
	$: outcome = detail?.outcome_display || detail?.outcome_observed || 'pending';
	$: cost = linkedCost(detail?.linked_tasks ?? []);

	onMount(() => { document.addEventListener('keydown', handleEsc); });
	onDestroy(() => {
		requestRevision += 1;
		document.removeEventListener('keydown', handleEsc);
		if (copyTimer) clearTimeout(copyTimer);
	});
</script>

<button type="button" class="fixed inset-0 z-[1000] cursor-pointer border-0 bg-black/70 p-0" on:click={onClose} aria-label="Close drawer"></button>

<div use:dialogFocus class="drawer" role="dialog" aria-modal="true" aria-label="Decision detail" tabindex="-1">
	<header>
		<div class="row">
			<AgentAvatar id="brain" size={34} />
			<h2>{researchId ? 'Research' : 'Decision'} #{decisionId}</h2>
			<button class="copy" type="button" on:click={copyLink} title="Copy a shareable link to this decision">
				{copied ? 'Copied' : 'Copy link'}
			</button>
			<button type="button" on:click={onClose} aria-label="Close"><AgentIcon name="close" /></button>
		</div>
		{#if copyFailed}
			<p role="alert">Clipboard unavailable. Copy the link from the address bar.</p>
		{/if}
		{#if detail}
			<nav aria-label="Decision sections">
				<button type="button" on:click={() => jump(summary)}>Summary</button>
				{#if detail.linked_tasks.length}
					<button type="button" on:click={() => jump(tasks)}>Tasks <span>{detail.linked_tasks.length}</span></button>
				{/if}
				{#if evidence.actions.length}
					<button type="button" on:click={() => jump(actions)}>{evidence.toolCalls ? 'Tools' : 'Actions'} <span>{evidence.actions.length}</span></button>
				{/if}
				<button type="button" on:click={() => jump(record)}>Record</button>
			</nav>
		{/if}
	</header>

	<div class="body">
		{#if loading}
			<p role="status">Loading decision…</p>
		{:else if error}
			<p role="alert">Failed to load decision. {error} <button type="button" on:click={() => void load(decisionId)}>Retry</button></p>
		{:else if detail}
			<section class="card" bind:this={summary} aria-label="Decision summary" tabindex="-1">
				<div class="row">
					<h3>{researchId ? 'Research question' : evidence.response ? 'Brain response' : decision.reason ? 'Reasoning' : 'Situation'}</h3>
					{#if !researchId}<span class="badge" data-status={outcome}>{label(outcome)}</span>{/if}
				</div>
				<div class="meta">
					{#if decision.source}<span>{label(decision.source)}</span>{/if}
					{#if decision.action}<span>{label(decision.action)}</span>{/if}
					<time>{formatTimestamp(detail.created_at)}</time>
				</div>
				{#if lead}
					<p class="lead">{!expanded && lead.length > 650 ? lead.slice(0, 650) + '…' : lead}</p>
					{#if lead.length > 650}
						<button type="button" aria-expanded={expanded} on:click={() => expanded = !expanded}>{expanded ? 'Show less' : 'Read more'}</button>
					{/if}
				{:else}
					<p>No summary recorded for this decision.</p>
				{/if}
				{#if context && context !== lead}
					<details>
						<summary>What prompted this cycle?</summary>
						<p>{context}</p>
					</details>
				{/if}
				{#if decision.reason && decision.reason !== lead}
					<details><summary>Reasoning</summary><p>{decision.reason}</p></details>
				{/if}
				{#if decision.observations.length}
					<details>
						<summary>Observations ({decision.observations.length})</summary>
						{#each decision.observations as observation}<p>{observation}</p>{/each}
					</details>
				{/if}
			</section>

			{#if researchId}
				{#key researchId}
					<BrainResearchQuestions {researchId} brainId={decisionId} initialStatus={detail.outcome_display} />
				{/key}
			{/if}

			{#if detail.linked_tasks.length}
				<section class="card" bind:this={tasks} aria-label="Linked tasks" tabindex="-1">
					<div class="row">
						<h3>Linked tasks <span>{detail.linked_tasks.length}</span></h3>
						{#if cost}<span class="cost">{cost}</span>{/if}
					</div>
					{#each detail.linked_tasks as task (task.id)}
						{@const id = task.display_id || taskDisplayId(task.id)}
						<div class="task">
							<AgentAvatar id={task.agent_id || ''} size={32} />
							<div class="min-w-0">
								<div class="row">
									<a href={taskHref(task, returnTo ?? `/brain?tab=decisions&d_id=${decisionId}`)} aria-label={id} title={task.title || id}>
										<strong>{task.title || (task.type && label(task.type)) || id}</strong>
										<span>{id}</span>
									</a>
									{#if task.status}<span class="badge" data-status={task.status}>{label(runStatusLabel(task.status))}</span>{/if}
								</div>
								<div class="meta">
									<span>{agentLabel(task.agent_id)}</span>
									{#if task.type}<span>{label(task.type)}</span>{/if}
									{#if task.strategy_id}<a href={'/lab/strategy/' + encodeURIComponent(task.strategy_id)}>{task.strategy_id}</a>{/if}
								</div>
								<details class="run">
									<summary>Run details</summary>
									<dl>
										<dt>Created</dt><dd>{formatTimestamp(task.created_at)}</dd>
										{#if task.completed_at}<dt>Completed</dt><dd>{formatTimestamp(task.completed_at)}</dd>{/if}
										{#if task.provider || task.model_id}<dt>Model</dt><dd>{[task.provider, task.model_id].filter(Boolean).join(' · ')}</dd>{/if}
										<dt>Cost</dt><dd>{task.cost_usd == null ? 'Unavailable' : '$' + task.cost_usd.toFixed(4)}</dd>
									</dl>
								</details>
							</div>
						</div>
					{/each}
				</section>
			{:else}
				<p class="empty">{researchId ? 'No direct Brain tasks. Check the research record for mission work.' : 'No tasks linked to this decision.'}</p>
			{/if}

			{#if evidence.actions.length}
				<section class="card" bind:this={actions} aria-label="Actions taken" tabindex="-1">
					<h3>{evidence.toolCalls ? 'Tool calls' : 'Actions taken'} <span>{evidence.actions.length}</span></h3>
					{#each evidence.actions as action, i}
						<details class="action">
							<summary>
								<span class="step">#{i + 1}</span> {action.name}
								{#if action.summary}<span class="preview">{action.summary}</span>{/if}
							</summary>
							<pre>{action.details || action.name}</pre>
						</details>
					{/each}
				</section>
			{/if}

			<section class="card" bind:this={record} aria-label="Decision record" tabindex="-1">
				<h3>Decision record</h3>
				<dl>
					<dt>Cycle</dt><dd>{detail.cycle_id || '—'}</dd>
					{#if detail.outcome_at}<dt>Outcome at</dt><dd>{formatTimestamp(detail.outcome_at)}</dd>{/if}
					{#if detail.prompt_hash}<dt>Prompt hash</dt><dd class="font-mono">{detail.prompt_hash}</dd>{/if}
				</dl>
				<details>
					<summary>Raw Decision JSON</summary>
					<pre>{detail.decision == null ? detail.decision_json || 'null' : JSON.stringify(detail.decision, null, 2)}</pre>
				</details>
				{#if detail.action_taken}
					<details>
						<summary>Raw Action Payload{detail.action_taken.endsWith('…[truncated]') ? ' · Truncated' : ''}</summary>
						<pre>{detail.action_taken}</pre>
					</details>
				{/if}
			</section>
		{/if}
	</div>
</div>

<style>
	.drawer {
		position: fixed;
		inset: 0 0 0 auto;
		z-index: 1001;
		width: min(100%, 690px);
		height: 100dvh;
		display: flex;
		flex-direction: column;
		background: #0b111b;
		border-left: 1px solid #253146;
		color: #a4b5cc;
		box-shadow: -18px 0 72px #0005;
		font-size: 13px;
		line-height: 1.55;
		font-variant-numeric: tabular-nums;
		overflow-wrap: anywhere;
		--pad: clamp(12px, 3vw, 20px);
	}
	header { padding: 16px var(--pad); border-bottom: 1px solid #253146; background: #101824; }
	.row, nav, .meta { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
	h2, h3, strong { margin: 0; font-size: 16px; color: #e9f1fe; font-weight: 600; }
	h2 { flex: 1; min-width: 72px; font-size: 18px; letter-spacing: -.015em; }
	strong { font-size: 14px; font-weight: 500; }
	a, button, summary { cursor: pointer; color: #8dbfff; }
	a:hover, button:hover, summary:hover, a:hover strong { color: #c5dfff; }
	header .row button { display: flex; align-items: center; padding: 0 9px; height: 34px; color: #d1def1; border: 1px solid #2c3e58; border-radius: 8px; }
	header .row button:hover { background: #1b2b42; }
	nav { margin: 10px 0 -8px; gap: 6px 20px; }
	nav button { padding: 5px 0; }
	h3 span, nav span, .step { font-size: 11px; font-weight: 500; padding: 2px 6px; margin-left: 3px; border-radius: 5px; color: #b0c5e2; background: #1c2a40; }
	.body { min-height: 0; overflow-y: auto; overscroll-behavior: contain; padding: var(--pad); scroll-padding-top: var(--pad); }
	.body > :global(* + *) { margin-top: 14px; }
	.card { border-radius: 14px; background: #101824; border: 1px solid #253146; padding: var(--pad); }
	.card:first-child { background: linear-gradient(135deg, #142135, #101824 72%); }
	.meta { gap: 3px 12px; margin-top: 4px; font-size: 12px; }
	.lead, details p { white-space: pre-wrap; margin-top: 12px; font-size: 14px; line-height: 1.65; color: #dbe7f9; }
	.lead + button, [role=alert] { margin-top: 8px; }
	.badge { color: #9dc9ff; padding: 2px 8px; border-radius: 6px; background: color-mix(in srgb, currentColor 10%, transparent); font-size: 12px; }
	.badge:is([data-status=success],[data-status=done],[data-status=reviewed]) { color: #6be2bd; }
	.badge:is([data-status=failed],[data-status=failure],[data-status=timed_out]) { color: #ffa5a9; }
	.badge:is([data-status=blocked],[data-status=mixed]) { color: #ffd090; }
	details, .task { border-top: 1px solid #253146; margin-top: 12px; padding-top: 12px; }
	.task { display: grid; grid-template-columns: auto minmax(0,1fr); gap: 10px; }
	.task .row { justify-content: space-between; }
	.task a span { margin-left: 4px; font-size: 12px; }
	.cost, .run { font-size: 12px; }
	.cost { margin-left: auto; }
	.run { margin-top: 5px; border: 0; padding: 0; }
	.empty { padding: 0 4px; }
	dl { display: grid; gap: 7px 12px; grid-template-columns: auto minmax(0, 1fr); margin-top: 10px; }
	dd { color: #d5e3f7; }
	.action summary { color: #e2edff; font-size: 14px; }
	.step { margin: 0 5px 0 0; }
	.preview { display: block; margin: 4px 0 0 18px; font-size: 13px; color: #a4b5cc; }
	pre { margin-top: 10px; white-space: pre-wrap; overflow-wrap: anywhere; overflow: auto; max-height: 45vh; background: #0a111d; padding: 12px; border-radius: 8px; font-size: 12px; color: #d9e6fa; }
	@media (max-width: 460px) {
		nav { gap: 2px 12px; font-size: 12px; }
		nav span { display: none; }
		h2 { font-size: 16px; }
		.task { gap: 8px; --agent-avatar-size: 26px; }
		.row { gap: 6px; }
	}
</style>
