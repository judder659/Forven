<script lang="ts">
	/**
	 * Renderer for `task_approval` / `code_change` payloads
	 * (brain.py _queue task approvals):
	 *   { task_id, task_display_id, agent_id, task_type, strategy_id,
	 *     assigned_by?, priority? }
	 * The linked_task enrichment (title/status) rides on the approval row.
	 */
	import type { ApprovalRecord } from '$lib/api/forven';
	import { taskDisplayId as formatTaskDisplayId, taskHref } from '$lib/utils/navigationLinks';

	export let approval: ApprovalRecord;

	$: payload = (approval.payload ?? {}) as Record<string, unknown>;
	$: task = approval.linked_task ?? null;
	$: rawTaskId = payload.task_id ?? task?.id ?? null;
	$: explicitDisplayId = str(payload.task_display_id) || str(task?.display_id);
	$: taskDisplayId = explicitDisplayId || (rawTaskId != null && str(rawTaskId) ? formatTaskDisplayId(str(rawTaskId)) : '');
	$: taskLinkHref = taskDisplayId
		? taskHref({ id: str(rawTaskId) || taskDisplayId, display_id: explicitDisplayId || taskDisplayId }, '/agents')
		: '';
	$: agentId = str(payload.agent_id) || str(task?.agent_id);
	$: taskType = str(payload.task_type) || str(task?.type);
	$: strategyId = str(payload.strategy_id) || str(task?.strategy_id);
	$: assignedBy = str(payload.assigned_by);

	function str(value: unknown): string {
		return typeof value === 'string' ? value.trim() : value === null || value === undefined ? '' : String(value);
	}
</script>

<div class="card">
	<div class="row">
		{#if taskDisplayId && taskLinkHref}
			<a class="task-link" href={taskLinkHref}>{taskDisplayId}</a>
		{:else}
			<span class="task-link task-link--dead">No task reference</span>
		{/if}
		{#if taskType}<span class="tag">{taskType}</span>{/if}
		{#if agentId}<span class="tag" title="Assigned agent">{agentId}</span>{/if}
		{#if assignedBy}<span class="tag tag--muted" title="Assigned by">by {assignedBy}</span>{/if}
		{#if strategyId}
			<a class="tag tag--strategy" href={'/lab/strategy/' + encodeURIComponent(strategyId)}>{strategyId}</a>
		{/if}
	</div>
	{#if task?.title || task?.description}
		<p class="task-title">{task?.title || task?.description}</p>
	{/if}
	<details class="raw">
		<summary>Raw payload</summary>
		<pre>{JSON.stringify(payload, null, 2)}</pre>
	</details>
</div>

<style>
	.card {
		display: flex;
		flex-direction: column;
		gap: 0.5rem;
		padding: 0.75rem;
		border: 1px solid #1c2026;
		background: #0c0e11;
	}

	.row {
		display: flex;
		align-items: center;
		gap: 0.5rem;
		flex-wrap: wrap;
	}

	.task-link {
		font-family: 'IBM Plex Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
		font-size: 0.85rem;
		font-weight: 600;
		color: #eef1f5;
	}

	.task-link:hover {
		text-decoration: underline;
		color: #7dd3fc;
	}

	.task-link--dead {
		color: #747c88;
	}

	.tag {
		font-size: 0.625rem;
		text-transform: uppercase;
		letter-spacing: 0.12em;
		padding: 0.15rem 0.45rem;
		border: 1px solid #2a2f38;
		color: #aab1bc;
	}

	.tag--muted {
		color: #747c88;
	}

	.tag--strategy {
		font-family: 'IBM Plex Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
		text-transform: none;
		letter-spacing: 0;
		color: #7dd3fc;
		border-color: rgba(125, 211, 252, 0.3);
	}

	.tag--strategy:hover {
		text-decoration: underline;
	}

	.task-title {
		margin: 0;
		font-size: 0.8rem;
		color: #eef1f5;
	}

	.raw summary {
		font-size: 0.6875rem;
		color: #747c88;
		cursor: pointer;
		text-transform: uppercase;
		letter-spacing: 0.12em;
	}

	.raw pre {
		margin-top: 0.4rem;
		max-height: 200px;
		overflow: auto;
		border: 1px solid #1c2026;
		background: #07080a;
		padding: 0.5rem;
		font-size: 0.6875rem;
		color: #aab1bc;
		white-space: pre-wrap;
		word-break: break-word;
	}
</style>
