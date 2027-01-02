<script lang="ts">
	import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
	import AgentIcon from '../AgentIcon.svelte';
	import MainnetStudyDetails from '../MainnetStudyDetails.svelte';
	import { count, timestamp } from './display';

	export let research: MainnetResearchStatus;

	// Tie the selection to a specific cutoff. A rolling refresh must never
	// silently substitute another report for the one being inspected.
	let selectedEnd: string | null = null;
	$: previous = !!research.previous && selectedEnd === research.previous.end;
	$: report = previous ? research.previous : research.report;
	$: study = report?.study;

	function destination(key: string) {
		if (key === 'paper:risk') return { url: '/risk', label: 'Risk' };
		if (key === 'paper:turnover') return { url: '/pipeline', label: 'Operations' };
		if (key.startsWith('paper:')) return { url: '/paper-trades', label: 'Paper trades' };
		if (key.startsWith('live:')) return { url: '/live-trades', label: 'Live trades' };
		return null;
	}
</script>

{#if research.enabled && (report || research.active)}
	<section class="findings min-w-0 rounded-[14px] border border-[#253146] px-4" aria-label="Findings and recommendations">
		<header class="flex flex-wrap items-center justify-between gap-2 py-4">
			<h2 class="flex flex-wrap items-center gap-2 text-base font-semibold tracking-[-.02em]">
				Findings &amp; recommendations
				{#if report}<span class="rounded-md bg-[#839fc522] px-1.5 text-[11px] leading-[18px]">{report.findings.length}</span>{/if}
			</h2>
			{#if research.previous && research.report}
				<div class="switch flex gap-1 rounded-lg border border-[#253146] bg-[#0b121e] p-0.5" role="group" aria-label="Research report">
					<button type="button" aria-pressed={!previous} on:click={() => selectedEnd = null}>Latest</button>
					<button type="button" aria-pressed={previous} on:click={() => selectedEnd = research.previous?.end ?? null}>Previous</button>
				</div>
			{/if}
		</header>

		{#if report}
			<div class="sample flex flex-wrap items-center gap-x-5 gap-y-1 rounded-lg px-3 py-2 text-xs">
				<span class="mr-auto flex items-center gap-1.5" title={timestamp(report.start) + ' – ' + timestamp(report.end)}>
					<AgentIcon name="schedules" size={14} />
					{previous ? 'Previous' : 'Latest'} cutoff · {timestamp(report.end)}
				</span>
				<span>Verified closes <b>{count(report.live_verified)}</b></span>
				<span>Unverified closes <b>{count(report.live_unverified)}</b></span>
				<span>Paper strategies <b>{count(report.paper_members)}</b></span>
			</div>
			{#if study && study.state !== 'waiting'}
				<div class="my-3 rounded-[10px] border border-[#304462] bg-[#142237] p-3">
					<div class="mb-1 flex flex-wrap items-center gap-2">
						<span class="text-xs text-[#8dbfff]">{study.state === 'unresolved' ? 'Inconclusive study' : 'Study result'}</span>
						<h3 class="font-semibold">{study.title}</h3>
					</div>
					<p>{study.conclusion}</p>
					<MainnetStudyDetails {study} />
				</div>
			{/if}
			{#key report.end}
				{#each report.findings as finding (finding.key)}
					{@const prior = !previous && research.previous?.findings.find(item => item.key === finding.key)}
					{@const link = destination(finding.key)}
					<details>
						<summary>
							<span class="topic">
								<span class="flex flex-wrap items-center gap-2 text-xs">
									<span class:live={finding.key.startsWith('live:')} class="source">
										{finding.key.startsWith('live:') ? 'Mainnet' : finding.key.startsWith('paper:') ? 'Paper' : 'Research'}
									</span>
									{#if finding.repeated}<span class="text-[#72dbcb]">Repeated across two weeks</span>{/if}
									{#if prior && prior.evidence !== finding.evidence}<span>Evidence changed</span>{/if}
								</span>
								<strong>{finding.title}</strong>
							</span>
							<span class="suggestion">
								<span class="text-xs text-[#9cafc9]">Suggested next step</span>
								<span>{finding.action}</span>
							</span>
							<span class="expand flex items-center gap-1 text-xs font-medium text-[#8dbfff]">Evidence <AgentIcon name="chevron" size={14} /></span>
						</summary>
						<div class:compare={!!prior} class="evidence mb-3 grid gap-2 rounded-[10px] bg-[#0b1421] p-3">
							<div>
								<h3 class="mb-0.5 text-xs">{previous ? 'Previous report' : 'Latest report'}</h3>
								<p>{finding.evidence}</p>
							</div>
							{#if prior}
								<div>
									<h3 class="mb-0.5 text-xs">Previous report</h3>
									<p>{prior.evidence}</p>
								</div>
							{/if}
							{#if link}
								<a class="col-span-full w-fit text-xs font-medium text-[#8dbfff] hover:underline" href={link.url}>Open {link.label} ↗</a>
							{/if}
						</div>
					</details>
				{:else}
					<p class="py-4">No findings in this report.</p>
				{/each}
			{/key}
			<p class="border-t border-[#253146] py-3 text-xs">
				Checks cover seven completed UTC days and up to ten findings. Live closes must match the same wallet at entry and exit.
			</p>
		{:else}
			<p class="pb-4">Findings will appear after the first completed check.</p>
		{/if}
	</section>
{/if}

<style>
	.findings {
		container: findings / inline-size;
		background: linear-gradient(125deg, #111a28, #0e1521);
		color: #a4b5cc;
		font-size: 13px;
		line-height: 1.5;
		overflow-wrap: anywhere;
	}
	h2, h3.font-semibold, strong, b { color: #e9f1fe; font-weight: 600; }
	.switch button { padding: 5px 11px; border-radius: 6px; font-size: 12px; font-weight: 500; }
	.switch button[aria-pressed=true] { background: #20304a; color: #e9f1fe; }
	.switch button:hover { color: #e9f1fe; }
	.sample { background: #0b1421; font-variant-numeric: tabular-nums; }
	.sample b { margin-left: 3px; }
	details + details { border-top: 1px solid #253146; }
	summary {
		display: grid;
		grid-template-columns: minmax(0, 4fr) minmax(0, 5fr) auto;
		align-items: center;
		gap: 18px;
		padding-block: 15px;
		cursor: pointer;
		list-style: none;
	}
	summary::-webkit-details-marker { display: none; }
	summary:hover strong { color: #a7ccff; }
	.topic, .suggestion { display: grid; gap: 4px; }
	.topic strong { font-size: 14px; }
	.source { color: #b9a4fa; }
	.source.live { color: #75caff; }
	.suggestion, .evidence p { color: #cfdaeb; }
	details[open] .expand :global(svg) { transform: rotate(90deg); }
	.evidence.compare { grid-template-columns: repeat(auto-fit, minmax(min(280px, 100%), 1fr)); }
	@container findings (max-width: 710px) {
		summary { grid-template-columns: 1fr; gap: 8px; }
		.topic, .suggestion { gap: 2px; }
		.sample { display: grid; grid-template-columns: 1fr; }
		.sample span:not(:first-child) { display: flex; justify-content: space-between; }
	}
</style>
