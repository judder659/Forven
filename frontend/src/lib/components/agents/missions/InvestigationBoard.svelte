<script lang="ts">
	import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
	import { shortDateTime } from '$lib/utils/forge/time';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';
	import AgentAvatar from '../AgentAvatar.svelte';
	import AgentIcon from '../AgentIcon.svelte';
	import MainnetStudyDetails from '../MainnetStudyDetails.svelte';
	import { mainnetRows } from '../activeMissions';
	import { count, label, missionHref, money, timestamp } from './display';

	export let research: MainnetResearchStatus;
	export let now: number;

	// The latest report can survive a stopped investigation. Only the current
	// grant can supply a running clock or a scheduled Brain summary.
	$: report = research.report;
	$: study = report?.study;
	$: rows = mainnetRows(research, now);
	$: checks = rows.find(row => row.kind === 'study');
	$: progress = checks?.progress;
	$: current = research.active && research.investigating === true && !research.hold;
	$: discovery = research.automation;
	$: scheduled = !!discovery?.enabled && current && discovery.state !== 'suspended';
	$: paper = study?.key.startsWith('paper:');
	$: status = research.hold ? 'On hold' : !research.active ? 'Saved' :
		study && !research.investigating ? 'Saved' : checks?.stage ?? 'Monitoring';
	$: discoveryStatus = research.hold ? 'On hold' : !discovery?.enabled ? 'Off' :
		!scheduled ? 'Suspended' : label(discovery.state);
</script>

{#if research.enabled && (research.active || report || discovery)}
	<section class="investigations" aria-label="Investigations" data-testid="investigation-board">
		<div class="cards" class:split={!!discovery}>
			<article class:paper aria-label={study ? 'Follow-up study' : 'Daily research checks'}>
				<header>
					<span class="symbol"><AgentIcon name={study ? 'missions' : 'tasks'} size={18} /></span>
					<span class="category">{paper ? 'Paper portfolio' : study ? 'Live receipts' : 'Daily checks'}</span>
					<span class="stage" class:muted={!research.active || !!research.hold}>{status}</span>
				</header>
				<h3>{study?.title || 'Live receipts and paper strategies'}</h3>
				{#if study}
					<p>{study.state === 'waiting' ? study.evidence : study.conclusion}</p>
					{#if progress}
						<div class="measurement">
							<div class="row">
								<span>{progress.done} of {progress.total} UTC days elapsed</span>
								<time datetime={study.due_at} title={timestamp(study.due_at)}>Due {shortDateTime(study.due_at)}</time>
							</div>
							<div class="week" aria-hidden="true">
								{#each Array(progress.total) as _, index}
									<span class:done={index < progress.done}></span>
								{/each}
							</div>
						</div>
					{:else if study.state !== 'waiting'}
						<p class="measurement">{study.evidence}</p>
					{/if}
				{:else}
					<p>Checks for missing trade records and recurring issues in the paper portfolio.</p>
					{#if report}
						<div class="measurement row">
							<span>Verified closes <strong>{count(report.live_verified)}</strong></span>
							<span>Unverified <strong>{count(report.live_unverified)}</strong></span>
							<span>Paper strategies <strong>{count(report.paper_members)}</strong></span>
						</div>
					{:else}
						<p class="measurement">Waiting for the first report.</p>
					{/if}
				{/if}
				<footer>
					<div class="row">
						{#if current}
							<a href="/agents?agent=brain" title="Open Brain’s profile"><AgentAvatar id="brain" size={23} /> Scheduled Brain brief</a>
						{:else}
							<span>Local research · Read only</span>
						{/if}
						{#if research.active && !research.hold && !research.pending && research.next_check}
							<time datetime={research.next_check} title={timestamp(research.next_check)}>Next check {shortDateTime(research.next_check)}</time>
						{:else if research.last_check}
							<time datetime={research.last_check} title={timestamp(research.last_check)}>Last check {shortDateTime(research.last_check)}</time>
						{/if}
					</div>
					{#if study?.options.length}
						<MainnetStudyDetails {study} {current} />
					{:else if study}
						<details>
							<summary>Study design and evidence</summary>
							<dl>
								<dt>Control</dt><dd>{study.control}</dd>
								<dt>Test</dt><dd>{study.test}</dd>
								<dt>Started</dt><dd>{timestamp(study.started_at)}</dd>
								<dt>Follow-up</dt><dd>{timestamp(study.due_at)}</dd>
								{#if study.state === 'waiting'}
									<dt>Last update</dt><dd>{study.conclusion}</dd>
								{/if}
							</dl>
						</details>
					{/if}
				</footer>
			</article>
			{#if discovery}
				<article class="discovery" aria-label="Strategy discovery">
					<header>
						<span class="symbol"><AgentIcon name="discoveries" size={18} /></span>
						<span class="category">Strategy discovery</span>
						<span class="stage" class:muted={!scheduled}>{discoveryStatus}</span>
					</header>
					<h3>Does a volume filter improve BTC pullback returns?</h3>
					<p>{discovery.detail}</p>
					<div class="measurement row">
						<span>BTC/USDT · 4h · Local data</span>
						{#if scheduled && discovery.next_check}
							<time datetime={discovery.next_check} title={timestamp(discovery.next_check)}>Next check {shortDateTime(discovery.next_check)}</time>
						{/if}
					</div>
					<footer>
						<div class="row">
							<span class="inline-flex min-w-0 items-center gap-2"><AgentAvatar id="@skeptic" size={23} /> Reviewer · {discovery.model || 'Model unavailable'}</span>
							{#if discovery.task_id != null}
								<a href={taskHref({ id: discovery.task_id }, missionHref())}>
									<AgentAvatar id="strategy-developer" size={23} /> Strategy Developer · {taskDisplayId(discovery.task_id)} ↗
								</a>
							{/if}
						</div>
						<details>
							<summary>Comparison and review</summary>
							<dl>
								<dt>Control</dt><dd>BTC pullbacks in sideways markets, without a volume filter.</dd>
								<dt>Test</dt><dd>Apply the filter to the same rule. Compare net returns at normal and doubled costs.</dd>
								<dt>Review</dt><dd>Only a favorable comparison with a clean independent review can enter strategy validation.</dd>
								{#if discovery.tokens != null || discovery.estimated_microusd != null}
									<dt>Last review</dt><dd>{count(discovery.tokens)} tokens · Estimated cost {money(discovery.estimated_microusd)}</dd>
								{/if}
								{#if scheduled && discovery.expires_at}
									<dt>Expires</dt><dd>{timestamp(discovery.expires_at)}</dd>
								{/if}
							</dl>
						</details>
					</footer>
				</article>
			{/if}
		</div>
	</section>
{/if}

<style>
	.investigations { container: investigations / inline-size; min-width: 0; }
	.cards { display: grid; gap: 14px; }
	@container investigations (min-width: 780px) {
		.cards.split { grid-template-columns: repeat(2, minmax(0, 1fr)); }
	}
	article {
		--accent: #74caff;
		display: flex;
		flex-direction: column;
		min-width: 0;
		padding: 18px;
		border-radius: 14px;
		border: 1px solid #253146;
		background: radial-gradient(ellipse at top left, color-mix(in srgb, var(--accent) 7%, transparent), transparent 65%), #0e1622;
		color: #a4b5cc;
		font-size: 13px;
		line-height: 1.55;
		overflow-wrap: anywhere;
		font-variant-numeric: tabular-nums;
	}
	article.paper { --accent: #be9cff; }
	article.discovery { --accent: #ffba73; }
	header, .row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
	.symbol, .stage { color: var(--accent); background: color-mix(in srgb, currentColor 9%, transparent); }
	.symbol { display: grid; place-items: center; width: 32px; height: 32px; border-radius: 9px; }
	.category { color: #c7d6e9; font-weight: 500; }
	.stage { font-weight: 500; margin-left: auto; padding: 3px 9px; border-radius: 7px; font-size: 12px; }
	.muted { color: #b8c5d7; }
	h3 { margin: 15px 0 5px; font-size: 18px; font-weight: 600; line-height: 1.3; color: #e9f1fe; letter-spacing: -.02em; }
	p { margin: 0; font-size: 14px; }
	.measurement { margin: 14px 0 16px; color: #c6d7ed; font-size: 13px; }
	.row { justify-content: space-between; gap: 6px 12px; }
	time { font-size: 12px; color: #a4b5cc; }
	.week { display: flex; gap: 4px; margin-top: 7px; }
	.week span { flex: 1; height: 5px; background: #26364d; border-radius: 3px; }
	.week .done { background: var(--accent); }
	footer { margin-top: auto; padding-top: 13px; border-top: 1px solid #253146; font-size: 12.5px; }
	a { display: inline-flex; align-items: center; gap: 8px; color: #bfd4f1; }
	details { margin-top: 10px; }
	summary { cursor: pointer; color: #8dbfff; }
	a:hover, summary:hover { text-decoration: underline; text-underline-offset: 3px; }
	dl { display: grid; grid-template-columns: auto minmax(0,1fr); gap: 8px 12px; padding-top: 12px; }
	dd { color: #d7e5f8; }
	@container investigations (max-width: 460px) {
		article { padding: 14px; }
		h3 { font-size: 16px; }
		dl { grid-template-columns: 1fr; gap: 4px; }
		dd { margin-bottom: 6px; }
	}
</style>
