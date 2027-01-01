<script lang="ts">
	import GapQueue from './GapQueue.svelte';
	import { onMount } from 'svelte';
	import {
		cancelBrainMission, challengeBrainMission, getBrainMemory, getBrainMissions,
		type BrainMemoryItem, type BrainMemoryResponse, type BrainMissionsResponse, type BrainResearchMission,
	} from '$lib/api/brainMissions';
	import { ago, shortDateTime } from '$lib/utils/forge/time';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';
	import AgentAvatar from '../AgentAvatar.svelte';
	import AgentIcon from '../AgentIcon.svelte';
	import { accessDenied, label, missionHref } from './display';

	export let now: number;
	export let names: Record<string, string> = {};
	export let initialTab: 'missions' | 'memory' = 'missions';

	let tab: 'missions' | 'memory' | 'gaps' = initialTab;
	let gaps: GapQueue | undefined;
	let gapQuery = '';
	let data: BrainMissionsResponse | null = null;
	let memory: BrainMemoryResponse | null = null;
	let search = '';
	let query = '';
	let loadingMissions = false;
	let loadingMemory = false;
	let missionsRead = 0;
	let memoryRead = 0;
	let disposed = false;
	let cancellingId: string | null = null;
	let challengingId: string | null = null;
	let missionsError = '';
	let memoryError = '';
	let denied = false;
	$: loading = tab === 'missions' ? loadingMissions : tab === 'memory' && loadingMemory;

	const CATEGORY_LABELS: Record<string, string> = {
		portfolio_gap: 'Portfolio gap',
		correlation: 'Correlation',
		deterioration: 'Deterioration',
		regime_coverage: 'Regime coverage',
		data_audit: 'Data audit',
		hypothesis_test: 'Hypothesis test',
		risk_investigation: 'Risk investigation',
	};

	export async function refresh(): Promise<void> {
		if (tab === 'gaps') return gaps?.refresh();
		await refreshMissionLists();
	}

	async function refreshMissionLists(): Promise<void> {
		await Promise.all([readMissions(), readMemory()]);
	}

	function clearPrivateLists(): void {
		missionsRead++;
		memoryRead++;
		data = null;
		memory = null;
		loadingMissions = false;
		loadingMemory = false;
		denied = true;
	}

	async function readMissions(): Promise<void> {
		if (disposed || denied) return;
		const request = ++missionsRead;
		loadingMissions = true;
		try {
			const result = await getBrainMissions();
			if (request !== missionsRead) return;
			data = result;
			missionsError = '';
		} catch (err) {
			if (request !== missionsRead) return;
			if (accessDenied(err)) clearPrivateLists();
			else missionsError = 'Could not load Brain-initiated missions.';
		} finally {
			if (request === missionsRead) loadingMissions = false;
		}
	}

	async function readMemory(): Promise<void> {
		if (disposed || denied) return;
		const request = ++memoryRead;
		loadingMemory = true;
		try {
			const result = await getBrainMemory(query);
			if (request !== memoryRead) return;
			memory = result;
			memoryError = '';
		} catch (err) {
			if (request !== memoryRead) return;
			if (accessDenied(err)) clearPrivateLists();
			else memoryError = 'Could not search mission memory.';
		} finally {
			if (request === memoryRead) loadingMemory = false;
		}
	}

	function searchMemory(): void {
		query = search.trim();
		void readMemory();
	}

	async function handleCancel(mission: BrainResearchMission): Promise<void> {
		if (cancellingId || loadingMissions || missionsError) return;
		cancellingId = mission.id;
		try {
			await cancelBrainMission(mission.id);
			await readMissions();
		} catch {
			missionsError = 'Could not cancel mission. Refresh to check its latest state.';
		} finally {
			cancellingId = null;
		}
	}

	async function handleChallenge(item: BrainMemoryItem): Promise<void> {
		if (challengingId || loadingMemory || memoryError) return;
		challengingId = item.mission_id;
		try {
			await challengeBrainMission(item.mission_id);
			await refreshMissionLists();
		} catch {
			await refreshMissionLists();
			const status = memory?.items.find((entry) => entry.mission_id === item.mission_id)?.skeptic_status;
			if (!status || status === 'pending') memoryError = 'Could not run Skeptic challenge on this mission.';
		} finally {
			challengingId = null;
		}
	}

	function categoryLabel(category: string): string {
		return CATEGORY_LABELS[category] ?? label(category);
	}

	function scopeLabel(item: { target_symbol: string | null; target_timeframe: string | null }): string {
		const parts = [item.target_symbol, item.target_timeframe].filter(Boolean);
		return parts.length ? parts.join(' · ') : 'Portfolio-wide';
	}

	function skepticLabel(status: BrainMemoryItem['skeptic_status']): string {
		if (status === 'reviewed') return 'Skeptic · Reviewed';
		if (status === 'concern') return 'Skeptic · Concern';
		if (status === 'pending') return 'Skeptic · Awaiting review';
		if (status === 'running') return 'Skeptic · Running';
		if (status === 'retrying') return 'Skeptic · Retry pending';
		if (status === 'failed') return 'Skeptic · Failed';
		return 'Skeptic · N/A';
	}

	onMount(() => {
		void refresh();
		const timer = setInterval(() => {
			if (tab !== 'memory' || loadingMemory || challengingId || document.hidden) return;
			if (memory?.items.some((item) => ['pending', 'running', 'retrying'].includes(item.skeptic_status)
				|| (item.verdict === 'blocked' && !item.revisit?.child_id && !item.revisit?.stopped)
				|| ['waiting', 'pending', 'running', 'open'].includes(item.brain_feedback?.status ?? ''))) {
				void readMemory();
			}
		}, 15_000);
		return () => {
			disposed = true;
			missionsRead++;
			memoryRead++;
			clearInterval(timer);
		};
	});
</script>

{#if !denied}
	<section class="brain-missions" aria-label="Autonomous Brain missions" data-testid="brain-missions-panel">
		<header class="section-head">
			<div class="title-group">
				<span class="symbol"><AgentIcon name="missions" size={17} /></span>
				<h3>Brain-initiated missions</h3>
				{#if data}
					<span class="capacity" title="Active missions and launches since midnight UTC">
						{data.active_count}/{data.max_concurrent} active · {data.daily_used} launched today
					</span>
				{/if}
			</div>
			<div class="head-actions">
				<div class="tabs" role="tablist" aria-label="Brain mission views">
					<button type="button" role="tab" aria-selected={tab === 'missions'} class:selected={tab === 'missions'} on:click={() => tab = 'missions'}>
						Missions{#if data} ({data.missions.length}){/if}
					</button>
					<button type="button" role="tab" aria-selected={tab === 'memory'} class:selected={tab === 'memory'} on:click={() => tab = 'memory'}>
						Knowledge base{#if memory} ({memory.total}){/if}
					</button>
					<button type="button" role="tab" aria-selected={tab === 'gaps'} class:selected={tab === 'gaps'} on:click={() => { gapQuery = ''; tab = 'gaps'; }}>
						Data gaps
					</button>
				</div>
				<button type="button" class="refresh-btn" disabled={loading} on:click={() => void refresh()}>
					{loading ? 'Refreshing…' : 'Refresh'}
				</button>
			</div>
		</header>

		{#if tab === 'gaps'}
			<GapQueue bind:this={gaps} initialQuery={gapQuery} />
		{:else if tab === 'missions'}
			{#if missionsError}<p class="notice" role="status">{missionsError}</p>{/if}
			{#if !data}
				{#if !missionsError}<p class="empty">Loading Brain missions…</p>{/if}
			{:else if data.missions.length === 0}
				<p class="empty">
					No ad-hoc Brain missions launched yet. In Full Auto, Brain can open up to {data.max_concurrent} concurrent investigations on any market, correlation cluster, or portfolio weakness during its cycles.
				</p>
			{:else}
				<div class="grid">
					{#each data.missions as mission (mission.id)}
						<article class="card" class:active={mission.state === 'active'}>
							<div class="card-top">
								<span class="pill">{categoryLabel(mission.category)}</span>
								<span class="scope">{scopeLabel(mission)}</span>
								<span class="state" data-state={mission.state}>{label(mission.state)}</span>
							</div>
							<h4>{mission.title}</h4>
							<p class="objective">{mission.conclusion || mission.objective}</p>
							<details>
								<summary>Hypothesis &amp; disproof</summary>
								<dl>
									<dt>Objective</dt><dd>{mission.objective}</dd>
									<dt>Hypothesis</dt><dd>{mission.hypothesis}</dd>
									<dt>Disproof</dt><dd>{mission.disproof}</dd>
								</dl>
							</details>
							<div class="card-foot">
								<span class="assignee">
									<AgentAvatar id={mission.assigned_agent} size={20} />
									{names[mission.assigned_agent] ?? mission.assigned_agent}
								</span>
								{#if mission.task_id != null}
									<a class="task-link" href={taskHref({ id: mission.task_id }, missionHref())}>
										{taskDisplayId(mission.task_id)}{#if mission.task_status} · {label(mission.task_status)}{/if} ↗
									</a>
								{/if}
								<time datetime={mission.created_at} title={shortDateTime(mission.created_at)}>
									{ago(mission.created_at, now)}
								</time>
								{#if mission.state === 'active'}
									<button
										type="button"
										class="cancel-btn"
										disabled={cancellingId !== null || loadingMissions || !!missionsError}
										on:click={() => void handleCancel(mission)}
									>
										{cancellingId === mission.id ? 'Cancelling…' : 'Cancel'}
									</button>
								{/if}
							</div>
						</article>
					{/each}
				</div>
			{/if}
		{:else}
			{#if memoryError}<p class="notice" role="status">{memoryError}</p>{/if}
			<form class="search-bar" on:submit|preventDefault={searchMemory}>
				<input
					type="search"
					bind:value={search}
					placeholder="Search institutional memory (e.g. ETH, correlation, funding, contradicted)…"
					aria-label="Search mission knowledge base"
				/>
				<button type="submit" class="refresh-btn" disabled={loadingMemory}>Search</button>
			</form>
			<p class="review-hint">In Full Auto, the AI Skeptic reviews completed and inconclusive findings. Blocked means required evidence was unavailable. Inconclusive means the evidence did not settle the question.</p>
			{#if !memory}
				{#if !memoryError}<p class="empty">Loading mission knowledge base…</p>{/if}
			{:else if memory.items.length === 0}
				<p class="empty">
					{query.trim() ? 'No recorded findings match that query.' : 'Closed Brain missions are automatically indexed here (including negative and contradicted results) so agents compound knowledge over time.'}
				</p>
			{:else}
				<div class="grid">
					{#each memory.items as item (item.mission_id)}
						<article class="card">
							<div class="card-top">
								<span class="pill">{categoryLabel(item.category)}</span>
								<span class="scope">{scopeLabel(item)}</span>
								<span class="state" data-state={item.verdict}>{label(item.verdict)}</span>
							</div>
							<h4>{item.title}</h4>
							{#if item.revisit?.continued_task_id && item.revisit.stopped}
								<p class="objective">{item.revisit.stopped}</p>
								<details>
									<summary>Original block</summary>
									<p class="objective">{item.conclusion}</p>
								</details>
							{:else}
								<p class="objective">{item.conclusion}</p>
							{/if}
							{#if item.skeptic_status === 'failed' || item.skeptic_status === 'retrying'}
								<p class="skeptic-note" data-skeptic={item.skeptic_status}>
									No AI verdict received. {item.skeptic_status === 'retrying' ? 'Full Auto will retry once.' : 'Check the reviewer connection and budget settings before retrying.'}
								</p>
							{:else if item.skeptic_notes}
								<p class="skeptic-note" data-skeptic={item.skeptic_status}>
									<strong>{skepticLabel(item.skeptic_status)}{#if item.skeptic_model} ({item.skeptic_model}){/if}:</strong>
									{item.skeptic_notes}
								</p>
							{/if}
							{#if item.data_gap_ids?.length}
								<div class="brain-feedback">
									Recorded data gaps
									{#each item.data_gap_ids as gapId}
										<button class="refresh-btn" type="button" on:click={() => { gapQuery = gapId; tab = 'gaps'; }}>{gapId} ↗</button>
									{/each}
								</div>
							{/if}
							{#if item.revisit}
								{@const revisit = item.revisit}
								<div class="brain-feedback">
									{#if revisit.previous_id}
										<span>Revisit of {revisit.previous_id}</span>
									{/if}
									{#if revisit.continued_task_id}
										<a class="task-link" href={taskHref({ id: revisit.continued_task_id }, missionHref())}>
											Audit continued in {taskDisplayId(revisit.continued_task_id)} ↗
										</a>
									{:else if revisit.child_id && revisit.task_id}
										<a class="task-link" href={taskHref({ id: revisit.task_id }, missionHref())}>
											Automatic revisit {taskDisplayId(revisit.task_id)} ↗
										</a>
									{:else if revisit.waiting}
										<span>Watching for evidence · {revisit.waiting}</span>
									{:else if revisit.stopped}
										<span>Automatic revisit stopped · {revisit.stopped}</span>
									{/if}
									{#if revisit.source}<span>Evidence source · {revisit.source}</span>{/if}
								</div>
							{/if}
							{#if item.brain_feedback}
								{@const feedback = item.brain_feedback}
								<div class="brain-feedback">
									{#if feedback.decision_id && feedback.answer}
										<a class="task-link" href={`/brain?tab=decisions&d_id=${feedback.decision_id}`}>Brain decision #{feedback.decision_id} ↗</a>
										<strong>{label(feedback.answer.disposition)}</strong>
										<p>{feedback.answer.effect}</p>
										<details>
											<summary>Reason and next check</summary>
											<p>{feedback.answer.reason}</p>
											<p>{feedback.answer.next_step}</p>
											{#if feedback.answer.evidence_source}
												<p>Evidence source · {feedback.answer.evidence_source}</p>
											{/if}
											{#if feedback.previous_id}
												<a class="task-link" href={`/brain?tab=decisions&d_id=${feedback.previous_id}`}>Earlier decision #{feedback.previous_id} ↗</a>
											{/if}
										</details>
									{/if}
									{#if feedback.status === 'open'}
										<span class="open-question">Evidence still needed</span>
									{:else if feedback.status !== 'addressed'}
										<span>Brain {feedback.decision_id ? 'follow-up' : 'decision'} · {label(feedback.status)}</span>
									{/if}
									{#each feedback.evidence ?? [] as check (check.id)}
										<p>
											{#if check.display_id || check.task_id != null}
												<a class="task-link" href={taskHref({ id: check.task_id, display_id: check.display_id }, missionHref())}>
													Evidence {check.display_id || taskDisplayId(check.task_id)} ↗
												</a>
											{:else}
												<span>Evidence</span>
											{/if}
											· {names[check.assigned_agent] ?? label(check.assigned_agent)} ·
											{#if check.state === 'active'}
												{label(check.status ?? check.state)}
											{:else if !['completed', 'inconclusive'].includes(check.state) || check.decision_id}
												{label(check.state)}
											{:else if ['concern', 'reviewed'].includes(check.skeptic_status ?? '')}
												Awaiting Brain reassessment
											{:else}
												Skeptic · {label(check.skeptic_status ?? 'pending')}
											{/if}
										</p>
									{/each}
									{#if feedback.waiting}
										<p>Evidence request · {feedback.waiting}</p>
									{:else if feedback.stopped}
										<p>No further automatic checks planned.</p>
									{/if}
								</div>
							{/if}
							<div class="card-foot">
								<span class="skeptic-badge" data-skeptic={item.skeptic_status}>{skepticLabel(item.skeptic_status)}</span>
								{#if item.task_id != null}
									<a class="task-link" href={taskHref({ id: item.task_id }, missionHref())}>
										{taskDisplayId(item.task_id)} ↗
									</a>
								{/if}
								{#if item.skeptic_status === 'pending' || item.skeptic_status === 'failed' || item.skeptic_status === 'retrying'}
									<button
										type="button"
										class="challenge-btn"
										disabled={challengingId !== null || loadingMemory || !!memoryError}
										on:click={() => void handleChallenge(item)}
									>
										{challengingId === item.mission_id ? 'Challenging…' : item.skeptic_status === 'pending' ? 'Run Skeptic check' : 'Retry Skeptic check'}
									</button>
								{/if}
							</div>
						</article>
					{/each}
				</div>
			{/if}
		{/if}
	</section>
{/if}

<style>
	.brain-missions {
		display: grid;
		gap: 12px;
		padding: 16px;
		border-radius: 14px;
		border: 1px solid #253146;
		background: #0e1622;
		color: #a4b5cc;
		font-size: 13px;
	}
	.section-head, .title-group, .head-actions, .tabs, .card-top, .card-foot, .assignee, .search-bar {
		display: flex;
		align-items: center;
		flex-wrap: wrap;
		gap: 8px;
	}
	.section-head { justify-content: space-between; }
	.symbol { color: #74caff; display: inline-flex; }
	h3 { margin: 0; font-size: 15px; font-weight: 600; color: #edf4ff; }
	.capacity {
		border: 1px solid #2b3c54;
		border-radius: 6px;
		background: #132137;
		padding: 2px 7px;
		font-size: 11.5px;
		color: #9dc9ff;
	}
	.tabs {
		background: #0b121c;
		border: 1px solid #223047;
		border-radius: 8px;
		padding: 2px;
		gap: 2px;
	}
	.tabs button {
		border: 0;
		background: transparent;
		color: #8399b6;
		border-radius: 6px;
		padding: 4px 9px;
		font-size: 12px;
	}
	.tabs button.selected {
		background: #182940;
		color: #edf4ff;
	}
	.refresh-btn, .cancel-btn, .challenge-btn {
		border: 1px solid #2b3c54;
		background: #111c2c;
		color: #c3d6ef;
		border-radius: 8px;
		padding: 4px 10px;
		font-size: 12px;
	}
	.refresh-btn:hover, .cancel-btn:hover, .challenge-btn:hover { background: #1c304b; color: #edf4ff; }
	.cancel-btn { margin-left: auto; border-color: #5b323b; color: #f3a6b1; }
	.cancel-btn:hover { background: #2c1820; color: #ffd4da; }
	.challenge-btn { margin-left: auto; border-color: #365678; color: #9dc9ff; }
	.search-bar input {
		flex: 1 1 240px;
		min-width: 0;
		background: #0b121c;
		border: 1px solid #25344b;
		border-radius: 8px;
		padding: 6px 10px;
		color: #edf4ff;
		font-size: 12.5px;
	}
	.notice { margin: 0; color: #e7b24a; }
	.empty { margin: 0; color: #7f94b0; }
	.grid {
		display: grid;
		gap: 12px;
		grid-template-columns: repeat(auto-fill, minmax(min(100%, 310px), 1fr));
	}
	.card {
		display: flex;
		flex-direction: column;
		gap: 8px;
		min-width: 0;
		overflow: hidden;
		padding: 14px;
		border-radius: 12px;
		border: 1px solid #223047;
		background: #101a29;
	}
	.card.active {
		border-color: #2f557a;
		background: radial-gradient(ellipse at top left, rgba(116, 202, 255, 0.08), transparent 65%), #101a29;
	}
	.pill {
		font-size: 11px;
		padding: 2px 7px;
		border-radius: 6px;
		background: #17253a;
		color: #9dc9ff;
	}
	.scope { font-size: 11.5px; color: #8399b6; }
	.state {
		margin-left: auto;
		font-size: 11.5px;
		font-weight: 500;
		color: #9bb0cb;
	}
	.state[data-state='active'] { color: #60dfc3; }
	.state[data-state='completed'] { color: #74caff; }
	.state[data-state='contradicted'] { color: #e7b24a; }
	.state[data-state='blocked'], .state[data-state='cancelled'] { color: #f39aa6; }
	h4 { margin: 0; font-size: 14px; font-weight: 600; color: #edf4ff; }
	.objective { margin: 0; color: #b9c8dc; overflow-wrap: anywhere; }
	.review-hint { margin: 0; color: #a4b5cc; font-size: 12px; }
	.brain-feedback { display: flex; flex-wrap: wrap; gap: 6px 10px; font-size: 12px; color: #b9c8dc; overflow-wrap: anywhere; }
	.brain-feedback :is(p, details) { margin: 0; width: 100%; }
	.brain-feedback details p { margin: 6px 0; }
	.open-question { color: #e7b24a; }
	.skeptic-note {
		margin: 0;
		padding: 8px 10px;
		border-radius: 8px;
		background: #0b131f;
		border-left: 2px solid #74caff;
		font-size: 12px;
		color: #c3d5ec;
	}
	.skeptic-note[data-skeptic='concern'] { border-left-color: #e7b24a; }
	.skeptic-badge { font-size: 11.5px; color: #8399b6; }
	.skeptic-badge[data-skeptic='reviewed'] { color: #60dfc3; }
	.skeptic-badge[data-skeptic='concern'] { color: #e7b24a; }
	.skeptic-badge[data-skeptic='failed'] { color: #ff9d98; }
	.skeptic-badge[data-skeptic='retrying'] { color: #e7b24a; }
	.skeptic-badge[data-skeptic='running'],
	.skeptic-badge[data-skeptic='pending'] { color: #9dc9ff; }
	details summary { cursor: pointer; font-size: 12px; color: #8dbfff; }
	dl { margin: 6px 0 0; display: grid; gap: 4px; font-size: 12px; }
	dt { color: #7f94b0; font-weight: 500; }
	dd { margin: 0 0 4px; color: #c7d5e8; }
	.card-foot {
		margin-top: auto;
		padding-top: 8px;
		border-top: 1px solid #1d2a3d;
		font-size: 12px;
		color: #8399b6;
	}
	.task-link { color: #8dbfff; text-decoration: none; }
	.task-link:hover { text-decoration: underline; }
</style>
