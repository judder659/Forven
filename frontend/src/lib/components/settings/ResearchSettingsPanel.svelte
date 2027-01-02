<script lang="ts">
	import { createEventDispatcher } from 'svelte';

	import type { ResearchSettings } from '$lib/api';

	export let draft: ResearchSettings;
	export let saving = false;
	export let onsave: ((event: CustomEvent<ResearchSettings>) => void) | undefined = undefined;

	const SOURCE_TYPE_OPTIONS = [
		'reddit',
		'youtube',
		'blog',
		'github',
		'forum',
		'book',
		'paper',
	] as const;
	const KNOWN_SOURCE_TYPES = new Set<string>(SOURCE_TYPE_OPTIONS);

	const dispatch = createEventDispatcher<{
		save: ResearchSettings;
	}>();

	const DEFAULT_MIN_FEED_COVERAGE_PCT = 50;

	$: minFeedCoveragePct = draft.candidate_min_feed_coverage_pct ?? DEFAULT_MIN_FEED_COVERAGE_PCT;

	export let invalidCoverage = false;

	function setMinFeedCoveragePct(value: number): void {
		invalidCoverage = !Number.isFinite(value) || value < 0 || value > 100;
		if (invalidCoverage) return;
		draft = { ...draft, candidate_min_feed_coverage_pct: value };
	}

	const RESEARCH_HOLDOUT_DEFAULTS = {
		enabled: true,
		roll: 'quarterly' as 'quarterly' | 'manual',
		lag_quarters: 1,
		cutoff: '',
		established_at: '',
		paper_mode: 'enforce' as 'off' | 'observe' | 'enforce',
		min_trades: 5,
		max_family_shots: 5,
	};

	$: researchHoldout = {
		...RESEARCH_HOLDOUT_DEFAULTS,
		...(draft.research_holdout ?? {}),
	};
	$: manualDate = cutoffDate(researchHoldout.cutoff);
	$: invalidCutoff = researchHoldout.enabled && researchHoldout.roll === 'manual' && !manualDate;

	function cutoffDate(value: unknown): string {
		if (typeof value !== 'string') return '';
		const text = value.trim();
		if (!/^\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d.*)?$/.test(text)) return '';
		const day = text.slice(0, 10);
		const date = new Date(`${day}T00:00:00Z`);
		if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== day) return '';
		// Older profiles can store a timestamp. The budget is keyed by the UTC day.
		const stamp = text.length === 10 ? date : new Date(/Z$|[+-]\d\d:?\d\d$/.test(text) ? text : text + 'Z');
		if (!Number.isFinite(stamp.getTime())) return '';
		const utcDay = stamp.toISOString().slice(0, 10);
		return utcDay >= '1677-09-22' && utcDay <= '2262-04-11' ? utcDay : '';
	}

	function setResearchHoldout<K extends keyof typeof RESEARCH_HOLDOUT_DEFAULTS>(
		key: K,
		value: (typeof RESEARCH_HOLDOUT_DEFAULTS)[K],
	): void {
		const current = { ...RESEARCH_HOLDOUT_DEFAULTS, ...(draft.research_holdout ?? {}) };
		draft = { ...draft, research_holdout: { ...current, [key]: value } };
	}

	/** Mirrors research_holdout.current_cutoff: quarter start minus lag quarters (UTC). */
	function holdoutCutoffPreview(holdout: typeof RESEARCH_HOLDOUT_DEFAULTS, now = new Date()): string {
		if (holdout.roll === 'manual') return cutoffDate(holdout.cutoff);
		const quarterStartMonth = Math.floor(now.getUTCMonth() / 3) * 3;
		const cutoff = new Date(Date.UTC(now.getUTCFullYear(), quarterStartMonth - 3 * holdout.lag_quarters, 1));
		return cutoff.toISOString().slice(0, 10);
	}

	function toggleSourceType(sourceType: (typeof SOURCE_TYPE_OPTIONS)[number], enabled: boolean): void {
		const nextSourceTypes = new Set(draft.allowed_external_source_types);
		if (enabled) {
			nextSourceTypes.add(sourceType);
		} else {
			nextSourceTypes.delete(sourceType);
		}
		const preservedCustomTypes = draft.allowed_external_source_types.filter((candidate) => !KNOWN_SOURCE_TYPES.has(candidate));
		draft = {
			...draft,
			allowed_external_source_types: [
				...SOURCE_TYPE_OPTIONS.filter((candidate) => nextSourceTypes.has(candidate)),
				...preservedCustomTypes,
			],
		};
	}

	function redditSource(): Record<string, unknown> {
		const sources = draft.research_sources && typeof draft.research_sources === 'object' ? draft.research_sources : {};
		const reddit = sources.reddit && typeof sources.reddit === 'object' ? sources.reddit : {};
		return {
			enabled: true,
			subs: ['algotrading', 'quant', 'options', 'thetagang', 'systematictrading'],
			client_id: null,
			client_secret: null,
			rate_limit_per_min: 30,
			...reddit,
		};
	}

	function setRedditSource(key: string, value: unknown): void {
		const currentSources = draft.research_sources && typeof draft.research_sources === 'object' ? draft.research_sources : {};
		draft = {
			...draft,
			research_sources: {
				...currentSources,
				reddit: {
					...redditSource(),
					[key]: value,
				},
			},
		};
	}

	function setRedditSubs(value: string): void {
		setRedditSource(
			'subs',
			value
				.split(',')
				.map((item) => item.trim())
				.filter(Boolean),
		);
	}

	function emitSave(): void {
		if (invalidCoverage || invalidCutoff || saving) return;
		const detail = structuredClone(draft);
		dispatch('save', detail);
		onsave?.(new CustomEvent<ResearchSettings>('save', { detail }));
	}

	$: customSourceTypes = draft.allowed_external_source_types.filter((candidate) => !KNOWN_SOURCE_TYPES.has(candidate));
	$: reddit = redditSource();
	$: redditSubsText = Array.isArray(reddit.subs) ? reddit.subs.join(', ') : '';
</script>

<div class="terminal-card p-6 space-y-6 lg:col-span-2">
	<div class="border-b border-sc-line pb-3">
		<h2 class="text-[14px] font-semibold text-sc-ink2">Research Orchestration</h2>
		<p class="mt-2 text-sm text-sc-ink2">
			Control which sources agents may read for ideas, how new candidates are screened, and the held-back data test.
		</p>
	</div>

	<div class="grid gap-4 lg:grid-cols-2">
		<label class="rounded-md border border-sc-line bg-sc-panel px-4 py-3 text-sm text-sc-ink2">
			<div class="flex items-center justify-between gap-3">
				<div>
					<div class="font-medium text-sc-ink">External Benchmarking</div>
					<div class="mt-1 text-xs text-sc-ink3">Allow benchmarking cycles to browse public sources like books, blogs, and videos.</div>
				</div>
				<input
					data-testid="research-external-benchmarking"
					type="checkbox"
					bind:checked={draft.external_benchmarking_enabled}
					class="border-sc-line2 bg-sc-bg"
				/>
			</div>
		</label>

		<label class="rounded-md border border-sc-line bg-sc-panel px-4 py-3 text-sm text-sc-ink2">
			<div class="font-medium text-sc-ink">Min candidate feed coverage (%)</div>
			<div class="mt-1 text-xs text-sc-ink3">
				A new candidate whose input feeds cover less of the quick-screen window is archived as untestable at
				registration (0 = off).
			</div>
			<input
				data-testid="research-min-feed-coverage-pct"
				type="number"
				min="0"
				max="100"
				required
				step="any"
				aria-invalid={invalidCoverage}
				value={minFeedCoveragePct}
				on:input={(event) => setMinFeedCoveragePct(event.currentTarget.valueAsNumber)}
				class="terminal-input mt-2 w-full"
			/>
			{#if invalidCoverage}
				<span role="alert" class="block text-xs text-red-400">Enter a percentage from 0 to 100. Enter 0 to disable this check.</span>
			{/if}
		</label>

		<div class="rounded-md border border-sc-line bg-sc-panel px-4 py-3 text-sm text-sc-ink2 lg:col-span-2" data-testid="research-holdout">
			<div class="flex items-center justify-between gap-3">
				<div>
					<div class="font-medium text-sc-ink">Held-back data (research holdout)</div>
					<div class="mt-1 text-xs text-sc-ink3">
						Research — agents, backtests, the optimizer and walk-forward — only sees data before the cutoff.
						By default each new strategy gets one test before live probation. Strict paper requires it before
						paper trading. The same parameters get only one test. Strategies created before this was switched on have seen the
						data, so they are exempt and judged on forward results.
					</div>
				</div>
				<input
					data-testid="research-holdout-enabled"
					type="checkbox"
					checked={researchHoldout.enabled}
					on:change={(e) => setResearchHoldout('enabled', (e.currentTarget as HTMLInputElement).checked)}
					class="border-sc-line2 bg-sc-bg"
				/>
			</div>
			<div class="mt-3 text-xs text-sc-ink2" data-testid="research-holdout-cutoff">
				{#if !researchHoldout.enabled}
					The research holdout is disabled.
				{:else if invalidCutoff}
					<span role="alert" class="text-amber-400">Enter a valid cutoff date to protect the held-back period.</span>
				{:else}
					Research uses data before <span class="font-mono text-sc-ink">{holdoutCutoffPreview(researchHoldout)}</span>
				{/if}
				{#if typeof researchHoldout.established_at === 'string' && researchHoldout.established_at}
					<span class="text-sc-ink3"> · established {researchHoldout.established_at.slice(0, 10)}</span>
				{/if}
			</div>
			<div class="mt-3 grid gap-3 sm:grid-cols-3">
				<label class="block text-xs text-sc-ink2">
					Cutoff
					<select
						data-testid="research-holdout-roll"
						value={researchHoldout.roll}
						on:change={(e) => setResearchHoldout('roll', (e.currentTarget as HTMLSelectElement).value as 'quarterly' | 'manual')}
						class="terminal-select mt-1 w-full"
					>
						<option value="quarterly">Rolls quarterly (automatic)</option>
						<option value="manual">Fixed date (manual)</option>
					</select>
				</label>
				{#if researchHoldout.roll === 'manual'}
					<label class="block text-xs text-sc-ink2">
						Cutoff date
						<input
							type="date"
							min="1677-09-22"
							max="2262-04-11"
							data-testid="research-holdout-date"
							aria-invalid={invalidCutoff}
							required={researchHoldout.enabled}
							value={manualDate}
							on:change={(e) => setResearchHoldout('cutoff', (e.currentTarget as HTMLInputElement).value)}
							class="terminal-input mt-1 w-full"
						/>
					</label>
				{:else}
					<label class="block text-xs text-sc-ink2">
						Quarters held back (3–6 months at 1)
						<input
							type="number"
							min="1"
							max="8"
							value={researchHoldout.lag_quarters}
							on:change={(e) => setResearchHoldout('lag_quarters', Number((e.currentTarget as HTMLInputElement).value))}
							class="terminal-input mt-1 w-full"
						/>
					</label>
				{/if}
				<label class="block text-xs text-sc-ink2">
					At the gate that runs it (paper→live by default)
					<select
						data-testid="research-holdout-mode"
						value={researchHoldout.paper_mode}
						on:change={(e) => setResearchHoldout('paper_mode', (e.currentTarget as HTMLSelectElement).value as 'off' | 'observe' | 'enforce')}
						class="terminal-select mt-1 w-full"
					>
						<option value="enforce">Enforce — a pass is required to move on</option>
						<option value="observe">Observe — run and show, never block</option>
						<option value="off">Off — don't run the test</option>
					</select>
				</label>
				<label class="block text-xs text-sc-ink2">
					Min trades in the held-back period
					<input
						type="number"
						min="1"
						value={researchHoldout.min_trades}
						on:change={(e) => setResearchHoldout('min_trades', Number((e.currentTarget as HTMLInputElement).value))}
						class="terminal-input mt-1 w-full"
					/>
				</label>
				<label class="block text-xs text-sc-ink2">
					Tests per strategy family per cutoff (0 = no cap)
					<input
						data-testid="research-holdout-allowance"
						type="number"
						min="0"
						value={researchHoldout.max_family_shots}
						on:change={(e) => setResearchHoldout('max_family_shots', Number((e.currentTarget as HTMLInputElement).value))}
						class="terminal-input mt-1 w-full"
					/>
				</label>
			</div>
		</div>

		<div class="rounded-md border border-sc-line bg-sc-panel px-4 py-3">
			<div class="text-sm font-medium text-sc-ink">Allowed External Sources</div>
			<p class="mt-1 text-xs text-sc-ink3">Source types agents may read when researching ideas.</p>
			<div class="mt-3 grid gap-2 sm:grid-cols-2">
				{#each SOURCE_TYPE_OPTIONS as sourceType}
					<label class="rounded-md flex items-center justify-between gap-3 border border-sc-line bg-sc-bg px-3 py-2 text-xs text-sc-ink2">
						<span class="uppercase tracking-[0.18em]">{sourceType}</span>
						<input
							data-testid={`research-source-${sourceType}`}
							type="checkbox"
							checked={draft.allowed_external_source_types.includes(sourceType)}
							on:change={(event) => toggleSourceType(sourceType, (event.currentTarget as HTMLInputElement).checked)}
							class="border-sc-line2 bg-sc-bg"
						/>
					</label>
				{/each}
			</div>
			{#if customSourceTypes.length > 0}
				<div class="mt-3 border border-yellow-900 bg-yellow-500/5 px-3 py-2 text-xs text-yellow-400">
					<div class="font-bold uppercase tracking-[0.18em] text-yellow-400">Additional Enabled Sources</div>
					<div class="mt-2 flex flex-wrap gap-2">
						{#each customSourceTypes as sourceType}
							<span class="rounded-md border border-yellow-900 bg-sc-bg px-2.5 py-1 uppercase tracking-[0.18em]">{sourceType}</span>
						{/each}
					</div>
				</div>
			{/if}
		</div>
	</div>

	<div class="rounded-md border border-sc-line bg-sc-panel p-4">
		<div class="mb-1 text-sm font-medium text-sc-ink">Reddit Source</div>
		<p class="mb-3 text-xs text-sc-ink3">
			Reddit often blocks anonymous JSON requests. Add app credentials to let URL ingest use OAuth for pasted threads.
		</p>
		<div class="grid gap-3 md:grid-cols-2">
			<label class="text-xs text-sc-ink2">
				<span class="mb-1 block uppercase tracking-[0.18em]">Client ID</span>
				<input
					type="text"
					value={typeof reddit.client_id === 'string' ? reddit.client_id : ''}
					on:input={(event) => setRedditSource('client_id', (event.currentTarget as HTMLInputElement).value.trim() || null)}
					class="terminal-input w-full"
					autocomplete="off"
				/>
			</label>
			<label class="text-xs text-sc-ink2">
				<span class="mb-1 block uppercase tracking-[0.18em]">Client Secret</span>
				<input
					type="password"
					value={typeof reddit.client_secret === 'string' ? reddit.client_secret : ''}
					on:input={(event) => setRedditSource('client_secret', (event.currentTarget as HTMLInputElement).value.trim() || null)}
					class="terminal-input w-full"
					autocomplete="new-password"
				/>
			</label>
			<label class="text-xs text-sc-ink2 md:col-span-2">
				<span class="mb-1 block uppercase tracking-[0.18em]">Subreddits</span>
				<input
					type="text"
					value={redditSubsText}
					on:input={(event) => setRedditSubs((event.currentTarget as HTMLInputElement).value)}
					class="terminal-input w-full"
				/>
				<span class="mt-1 block text-[11px] text-sc-ink3">Comma-separated, used for Reddit discovery searches.</span>
			</label>
		</div>
	</div>

	<div class="flex justify-end">
		<button
			data-testid="research-save"
			type="button"
			on:click={emitSave}
			disabled={saving || invalidCutoff || invalidCoverage}
			class="terminal-button-primary text-[12px]"
		>
			{saving ? 'Saving...' : 'Save Research Settings'}
		</button>
	</div>
</div>
