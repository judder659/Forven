<script lang="ts">
	import type { TaskContainer, TaskAuditEvent, TaskTranscriptMessage } from '$lib/api/lifecycle';
	import { runStatusLabel, missionOwned, label } from '$lib/components/agents/missions/display';
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import { providerLabel } from '$lib/utils/agentsHub/agents';
	import { plural } from '$lib/utils/agentsHub/format';
	import { parseUtc, shortDateTime } from '$lib/utils/forge/time';
	import { taskDisplayId } from '$lib/utils/navigationLinks';
	import { agentLabel, duration, lastStep, resultText, taskCost, text, toolDuration, toolName, type ToolCall } from './taskSummary';
	import TaskAssignment from './TaskAssignment.svelte';

	export let task: TaskContainer;
	export let auditLog: TaskAuditEvent[];
	export let toolCalls: ToolCall[];
	export let transcript: TaskTranscriptMessage[];
	export let now: number;
	export let navigate: (tab: string, toolIndex?: number) => void;

	let expanded = false;
	$: status = runStatusLabel(task.status);
	$: active = status === 'running';
	$: failed = ['failed', 'blocked', 'error', 'rejected'].includes(status);
	$: response = resultText(task);
	$: problem = text(task.error) || (failed && text(auditLog.at(-1)?.reason)) || '';
	$: strategyId = text(task.strategy_display_id) || text(task.strategy_id);
	$: budget = taskCost(task);
	$: pending = Array.isArray(task.pending_call_ids) ? task.pending_call_ids : [];
	$: provider = text(task.provider) || text(task.model);
	$: model = text(task.model_id);
	$: truncated = Number(task.truncation_count ?? task.tool_truncation_count ?? 0);
	$: decisionId = Number(task.brain_decision_id);
	$: step = lastStep(toolCalls, transcript);
	$: recent = toolCalls.map((call, index) => ({ call, index })).slice(-4).reverse();
	$: events = [
		{ name: 'Created', at: task.created_at },
		{ name: 'Started', at: task.started_at },
		{ name: 'Retry scheduled', at: task.retry_at },
		{ name: 'Ended', at: task.completed_at },
	].filter(event => parseUtc(event.at) !== null).sort((a, b) => parseUtc(a.at)! - parseUtc(b.at)!);
</script>

<div class="overview" data-testid="task-overview">
	<div class="content">
		{#if problem || failed}
			<section class="panel problem">
				<div class="row">
					<h2>{status === 'blocked' ? 'What blocked this run' : 'Run issue'}</h2>
					{#if auditLog.length}<button type="button" on:click={() => navigate('audit')}>Inspect audit log →</button>{/if}
				</div>
				<p class="copy">{problem || 'No reason was recorded.'}</p>
			</section>
		{/if}

		{#if response || text(task.decision) || text(task.feedback)}
			<section class="panel result" aria-label="Task result">
				<div class="row">
					<h2>{active ? 'Latest output' : 'Result'}</h2>
					<button type="button" on:click={() => navigate('data')}>Run data →</button>
				</div>
				{#if response}
					<p class="copy">{expanded || response.length <= 850 ? response : response.slice(0, 850) + '…'}</p>
					{#if response.length > 850}
						<button class="mt-2" type="button" aria-expanded={expanded} on:click={() => expanded = !expanded}>{expanded ? 'Show less' : 'Read full response'}</button>
					{/if}
				{/if}
				{#if text(task.decision)}<p class="copy"><b>Decision</b> · {text(task.decision)}</p>{/if}
				{#if text(task.feedback)}<p class="copy"><b>Feedback</b> · {text(task.feedback)}</p>{/if}
			</section>
		{:else if task.output_data && !active}
			<button type="button" class="panel row" on:click={() => navigate('data')}>View structured output <AgentIcon name="chevron" /></button>
		{/if}

		<TaskAssignment {task} />

		<section class="panel" aria-label="Recent activity">
			<div class="row">
				<h2>Recent activity</h2>
				{#if toolCalls.length}
					<button type="button" on:click={() => navigate('tools')}>View {plural(toolCalls.length, 'tool call')} →</button>
				{/if}
			</div>
			{#if active && step}<p class="current">{step}</p>{/if}
			{#each recent as { call, index } (index)}
				<button type="button" class="call" on:click={() => navigate('tools', index)}>
					<span class="index">#{index + 1}</span>
					<span class="min-w-0">
						<strong>{toolName(call)}</strong>
						{#if text(call.error) || text(call.output_summary)}
							<span class="preview" class:bad={!!call.error}>{text(call.error) || text(call.output_summary)}</span>
						{/if}
					</span>
					<span class="time">{toolDuration(call.duration_ms) || shortDateTime(call.created_at)}</span>
					<AgentIcon name="chevron" size={14} />
				</button>
			{:else}
				{#if !transcript.length && !auditLog.length}
					<p class="empty">{active ? 'Waiting for the first recorded step.' : 'No activity recorded for this run.'}</p>
				{/if}
			{/each}
			{#if transcript.length || auditLog.length}
				<div class="foot">
					{#if transcript.length}<button type="button" on:click={() => navigate('transcript')}>Transcript · {plural(transcript.length, 'message')} →</button>{/if}
					{#if auditLog.length}<button type="button" on:click={() => navigate('audit')}>Audit log · {plural(auditLog.length, 'event')} →</button>{/if}
				</div>
			{/if}
		</section>
	</div>

	<aside class="content" aria-label="Task details">
		{#if strategyId || (Number.isSafeInteger(decisionId) && decisionId > 0)}
			<section class="panel links">
				<h2>Related records</h2>
				{#if strategyId}
					<a href={'/lab/strategy/' + encodeURIComponent(strategyId)}>
						<span>{strategyId} · {task.strategy_name || 'View strategy'}{#if task.strategy_stage}<small>{label(task.strategy_stage)}</small>{/if}</span>
						<AgentIcon name="chevron" size={15} />
					</a>
				{/if}
				{#if Number.isSafeInteger(decisionId) && decisionId > 0}
					<a href={'/brain?tab=decisions&d_id=' + decisionId}>Brain decision #{decisionId}<AgentIcon name="chevron" size={15} /></a>
				{/if}
			</section>
		{/if}
		<section class="panel">
			<div class="row">
				<h2>Run details</h2>
				<button type="button" on:click={() => navigate('data')}>All fields →</button>
			</div>
			<dl>
				{#if task.assigned_by}<dt>Assigned by</dt><dd>{agentLabel(task.assigned_by)}</dd>{/if}
				{#if model || provider}<dt>Model</dt><dd>{model}{#if provider}<small>{providerLabel(provider)}</small>{/if}</dd>{/if}
				{#if typeof task.total_tokens === 'number'}<dt>Tokens</dt><dd>{task.total_tokens.toLocaleString('en-US')}</dd>{/if}
				<dt>Cost</dt><dd>{budget}</dd>
				{#if truncated > 0}
					<dt>Truncated</dt><dd><a href={'/diagnostics?task=' + encodeURIComponent(task.display_id || taskDisplayId(task.id))}>{plural(truncated, 'tool result')} ↗</a></dd>
				{/if}
			</dl>
			{#if pending.length}
				<details open={!active} class:unresolved={!active}>
					<summary>{plural(pending.length, 'pending receipt')}</summary>
					<p>{missionOwned(task) ? 'Check these pending receipts in Missions. Do not restart the run.' : 'Check these calls against provider receipts before retrying.'} {pending.join(', ')}</p>
				</details>
			{/if}
		</section>
		{#if events.length}
			<section class="panel">
				<div class="row">
					<h2>Timeline <span class="zone">Local time</span></h2>
					{#if task.started_at && (task.completed_at || active)}
						<strong class:live={active}>{duration(task.started_at, task.completed_at || now)}</strong>
					{/if}
				</div>
				<ol>
					{#each events as event}
						<li><span>{event.name}</span><time title={new Date(parseUtc(event.at)!).toLocaleString()}>{shortDateTime(event.at)}</time></li>
					{/each}
				</ol>
			</section>
		{/if}
	</aside>
</div>

<style>
	.overview { display: grid; grid-template-columns: minmax(0, 2.2fr) minmax(285px, 1fr); gap: 16px; }
	.content { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
	.panel { padding: 18px 20px; color: #a4b5cc; background: linear-gradient(125deg,#111a28,#0e1622); border-radius: 14px; border: 1px solid #253146; font-size: 13px; }
	.row, .links a, li, .foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
	.row, .foot { flex-wrap: wrap; }
	h2 { color: #e9f1fe; font-weight: 600; font-size: 16px; letter-spacing: -.02em; }
	button, a { font-weight: 500; color: #8dbfff; text-align: left; }
	button:hover, a:hover { color: #d3e7ff; }
	.copy { margin: 12px 0 0; white-space: pre-wrap; line-height: 1.65; font-size: 14px; color: #d1ddec; }
	.problem { border-color: #62424a; background: #211a25; }
	.problem h2, .bad { color: #ffa9ac; }
	.problem .copy { max-height: 230px; overflow: auto; }
	.current, .empty { margin: 10px 0; }
	.current { color: #8bdccf; }
	.call { display: grid; align-items: center; width: 100%; grid-template-columns: auto minmax(0,1fr) auto auto; gap: 12px; border-top: 1px solid #233044; color: #a4b5cc; padding: 12px 0; font-weight: 400; }
	.call:first-of-type, .foot:first-of-type { margin-top: 12px; }
	.call strong { color: #e9f1fe; font-size: 14px; font-weight: 500; }
	.call:hover strong { color: #8dbfff; }
	.index { color: #95bdfa; background: #19273d; min-width: 31px; padding: 4px; text-align: center; border-radius: 7px; font-size: 12px; }
	.preview { display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; margin-top: 3px; font-size: 12.5px; }
	.time, .zone { font-size: 12px; }
	.zone { margin-left: 4px; font-weight: 400; color: #a4b5cc; }
	.foot { border-top: 1px solid #253146; padding-top: 12px; }
	.links a { margin-top: 10px; }
	dl { margin: 14px 0 0; display: grid; gap: 12px 15px; grid-template-columns: auto minmax(0, 1fr); }
	dd, strong { text-align: right; font-weight: 500; color: #dee8f8; }
	small { display: block; font-size: 12px; color: #a4b5cc; }
	details { margin-top: 14px; padding-top: 11px; border-top: 1px solid #253146; }
	details p { margin: 8px 0 0; font-size: 12px; }
	summary { cursor: pointer; }
	.unresolved summary { color: #ffcb88; }
	.live { color: #63dcc2; }
	ol { margin: 14px 0 0; padding: 0; }
	li { position: relative; padding: 0 0 16px 18px; color: #d4e0f2; }
	li:last-child { padding-bottom: 0; }
	li::before { content: ''; position: absolute; top: 6px; left: 0; border-radius: 50%; width: 7px; height: 7px; background: #89b6fd; }
	li:not(:last-child)::after { content: ''; position: absolute; background: #324362; top: 13px; bottom: -6px; left: 3px; width: 1px; }
	time { color: #a4b5cc; font-size: 12px; }
	@media (max-width: 900px) {
		.overview { grid-template-columns: minmax(0,1fr); }
		.panel { padding: 15px; }
		.call { gap: 8px; }
	}
	@media (max-width: 520px) {
		.call { grid-template-columns: auto minmax(0,1fr) auto; }
		.call .time { grid-column: 2; }
		.call :global(svg) { grid-area: 1/3; }
	}
</style>
