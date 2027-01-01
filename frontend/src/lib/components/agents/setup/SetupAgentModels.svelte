<script lang="ts">
	import { onMount } from 'svelte';
	import type { ProviderRuntimeHealth } from '$lib/api';
	import { addToast } from '$lib/stores/processTracker';
	import { agentJob, coverNote, providerLabel, type FallbackNote } from '$lib/utils/agentsHub/agents';
	import { outageCover, providerOf } from '$lib/utils/agentsHub/failover';
	import {
		AUX_KINDS,
		AUX_META,
		SKEPTIC_ID,
		secondaryRoutes,
		withoutSecondaryProvider,
		cloneDraft,
		credentialConflict,
		loadRouting,
		providerOfKey,
		routingChanges,
		saveRouting,
		type RoutingAgent,
		type RoutingDraft,
		type Slot,
	} from '$lib/utils/agentsHub/routing';
	import { TONE_DOT, type Tone } from '$lib/utils/forge/status';
	import { agentsConfig, connectedProviderIds, pickableModelOptions } from '$lib/stores/agentsConfig';
	import AgentAvatar from '../AgentAvatar.svelte';
	import AgentIcon from '../AgentIcon.svelte';
	import FallbackList from './FallbackList.svelte';
	import ModelSelect from './ModelSelect.svelte';

	/** Runtime provider health, for the primary connection indicators. */
	export let health: ProviderRuntimeHealth[] = [];
	/** Tells the page about unsaved edits, so leaving asks first. */
	export let onDirtyChange: ((dirty: boolean) => void) | undefined = undefined;
	/** Opens another Setup section. */
	export let onNavigate: ((section: 'providers' | 'models') => void) | undefined = undefined;

	let agents: RoutingAgent[] = [];
	let base: RoutingDraft | null = null;
	let draft: RoutingDraft | null = null;
	let loadErrors: string[] = [];
	let loading = true;
	let saving = false;
	let showChanges = false;
	let saveError = '';
	let needsReload = false;
	let bulkOpen = false;
	let bulkKey = '';
	let bulkFallbacks: string[] = [];

	$: options = $pickableModelOptions;
	$: shortlist = $agentsConfig.enabledKeys;
	$: connected = $connectedProviderIds;
	$: labelOf = (key: string) => {
		const option = options.find((item) => item.key === key);
		return `${option?.model_id || key.slice(key.indexOf(':') + 1)} · ${providerLabel(providerOfKey(key))}`;
	};
	$: changes = base && draft ? routingChanges(base, draft, agents, labelOf) : [];
	$: onDirtyChange?.(changes.length > 0);
	$: incomplete = !$agentsConfig.policy || loadErrors.length > 0;
	$: needsConfirmation = base && draft && AUX_KINDS.some((kind) => credentialConflict(base!.aux[kind], draft!.aux[kind]));

	async function load() {
		loading = true;
		saveError = '';
		if (needsReload) await agentsConfig.load();
		else await agentsConfig.ensureLoaded();
		needsReload = false;
		const snapshot = await loadRouting($agentsConfig.policy);
		agents = snapshot.agents;
		base = snapshot.draft;
		draft = cloneDraft(snapshot.draft);
		loadErrors = snapshot.errors;
		loading = false;
	}

	onMount(() => {
		void load();
	});

	function setAgent(id: string, slot: Partial<Slot>) {
		if (!draft) return;
		draft = { ...draft, agents: { ...draft.agents, [id]: { ...draft.agents[id], ...slot } } };
	}

	function setAux(kind: (typeof AUX_KINDS)[number], slot: Partial<Slot>) {
		if (!draft) return;
		draft = { ...draft, aux: { ...draft.aux, [kind]: { ...draft.aux[kind], ...slot } } };
	}

	function setBackup(slot: Partial<Slot>) {
		if (!draft) return;
		draft = { ...draft, backup: { ...draft.backup, ...slot } };
	}

	/** Same rule as before the redesign: an empty chain here leaves each agent's own chain alone. */
	function applyToAll() {
		if (!draft || !bulkKey) return;
		const next = cloneDraft(draft);
		for (const agent of agents) {
			next.agents[agent.id].key = bulkKey;
			if (bulkFallbacks.length > 0) next.agents[agent.id].fallbacks = [...bulkFallbacks];
		}
		draft = next;
		addToast(`Every agent set to ${labelOf(bulkKey)}${bulkFallbacks.length ? ` with ${bulkFallbacks.length} fallback${bulkFallbacks.length === 1 ? '' : 's'}` : ''}. Review, then save.`, 'info');
	}

	async function save() {
		if (!base || !draft || !changes.length || saving || incomplete || needsReload || needsConfirmation) return;
		const count = changes.length;
		saveError = '';
		saving = true;
		try {
			const updated = await saveRouting(base, draft, agents, $agentsConfig.policy);
			agentsConfig.setPolicy(updated);
			showChanges = false;
			// Read the server's new revision and private-setting flags. A queued
			// clear must not survive into the next edit.
			await load();
			void agentsConfig.load();
			addToast(`Saved ${count} change${count === 1 ? '' : 's'}.`, 'success');
		} catch (error) {
			needsReload = error instanceof Error && (('status' in error && error.status === 409) || error.name === 'ApiOutcomeUnknownError');
			saveError = error instanceof Error ? error.message : 'Could not save the model changes. Check the saved assignments before retrying.';
		} finally {
			saving = false;
		}
	}

	function discard() {
		saveError = '';
		if (base) draft = cloneDraft(base);
		showChanges = false;
	}

	// ---- Status of a slot: is its model usable, and does it survive an outage?
	interface Status {
		tone: Tone;
		text: string;
		help: string;
	}

	$: healthOf = new Map(health.map((entry) => [String(entry.provider).toLowerCase(), entry]));

	function modelStatus(key: string, required: boolean, connectedIds: Set<string>, healthMap: Map<string, ProviderRuntimeHealth>): Status {
		if (!key) {
			return required
				? { tone: 'fail', text: 'No model', help: 'Pick a model, or this agent cannot run.' }
				: { tone: 'idle', text: '', help: '' };
		}
		const provider = providerOfKey(key);
		if (!connectedIds.has(provider)) {
			return { tone: 'fail', text: `${providerLabel(provider)} not connected`, help: 'Runs on this model fail until the provider is connected under Providers.' };
		}
		const state = healthMap.get(provider.toLowerCase());
		if (state?.state === 'down') return { tone: 'fail', text: `${providerLabel(provider)} down`, help: state.message || 'Recent calls failed.' };
		if (state?.state === 'degraded') return { tone: 'caution', text: `${providerLabel(provider)} degraded`, help: state.message || 'Recent calls hit limits or fell back.' };
		return { tone: 'ok', text: `${providerLabel(provider)} connected`, help: '' };
	}

	// Same rule as the roster: the agent's own fallbacks, then the backup.
	function cover(slot: Slot, backup: string, live: Set<string>): FallbackNote | null {
		return coverNote(outageCover(slot.key, slot.fallbacks, backup, live), slot.key);
	}

	$: live = new Set([...connected].map((id) => id.toLowerCase()));

	// ---- Connection and failover coverage for the current draft.
	$: required = agents.map((agent) => draft?.agents[agent.id]?.key ?? '');
	$: unassigned = required.filter((key) => !key || !connected.has(providerOfKey(key))).length;
	$: exposed = draft ? agents.filter((agent) => !cover(draft!.agents[agent.id], draft!.backup.key, live)?.covered).length : 0;
	$: providersInUse = draft ? [...new Set(Object.values(draft.agents).map((slot) => providerOfKey(slot.key)).filter(Boolean))] : [];
	$: backupCarries = draft ? agents.filter((agent) => {
		const slot = draft!.agents[agent.id];
		return outageCover(slot.key, slot.fallbacks, draft!.backup.key, live).via?.backup;
	}).length : 0;
	$: backupNote = describeBackup(draft?.backup.key ?? '', backupCarries, exposed, agents.length, live);

	/** What the backup does for this setup, in one line. */
	function describeBackup(key: string, carries: number, stranded: number, total: number, liveIds: Set<string>): string {
		if (!key) return 'Off. Only individual fallback lists apply.';
		if (!liveIds.has(providerOf(key))) return 'Unavailable until this provider reconnects.';
		if (carries > 0) return `Backup for ${carries} of ${total} agents on a different provider.`;
		if (!total) return 'No agents configured.';
		if (!stranded) return 'Each agent already has an alternate provider.';
		return 'Choose a different provider to extend coverage.';
	}

	// Provider availability and routing coverage describe the draft. A connected
	// provider can still report an incident, shown next to its primary models.
	$: ready = !loading && !$agentsConfig.loading && !$agentsConfig.error && $agentsConfig.providers.length > 0 && !incomplete;
	$: offline = ready && draft ? $agentsConfig.providers
		.filter(item => item.connected === false && !connected.has(item.provider))
		.map(({ provider }) => ({
			provider, count: secondaryRoutes(draft!, provider).length,
			backup: providerOfKey(draft!.backup.key) === provider,
		})).filter(item => item.count || item.backup) : [];

	function removeOffline(provider: string) {
		if (!draft || !ready || !offline.some(item => item.provider === provider)) return;
		draft = withoutSecondaryProvider(draft, provider);
		showChanges = true;
	}

	const duties: Record<string, string> = {
		brain: 'Coordination · Default model',
		'quant-researcher': 'Market research & post-mortems',
		'simulation-agent': 'Backtesting & validation',
		'strategy-developer': 'Strategy creation',
		'risk-manager': 'Risk & portfolio oversight',
		'full-stack-engineer': 'Read-only diagnostics',
		[SKEPTIC_ID]: 'Independent review · BTC 4h discovery',
	};
</script>

<div class="routing grid min-w-0 gap-3.5" data-testid="setup-agent-models" inert={saving} aria-busy={saving || loading}>
	<section class="summary panel" aria-label="Routing summary">
		<div>
			<span>Providers</span>
			<strong>{ready ? connected.size + ' connected' : '—'}</strong>
			<button type="button" class="link" on:click={() => onNavigate?.('providers')}>Manage providers →</button>
		</div>
		<div>
			<span>Primary connections</span>
			<strong>{ready ? (agents.length - unassigned) + ' / ' + agents.length : '—'}</strong>
			<p>{ready ? (providersInUse.map(providerLabel).join(' · ') || 'No primary assigned') : 'Checking assignments'}</p>
		</div>
		<div>
			<span>Backup coverage</span>
			<strong>{ready ? (agents.length - exposed) + ' / ' + agents.length : '—'}</strong>
			<p>{#if !ready}Checking routes{:else if !agents.length}No agents configured{:else if !exposed}Every agent can move to another provider.{:else}No alternate provider for {exposed} {exposed === 1 ? 'agent' : 'agents'}.{/if}</p>
		</div>
	</section>
	{#if $agentsConfig.error}
		<p role="status" class="text-sm text-sc-ink2">Some provider details are unavailable.
			<button type="button" class="link" on:click={() => void agentsConfig.load()}>Refresh providers</button>
		</p>
	{/if}
	{#each offline as item (item.provider)}
		<div class="offline flex flex-wrap items-center justify-between gap-3" data-testid="offline-routes">
			<div class="flex flex-wrap items-baseline gap-x-2">
				<strong>{providerLabel(item.provider)} disconnected</strong>
				<span>
					{#if item.count}{item.count} fallback {item.count === 1 ? 'list' : 'lists'}{item.backup ? ' and the shared backup' : ''} {item.count === 1 && !item.backup ? 'uses' : 'use'} this provider.
					{:else}The shared backup uses this provider.{/if}
				</span>
			</div>
			<button type="button" class="link" aria-label={'Remove ' + providerLabel(item.provider) + ' from fallbacks and shared backup in draft'}
				on:click={() => removeOffline(item.provider)}>Remove from draft</button>
		</div>
	{/each}
	{#if loadErrors.length > 0}
		<p class="m-0 rounded-md border border-[#e7b24a]/40 bg-[#e7b24a]/10 px-3 py-2 text-[12px] text-[#e7b24a]" role="alert">
			Could not load {loadErrors.join(', ')}. Saving is off until all assignments load.
			<button type="button" class="ml-1 underline" on:click={() => void load()}>{changes.length ? 'Reload and discard edits' : 'Retry'}</button>
		</p>
	{/if}

	{#if loading || !draft}
		<div class="grid gap-2" aria-busy="true">{#each [0, 1, 2, 3, 4] as i (i)}<div class="h-12 animate-pulse rounded-md bg-sc-raise/60"></div>{/each}</div>
	{:else}
		<section class="panel" aria-label="Agents">
			<header class="section-head">
				<div>
					<h2>Agent models</h2>
					<p>Fallbacks run in order if the primary fails before using a tool.</p>
				</div>
				<button type="button" class="small-btn" aria-expanded={bulkOpen} on:click={() => bulkOpen = !bulkOpen}>
					<AgentIcon name="setup" size={15} />{bulkOpen ? 'Close bulk edit' : 'Edit all agents'}
				</button>
			</header>
			<div hidden={!bulkOpen}>
				<div class="bulk">
					<p>Apply to the full roster, including Brain. Leave fallbacks empty to keep each agent’s current list.</p>
					<ModelSelect value={bulkKey} {options} {shortlist} unsetLabel="Choose a model" ariaLabel="Model for every agent" on:change={(event) => (bulkKey = event.detail.value)} />
					<FallbackList fallbacks={bulkFallbacks} primary={bulkKey} {options} {shortlist} ariaLabel="Fallback for every agent" on:change={(event) => (bulkFallbacks = event.detail.fallbacks)} />
					<button type="button" class="small-btn" disabled={!bulkKey} on:click={applyToAll}>Apply to all {agents.length}</button>
				</div>
			</div>
			<div class="columns" aria-hidden="true"><span>Agent</span><span>Primary model</span><span>Fallback order</span></div>
			<ul>
				{#each agents as agent (agent.id)}
					{@const slot = draft.agents[agent.id]}
					{@const status = modelStatus(slot.key, true, connected, healthOf)}
					{@const note = cover(slot, draft.backup.key, live)}
					{@const changed = changes.some(change => change.slot === 'agent:' + agent.id)}
					<li class="route" class:changed data-testid="setup-agent-row">
						<div class="identity">
							<AgentAvatar id={agent.id} size={36} />
							<div class="min-w-0">
								<strong>{agent.name}</strong>
								{#if changed}<span class="edited">Edited</span>{/if}
								<p>
									{duties[agent.id] || agentJob(agent.id).job}
									{#if agent.id === SKEPTIC_ID}
										· <a class="link" href="/agents?tab=tasks&agent=%40skeptic">Review runs →</a>
									{/if}
								</p>
							</div>
						</div>
						<div class="primary">
							<span class="field">Primary model</span>
							<div class="choice">
								<span class={'state ' + TONE_DOT[status.tone]} title={status.text} aria-label={status.text} role="img"></span>
								<ModelSelect value={slot.key} {options} {shortlist} unsetLabel={slot.key ? null : 'Choose a model'} ariaLabel={agent.name + ' model'} on:change={(event) => setAgent(agent.id, { key: event.detail.value })} />
							</div>
							{#if status.tone !== 'ok'}<p class="issue" title={status.help}>{status.text}</p>{/if}
						</div>
						<div class="fallback" title={note?.help}>
							<span class="field">Fallback order</span>
							<FallbackList fallbacks={slot.fallbacks} primary={slot.key} {options} {shortlist} ariaLabel={agent.name + ' fallback'} on:change={(event) => setAgent(agent.id, { fallbacks: event.detail.fallbacks })} />
							{#if note}<span class="sr-only">{note.text}</span>{/if}
						</div>
					</li>
				{/each}
			</ul>
		</section>

		<section class="panel" aria-label="Background tasks">
			<header class="section-head">
				<div>
					<h2>Background tasks</h2>
					<p>The built-in default uses OpenRouter. Choose a model to override it for a specific task.</p>
				</div>
			</header>
			<div class="columns" aria-hidden="true"><span>Task</span><span>Primary model</span><span>Fallback order</span></div>
			<ul>
				{#each AUX_KINDS as kind (kind)}
					{@const slot = draft.aux[kind]}
					{@const status = modelStatus(slot.key, false, connected, healthOf)}
					<li class="route" class:changed={changes.some(change => change.slot === 'aux:' + kind)} data-testid="setup-aux-row">
						<div class="identity">
							<span class="symbol"><AgentIcon name={kind === 'recall' ? 'schedules' : kind === 'approval' ? 'overview' : 'brief'} size={18} /></span>
							<div>
								<strong>{AUX_META[kind].label}</strong>
								<p>{AUX_META[kind].help}</p>
							</div>
						</div>
						<div class="primary">
							<span class="field">Primary model</span>
							<div class="choice">
								<span class={'state ' + TONE_DOT[status.tone]} title={status.text} aria-label={status.text || 'Built-in default'} role="img"></span>
								<ModelSelect value={slot.key} {options} {shortlist} unsetLabel="Built-in default" ariaLabel={AUX_META[kind].label + ' model'} on:change={(event) => setAux(kind, { key: event.detail.value, clearCredentials: false })} />
							</div>
							{#if status.text && status.tone !== 'ok'}<p class="issue" title={status.help}>{status.text}</p>{/if}
						</div>
						<div class="fallback">
							<span class="field">Fallback order</span>
							<FallbackList fallbacks={slot.fallbacks} primary={slot.key} {options} {shortlist} ariaLabel={AUX_META[kind].label + ' fallback'} on:change={(event) => setAux(kind, { fallbacks: event.detail.fallbacks })} />
						</div>
						{#if slot.hasCredentials && base}
							{@const blocked = credentialConflict(base.aux[kind], slot)}
							<div class="grid min-w-0 gap-1 rounded-md border border-sc-line bg-sc-panel2 px-3 py-2 text-[12px] text-sc-ink2 col-span-full">
								<p class="m-0">Saved {slot.credentialLabel} · private to this task</p>
								{#if blocked}
									<p class="m-0 font-medium text-sc-ink" role="alert">Keep the original provider or confirm removal before switching.</p>
								{/if}
								<label class="flex cursor-pointer items-start gap-2 py-0.5 text-sc-ink">
									<input type="checkbox" class="mt-0.5 shrink-0" checked={Boolean(slot.clearCredentials)}
										aria-label={`Clear saved credentials for ${AUX_META[kind].label}`}
										on:change={(event) => setAux(kind, { clearCredentials: event.currentTarget.checked })} />
									Remove the saved {slot.credentialLabel} when I save changes
								</label>
							</div>
						{/if}
					</li>
				{/each}
			</ul>
		</section>

		<section class="panel" aria-label="Shared backup">
			<header class="section-head">
				<div>
					<h2>Shared backup</h2>
					<p>Used last, only when the provider is absent from the agent’s primary and fallback models.</p>
				</div>
			</header>
			{#if draft.backup}
				{@const status = modelStatus(draft.backup.key, false, connected, healthOf)}
				<div class="route" class:changed={changes.some(change => change.slot === 'backup')} data-testid="setup-backup-row">
					<div class="identity">
						<span class="symbol"><AgentIcon name="refresh" size={18} /></span>
						<strong>Backup model</strong>
					</div>
					<div class="primary">
						<div class="choice">
							<span class={'state ' + TONE_DOT[status.tone]} title={status.text} aria-label={status.text || 'Off'} role="img"></span>
							<ModelSelect value={draft.backup.key} {options} {shortlist} unsetLabel="Off" ariaLabel="Backup model" on:change={(event) => setBackup({ key: event.detail.value })} />
						</div>
						{#if status.tone !== 'ok' && connected.has(providerOfKey(draft.backup.key))}<p class="issue" title={status.help}>{status.text}</p>{/if}
					</div>
					<p data-testid="setup-backup-note">{ready ? backupNote : 'Checking coverage…'}</p>
				</div>
			{/if}
		</section>
	{/if}

	{#if changes.length > 0}
		<div class="sticky bottom-0 z-10 max-h-[45dvh] overflow-y-auto rounded-xl border border-sc-line2 bg-sc-panel2 shadow-2xl" data-testid="setup-review">
			{#if saveError}
				<p class="m-0 border-b border-sc-line px-3.5 py-2 text-[12px] text-sc-ink" role="alert">
					{saveError}
					<button type="button" class="ml-1 underline" on:click={() => void load()}>Reload and discard edits</button>
				</p>
			{/if}
			{#if needsConfirmation}
				<p class="m-0 border-b border-sc-line px-3.5 py-2 text-[12px] text-sc-ink">Review the saved credentials under Background tasks.</p>
			{/if}
			{#if showChanges}
				<ul class="m-0 max-h-[22dvh] list-none divide-y divide-sc-line overflow-y-auto border-b border-sc-line p-0 text-[12px]">
					{#each changes as change (change.slot + change.what)}
						<li class="grid min-w-0 gap-0.5 px-3.5 py-1.5 [overflow-wrap:anywhere] sm:grid-cols-[minmax(0,180px)_minmax(0,1fr)] sm:gap-3">
							<span class="text-sc-ink2">{change.who} · {change.what}</span>
							<span class="min-w-0 font-plex-mono text-[11.5px]"><span class="text-sc-ink3 line-through">{change.before}</span> <span class="text-sc-ink3">→</span> <span class="text-sc-ink">{change.after}</span></span>
						</li>
					{/each}
				</ul>
			{/if}
			<div class="sticky bottom-0 flex flex-wrap items-center justify-between gap-2 bg-sc-panel2 px-3.5 py-2.5">
				<button type="button" class="text-[12.5px] text-sc-ink hover:underline" on:click={() => (showChanges = !showChanges)}>
					{changes.length} unsaved change{changes.length === 1 ? '' : 's'} · {showChanges ? 'hide' : 'review'}
				</button>
				<div class="flex gap-2">
					<button type="button" class="rounded-md border border-sc-line2 px-3 py-1 text-[12px] text-sc-ink2 hover:text-sc-ink disabled:opacity-40" disabled={saving || needsReload} on:click={discard}>Discard</button>
					<button type="button" class="rounded-md bg-sc-ink px-3 py-1 text-[12px] font-medium text-sc-bg hover:opacity-90 disabled:opacity-40" disabled={saving || incomplete || needsReload || Boolean(needsConfirmation)} on:click={save}>{saving ? 'Saving…' : 'Save changes'}</button>
				</div>
			</div>
		</div>
	{/if}
</div>

<style>
	.routing { container: routing / inline-size; color: #e9f1fe; font-size: 14px; }
	.panel { background: #101824; border: 1px solid #253146; border-radius: 14px; min-width: 0; }
	.panel p, .offline, .link { margin: 0; color: #a4b5cc; font-size: 12.5px; line-height: 1.5; }
	.summary { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); background: linear-gradient(115deg,#142236,#0f1725); }
	.summary div { display: grid; gap: 4px; align-content: start; justify-items: start; padding: 16px 20px; }
	.summary div + div { border-left: 1px solid #253146; }
	.summary span, .columns, .field { font-size: 12px; color: #a4b5cc; font-weight: 500; }
	.summary strong { font-size: 22px; font-weight: 550; font-variant-numeric: tabular-nums; }
	.offline { border: 1px solid #2b3c54; border-radius: 12px; padding: 12px 18px; background: #131f30; }
	.offline strong { color: #d3deed; }
	.link { color: #8dbfff; }
	.link:hover { text-decoration: underline; }
	.section-head, .identity, .small-btn, .choice { display: flex; align-items: center; gap: 10px; }
	.section-head { padding: 16px 18px; justify-content: space-between; flex-wrap: wrap; }
	h2 { font-size: 16px; font-weight: 600; margin: 0 0 3px; }
	.small-btn { font-size: 13px; color: #c2d5f2; padding: 7px 12px; border-radius: 8px; background: #172338; border: 1px solid #30415b; }
	.small-btn:disabled { opacity: .55; }
	.small-btn:hover:enabled { background: #233550; }
	.bulk { padding: 14px 18px; background: #0b1320; display: grid; gap: 10px; grid-template-columns: 1fr 1fr auto; align-items: start; }
	.bulk p { grid-column: 1/-1; }
	.columns, .route { display: grid; grid-template-columns: minmax(0,1fr) minmax(0,1.1fr) minmax(0,1.15fr); align-items: center; gap: 16px; padding: 13px 18px; border-top: 1px solid #202e41; }
	.columns { background: #0e1521; padding-block: 8px; }
	.columns span:nth-child(2) { padding-left: 17px; }
	.panel ul { margin: 0; padding: 0; list-style: none; }
	.identity { gap: 12px; overflow-wrap: anywhere; }
	.identity strong { font-weight: 550; }
	.symbol { display: grid; place-items: center; width: 36px; height: 36px; flex: none; color: #98bcf5; background: #17263c; border-radius: 11px; }
	.field { display: none; }
	.state { width: 7px; height: 7px; border-radius: 50%; flex: none; }
	.primary, .fallback { min-width: 0; }
	.primary .issue { margin: 4px 0 0 17px; color: #f0bd83; }
	.route.changed { background: #142238; box-shadow: inset 3px 0 #82b5f9; }
	.edited { margin-left: 6px; font-size: 11px; color: #8dbfff; }
	@container routing (max-width: 820px) {
		.columns { display: none; }
		.route { grid-template-columns: repeat(2,minmax(0,1fr)); gap: 10px; padding: 16px; align-items: start; }
		.identity { grid-column: 1/-1; }
		.field { display: block; margin-bottom: 5px; }
		.summary div { padding: 12px; }
		.summary strong { font-size: 18px; }
	}
	@container routing (max-width: 560px) {
		.route, .bulk, .summary { grid-template-columns: minmax(0,1fr); }
		.summary div { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 10px; }
		.summary div + div { border: 0; border-top: 1px solid #253146; }
		.summary strong { font-size: 15px; }
		.summary p, .summary button { width: 100%; text-align: left; }
		.section-head, .route, .bulk, .offline { padding: 13px; }
	}
</style>
