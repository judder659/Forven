<script lang="ts">
	import { onMount, onDestroy } from 'svelte';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';
	import { dialogFocus } from '$lib/utils/dialogFocus';
	import {
		getBrainDecision,
		type BrainDecisionDetail,
		type BrainDecisionLinkedTask
	} from '$lib/api/brain';

	export let decisionId: number;
	export let onClose: () => void;

	let detail: BrainDecisionDetail | null = null;
	let loading = true;
	let error = '';
	let decisionExpanded = false;
	let rawActionExpanded = false;
	let copied = false;
	let copyFailed = false;
	let requestRevision = 0;
	let copyTimer: ReturnType<typeof setTimeout> | null = null;

	interface ParsedToolCall {
		name: string;
		summary: string;
	}

	function parseActionSummary(raw: string | null | undefined): {
		toolCalls: ParsedToolCall[];
		note: string | null;
	} {
		if (!raw) return { toolCalls: [], note: null };
		try {
			const parsed = JSON.parse(raw) as Record<string, unknown>;
			if (parsed && typeof parsed === 'object') {
				const calls: ParsedToolCall[] = [];
				if (Array.isArray(parsed.tool_calls)) {
					for (const item of parsed.tool_calls) {
						if (typeof item === 'string') {
							calls.push({ name: item, summary: '' });
						} else if (item && typeof item === 'object') {
							const obj = item as Record<string, unknown>;
							const name = String(obj.name ?? obj.tool ?? obj.function ?? 'tool_call');
							const args = obj.arguments ?? obj.args ?? obj.input;
							let summary = '';
							if (typeof args === 'string') summary = args;
							else if (args && typeof args === 'object') summary = JSON.stringify(args);
							if (summary.length > 140) summary = `${summary.slice(0, 140)}…`;
							calls.push({ name, summary });
						}
					}
				}
				const note =
					typeof parsed.summary === 'string'
						? parsed.summary
						: typeof parsed.message === 'string'
							? parsed.message
							: null;
				return { toolCalls: calls, note };
			}
		} catch {
			return { toolCalls: [], note: raw };
		}
		return { toolCalls: [], note: null };
	}

	function parseDecisionReasoning(decision: unknown): {
		actionType: string | null;
		reasoning: string | null;
	} {
		if (!decision || typeof decision !== 'object') {
			return { actionType: null, reasoning: null };
		}
		const obj = decision as Record<string, unknown>;
		const actionType = typeof obj.action_type === 'string' ? obj.action_type : null;
		const reasoning =
			typeof obj.reasoning === 'string'
				? obj.reasoning
				: typeof obj.rationale === 'string'
					? obj.rationale
					: typeof obj.summary === 'string'
						? obj.summary
						: null;
		return { actionType, reasoning };
	}

	function totalLinkedCost(tasks: BrainDecisionLinkedTask[]): number {
		return tasks.reduce((acc, t) => acc + (typeof t.cost_usd === 'number' ? t.cost_usd : 0), 0);
	}

	function deepLink(id: number): string {
		const url = new URL(window.location.href);
		url.searchParams.set('tab', 'decisions');
		url.searchParams.set('d_id', String(id));
		return url.toString();
	}

	async function copyLink() {
		const link = deepLink(decisionId);
		copyFailed = false;
		try {
			await navigator.clipboard.writeText(link);
		} catch {
			const ta = document.createElement('textarea');
			ta.value = link;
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
		copied = !copyFailed;
		if (copyTimer) clearTimeout(copyTimer);
		copyTimer = setTimeout(() => {
			copied = false;
		}, 2000);
	}

	async function load(id: number) {
		const request = ++requestRevision;
		loading = true;
		error = '';
		decisionExpanded = false;
		rawActionExpanded = false;
		try {
			const updated = await getBrainDecision(id);
			if (request === requestRevision) detail = updated;
		} catch (e) {
			if (request !== requestRevision) return;
			error = e instanceof Error ? e.message : String(e);
			detail = null;
		} finally {
			if (request === requestRevision) loading = false;
		}
	}

	function formatTimestamp(value: string | null | undefined): string {
		if (!value) return '—';
		const dt = new Date(value);
		return Number.isNaN(dt.getTime()) ? value : dt.toLocaleString();
	}

	function strategyLink(task: BrainDecisionLinkedTask): string | null {
		return task.strategy_id ? `/lab/strategy/${encodeURIComponent(task.strategy_id)}` : null;
	}

	const SECTION_TITLE = 'm-0 mb-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3';
	const BLOCK =
		'm-0 max-h-[360px] overflow-y-auto whitespace-pre-wrap break-words rounded-md border border-sc-line bg-sc-panel p-2.5 font-plex-mono text-[12px] leading-relaxed text-sc-ink';
	const CHIP =
		'rounded border border-sc-line2 bg-sc-raise px-1.5 py-px font-plex-cond text-[10.5px] font-medium uppercase tracking-[0.06em] text-sc-ink2';
	const DT = 'font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3';

	function handleEsc(e: KeyboardEvent) {
		if (e.key === 'Escape') onClose();
	}

	$: void load(decisionId);
	$: parsedAction = parseActionSummary(detail?.action_taken);
	$: parsedDecision = parseDecisionReasoning(detail?.decision);
	$: linkedCost = detail ? totalLinkedCost(detail.linked_tasks) : 0;

	onMount(() => {
		document.addEventListener('keydown', handleEsc);
	});

	onDestroy(() => {
		requestRevision += 1;
		document.removeEventListener('keydown', handleEsc);
		if (copyTimer) clearTimeout(copyTimer);
	});
</script>

<button type="button" class="fixed inset-0 z-[1000] cursor-pointer border-0 bg-black/70 p-0" on:click={onClose} aria-label="Close drawer"></button>

<div
	use:dialogFocus
	class="fixed right-0 top-0 z-[1001] flex h-dvh w-full flex-col border-sc-line bg-sc-bg shadow-2xl sm:max-w-[640px] sm:border-l"
	role="dialog"
	aria-modal="true"
	aria-label="Decision detail"
	tabindex="-1"
>
	<header class="flex items-start justify-between gap-4 border-b border-sc-line bg-sc-panel px-5 py-4">
		<div class="min-w-0">
			<span class="block font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Decision</span>
			<h2 class="m-0 font-plex-mono text-[18px] font-semibold text-sc-ink">
				{detail?.cycle_id ? `${detail.cycle_id} (#${decisionId})` : `#${decisionId}`}
			</h2>
		</div>
		<div class="flex shrink-0 items-center gap-1.5">
			<button
				type="button"
				class="whitespace-nowrap rounded-md border border-sc-line2 px-2.5 py-1 text-[12px] text-sc-ink2 transition-colors hover:border-sc-ink hover:text-sc-ink"
				on:click={copyLink}
				title="Copy a shareable link to this decision"
			>
				{copied ? 'Copied' : 'Copy link'}
			</button>
			<button
				type="button"
				class="rounded-md border border-sc-line2 px-2 py-1 text-[12px] leading-none text-sc-ink2 transition-colors hover:border-sc-ink hover:text-sc-ink"
				on:click={onClose}
				aria-label="Close">×</button
			>
		</div>
	</header>

	{#if copyFailed}
		<p role="alert" class="m-0 border-b border-sc-line px-5 py-2 text-xs text-sc-ink">Clipboard unavailable. Copy the link from the address bar.</p>
	{/if}
	<div class="flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto px-5 py-4 [overflow-wrap:anywhere]">
		{#if loading}
			<div class="text-[13px] text-sc-ink3">Loading…</div>
		{:else if error}
			<div class="rounded-md border border-[#e5574f]/40 bg-[#e5574f]/10 px-3 py-2 text-[12.5px] text-[#f2956f]" role="alert">
				<strong class="font-medium">Failed to load decision:</strong>
				{error}
				<button type="button" class="ml-2 underline" on:click={() => void load(decisionId)}>Retry</button>
			</div>
		{:else if detail}
			<dl class="m-0 grid grid-cols-1 gap-x-4 gap-y-1.5 rounded-md border border-sc-line bg-sc-panel px-3.5 py-3 text-[13px] sm:grid-cols-[120px_minmax(0,1fr)]">
				<dt class={DT}>Cycle</dt>
				<dd class="m-0 break-all font-plex-mono text-[12.5px] text-sc-ink">{detail.cycle_id ?? '—'}</dd>
				<dt class={DT}>Created</dt>
				<dd class="m-0 text-sc-ink">{formatTimestamp(detail.created_at)}</dd>
				<dt class={DT}>Outcome</dt>
				<dd class="m-0 text-sc-ink">{(detail.outcome_display ?? detail.outcome_observed ?? 'pending').replace('_', ' ')}{detail.outcome_at ? ` @ ${formatTimestamp(detail.outcome_at)}` : ''}</dd>
				{#if parsedDecision.actionType}
					<dt class={DT}>Action type</dt>
					<dd class="m-0 font-plex-mono text-[12.5px] text-sc-ink">{parsedDecision.actionType}</dd>
				{/if}
				{#if linkedCost > 0}
					<dt class={DT}>Linked cost</dt>
					<dd class="m-0 font-plex-mono text-[12.5px] text-sc-ink">${linkedCost.toFixed(4)}</dd>
				{/if}
				<dt class={DT}>Prompt hash</dt>
				<dd class="m-0 break-all font-plex-mono text-[12px] text-sc-ink3">{detail.prompt_hash ?? '—'}</dd>
			</dl>

			{#if parsedDecision.reasoning}
				<section>
					<h3 class={SECTION_TITLE}>Reasoning</h3>
					<p class="m-0 whitespace-pre-wrap break-words rounded-md border border-sc-line bg-sc-panel p-3 text-[13px] leading-relaxed text-sc-ink">
						{parsedDecision.reasoning}
					</p>
				</section>
			{/if}

			{#if parsedAction.toolCalls.length > 0 || parsedAction.note}
				<section>
					<h3 class={SECTION_TITLE}>
						Actions taken ({parsedAction.toolCalls.length} {parsedAction.toolCalls.length === 1 ? 'tool call' : 'tool calls'})
					</h3>
					{#if parsedAction.note}
						<p class="m-0 mb-2 whitespace-pre-wrap break-words rounded-md border border-sc-line bg-sc-panel p-2.5 text-[12.5px] leading-relaxed text-sc-ink2">
							{parsedAction.note}
						</p>
					{/if}
					{#if parsedAction.toolCalls.length > 0}
						<ul class="m-0 flex list-none flex-col gap-1.5 p-0">
							{#each parsedAction.toolCalls as call, idx (idx)}
								<li class="rounded-md border border-sc-line bg-sc-panel px-3 py-2 text-[12px]">
									<span class="font-plex-mono font-medium text-sc-ink">{call.name}</span>
									{#if call.summary}
										<div class="mt-0.5 break-all font-plex-mono text-[11.5px] text-sc-ink3">{call.summary}</div>
									{/if}
								</li>
							{/each}
						</ul>
					{/if}
				</section>
			{/if}

			<section>
				<h3 class={SECTION_TITLE}>Situation</h3>
				<pre class={BLOCK}>{detail.situation_summary ?? ''}</pre>
			</section>

			<section>
				<h3 class={SECTION_TITLE}>Linked tasks ({detail.linked_tasks.length})</h3>
				{#if detail.linked_tasks.length === 0}
					<p class="m-0 text-[12.5px] text-sc-ink3">This decision did not start any tasks.</p>
				{:else}
					<ul class="m-0 flex list-none flex-col gap-2 p-0">
						{#each detail.linked_tasks as task (task.id)}
							<li class="rounded-md border border-sc-line bg-sc-panel px-3 py-2">
								<div class="mb-1.5 flex flex-wrap items-center gap-2">
									<a class="font-plex-mono text-[12px] text-sc-ink2 transition-colors hover:text-sc-ink hover:underline" href={taskHref(task, `/brain?tab=decisions&d_id=${decisionId}`)}>{task.display_id || taskDisplayId(task.id)}</a>
									<span class={CHIP}>{task.type ?? '—'}</span>
									<span class={CHIP}>{task.status ?? '—'}</span>
									{#if task.strategy_id}
										<a class="font-plex-mono text-[12px] text-sc-ink transition-colors hover:underline sm:ml-auto" href={strategyLink(task)}>
											{task.strategy_id}
										</a>
									{/if}
								</div>
								<div class="flex flex-wrap gap-x-4 gap-y-1 text-[11.5px] text-sc-ink2">
									<span class="text-sc-ink">{task.title ?? ''}</span>
									{#if task.cost_usd != null}
										<span class="font-plex-mono">${task.cost_usd.toFixed(4)}</span>
									{/if}
									{#if task.provider}
										<span class="font-plex-mono">{task.provider}:{task.model_id ?? '—'}</span>
									{/if}
									<span class="text-sc-ink3">{formatTimestamp(task.created_at)}</span>
								</div>
							</li>
						{/each}
					</ul>
				{/if}
			</section>

			<section class="border-t border-sc-line pt-3">
				<div class="flex flex-col gap-3">
					<div>
						<h3 class={SECTION_TITLE}>
							<button
								type="button"
								class="cursor-pointer border-0 bg-transparent p-0 font-[inherit] uppercase tracking-[inherit] text-sc-ink3 transition-colors hover:text-sc-ink"
								on:click={() => (decisionExpanded = !decisionExpanded)}
							>
								Raw Decision JSON {decisionExpanded ? '▾' : '▸'}
							</button>
						</h3>
						{#if decisionExpanded}
							<pre class={BLOCK}>{JSON.stringify(detail.decision, null, 2)}</pre>
						{/if}
					</div>

					{#if detail.action_taken}
						<div>
							<h3 class={SECTION_TITLE}>
								<button
									type="button"
									class="cursor-pointer border-0 bg-transparent p-0 font-[inherit] uppercase tracking-[inherit] text-sc-ink3 transition-colors hover:text-sc-ink"
									on:click={() => (rawActionExpanded = !rawActionExpanded)}
								>
									Raw Action Payload {rawActionExpanded ? '▾' : '▸'}
								</button>
							</h3>
							{#if rawActionExpanded}
								<pre class={BLOCK}>{detail.action_taken}</pre>
							{/if}
						</div>
					{/if}
				</div>
			</section>
		{/if}
	</div>
</div>
