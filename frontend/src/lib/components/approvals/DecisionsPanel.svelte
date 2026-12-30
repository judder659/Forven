<script lang="ts">
	// "Waiting for your decision": every pending approval, with its details and
	// the decision buttons inline. Replaces the old Approvals page. Agents ask
	// for things here (demote a live strategy, update a skill);
	// paper strategies never appear, the paper pool's rules retire those.
	import { createEventDispatcher, onMount, tick } from 'svelte';
	import { createRealtimeRefresh } from '$lib/utils/realtime';
	import { approveApproval, denyApproval, getApprovals, type ApprovalRecord } from '$lib/api/forven';
	import GoLiveApprovalDialog from './GoLiveApprovalDialog.svelte';
	import DenyReasonPicker from './DenyReasonPicker.svelte';
	import SkillUpdateProposalCard from './SkillUpdateProposalCard.svelte';
	import { friendlyTitle, isStrategyLifecycleType, payloadRenderer } from './renderers';
	import { stageLabel } from '$lib/utils/forge/status';
	import { ago } from '$lib/utils/forge/time';

	/** Approval to open and scroll to, e.g. from a notification link. */
	export let focusId: number | null = null;
	export let showEmpty = false;

	const dispatch = createEventDispatcher<{ count: number | null }>();

	let approvals: ApprovalRecord[] = [];
	let loaded = false;
	let error: string | null = null;
	let message: string | null = null;
	let busyId: number | null = null;
	let open = new Set<number>();
	let denyPickerId: number | null = null;
	let goLive: ApprovalRecord | null = null;
	let goLiveError: string | null = null;

	let loadError: string | null = null;
	let revision = 0;
	let loading = false;
	let checkedAt = Date.now();

	function expired(a: ApprovalRecord, now: number) {
		return Boolean(a.expires_at) && !(Date.parse(a.expires_at ?? '') > now);
	}

	function current(a: ApprovalRecord, rows = approvals) {
		return rows.some((row) =>
			row.id === a.id && row.status === 'pending_approval' && row.updated_at === a.updated_at
			&& row.approval_type === a.approval_type && row.requested_status === a.requested_status
			&& row.target_id === a.target_id && row.expires_at === a.expires_at && !expired(row, Date.now())
		);
	}

	export async function refresh(): Promise<void> {
		const request = ++revision;
		loading = true;
		try {
			// A deep link may land on an older request outside the first page.
			const rows = new Map<number, ApprovalRecord>();
			for (let offset = 0; ; offset += 100) {
				const page = await getApprovals({ status: 'pending_approval', limit: 100, ...(offset ? { offset } : {}) });
				if (request !== revision) return;
				const before = rows.size;
				for (const row of page) rows.set(row.id, row);
				if (page.length < 100) break;
				if (rows.size === before) throw new Error('Pending requests changed during loading. Refresh decisions.');
			}
			approvals = Array.from(rows.values());
			checkedAt = Date.now();
			loadError = null;
			dispatch('count', approvals.filter((row) => !expired(row, checkedAt)).length);
		} catch (e) {
			if (request !== revision) return;
			dispatch('count', null);
			loadError = e instanceof Error ? e.message : 'Could not load decisions.';
		} finally {
			if (request === revision) {
				if (busyId === null && goLive && (loadError || !current(goLive))) {
					goLive = null;
					error = 'This request changed or could not be verified. Review the updated list before confirming.';
				}
				if (denyPickerId !== null && (loadError || !approvals.some((row) => row.id === denyPickerId && !expired(row, checkedAt)))) {
					denyPickerId = null;
				}
				loading = false;
				loaded = true;
			}
		}
	}

	let focused: number | null = null;
	$: if (loaded && !loadError && focusId !== focused) {
		focused = focusId;
		if (focusId !== null) {
			if (approvals.some((a) => a.id === focusId)) open = new Set([focusId]);
			void tick().then(() => {
				const element = document.getElementById(`decision-${focusId}`) ?? document.getElementById('decisions');
				element?.scrollIntoView?.({ block: 'center' });
			});
		}
	}

	onMount(() => {
		void refresh();
		const updates = createRealtimeRefresh(refresh, {
			seeded: true, fallbackMs: 45_000, pollWhenWsOfflineOnly: false,
			wsEvents: ['approval_created', 'approval_resolved'],
		});
		updates.start();
		return () => { revision++; updates.stop(); };
	});

	function isDethrone(a: ApprovalRecord): boolean {
		return a.approval_type === 'strategy_dethrone_recommendation';
	}

	// GO-LIVE-1: the backend flags approvals that need the typed GO LIVE.
	function needsGoLive(a: ApprovalRecord): boolean {
		if (typeof a.requires_go_live === 'boolean') return a.requires_go_live;
		return a.approval_type === 'strategy_promotion_approval' && String(a.requested_status || '').toLowerCase() === 'live_graduated';
	}

	function approveLabel(a: ApprovalRecord): string {
		if (a.approval_type === 'strategy_live_graduation_recommendation') return 'Record agreement';
		if (isDethrone(a)) return `Move to ${stageLabel(a.requested_status).toLowerCase()}`;
		if (needsGoLive(a)) return 'Go live…';
		return 'Approve';
	}

	function denyLabel(a: ApprovalRecord): string {
		return isDethrone(a) ? 'Keep' : 'Deny';
	}

	function headline(a: ApprovalRecord): string {
		const target = a.target_id ? ` · ${a.target_id}` : '';
		if (a.approval_type === 'strategy_live_graduation_recommendation') {
			return 'Probation recommendation only' + target;
		}
		const to = a.requested_status && a.target_type === 'strategy' ? ` → ${stageLabel(a.requested_status).toLowerCase()}` : '';
		return `${friendlyTitle(a.approval_type)}${target}${to}`;
	}

	function toggle(id: number): void {
		const next = new Set(open);
		if (next.has(id)) next.delete(id);
		else next.add(id);
		open = next;
	}

	async function decide(
		a: ApprovalRecord,
		action: 'approve' | 'deny',
		reason?: string,
		extra: Record<string, unknown> = {},
	): Promise<boolean> {
		if (busyId !== null || loadError) return false;
		if (!current(a)) {
			goLive = null;
			error = 'This request changed or expired. Review the updated list before confirming.';
			await refresh();
			return false;
		}
		busyId = a.id;
		error = null;
		message = null;
		try {
			const body = { actor: 'operator', reason: reason || `Operator ${action === 'approve' ? 'approved' : 'denied'} from Needs you`, ...extra };
			const result = action === 'approve' ? await approveApproval(a.id, body) : await denyApproval(a.id, body);
			if (result.ok === false || (result.approval_id != null && result.approval_id !== a.id)) {
				throw new Error('The server did not confirm this decision. Review the updated list before retrying.');
			}
			message = a.approval_type === 'strategy_live_graduation_recommendation' && action === 'approve'
				? 'Agreement recorded. Trading permissions and position limits are unchanged.'
				: `${friendlyTitle(a.approval_type)}${a.target_id ? ` for ${a.target_id}` : ''}: ${action === 'approve' ? approveLabel(a).replace('…', '').toLowerCase() : denyLabel(a).toLowerCase()}.`;
			await refresh();
			return true;
		} catch (e) {
			const text = e instanceof Error ? e.message : `Could not ${action} #${a.id}.`;
			await refresh();
			if (goLive && !loadError && current(goLive)) goLiveError = text;
			else {
				goLive = null;
				error = text;
			}
			return false;
		} finally {
			busyId = null;
		}
	}

	function onApprove(a: ApprovalRecord): void {
		if (needsGoLive(a)) {
			goLiveError = null;
			goLive = a;
			return;
		}
		void decide(a, 'approve');
	}

	function onDeny(a: ApprovalRecord): void {
		// Denying a strategy move arms an escalating cooldown, so it takes a reason.
		if (isStrategyLifecycleType(a.approval_type)) {
			denyPickerId = denyPickerId === a.id ? null : a.id;
			return;
		}
		void decide(a, 'deny');
	}

	async function confirmGoLive(ceilingUsd: number): Promise<void> {
		if (!goLive) return;
		const ok = await decide(goLive, 'approve', undefined, { confirm: 'GO LIVE', live_notional_ceiling_usd: ceilingUsd });
		if (ok) goLive = null;
	}
</script>

{#if !loaded && (showEmpty || focusId !== null)}
	<p class="m-0 text-[13px] text-sc-ink2" role="status">Checking pending decisions…</p>
{:else if loaded && (approvals.length > 0 || loadError || error || message || showEmpty || focusId !== null)}
	<article id="decisions" class="overflow-hidden rounded-md border border-[#e7b24a]/40 bg-sc-panel" data-testid="decisions-panel">
		<header class="flex flex-wrap items-center justify-between gap-2 border-b border-sc-line px-3.5 py-2.5">
			<h2 class="flex items-center gap-2 text-[13px] font-semibold text-sc-ink">
				Waiting for your decision
				{#if approvals.length > 0}
					<span class="rounded-full bg-[#e7b24a]/15 px-1.5 font-plex-mono text-[11px] font-medium text-[#e7b24a]">{approvals.length}</span>
				{/if}
			</h2>
			<button type="button" class="text-[12px] text-sc-ink2 hover:underline disabled:opacity-50" disabled={loading || busyId !== null} on:click={() => void refresh()} data-testid="decisions-refresh">
				{loading ? 'Checking…' : loadError ? 'Retry decisions' : 'Refresh decisions'}
			</button>
		</header>
		{#if loadError}
			<p class="m-0 border-b border-sc-line px-3.5 py-2 text-[12px] text-[#f2956f]" role="alert">Decisions unavailable. {loadError} Retry before taking action.</p>
		{:else if focusId !== null && !message && !approvals.some((a) => a.id === focusId)}
			<p class="m-0 border-b border-sc-line px-3.5 py-2 text-[12px] text-sc-ink2" role="status">Request #{focusId} is no longer pending or could not be found.</p>
		{/if}
		{#if error}
			<p role="alert" class="m-0 border-b border-sc-line px-3.5 py-2 text-[12px] text-[#f2956f]" data-testid="decisions-error">{error}</p>
		{/if}
		{#if message}
			<p class="m-0 border-b border-sc-line px-3.5 py-2 text-[12px] text-sc-ink2" data-testid="decisions-message">{message}</p>
		{/if}
		{#if approvals.length === 0 && !loadError}
			<p class="m-0 px-3.5 py-3 text-[12px] text-sc-ink3">No pending decisions. New requests from agents will appear here.</p>
		{:else if approvals.length > 0}
			<ul class="m-0 list-none divide-y divide-sc-line p-0">
				{#each approvals as a (a.id)}
					<li id="decision-{a.id}" class="px-3.5 py-2.5" data-testid="decision-item">
						<div class="flex flex-wrap items-start justify-between gap-x-3 gap-y-1.5">
							<div class="min-w-0 flex-auto break-words sm:flex-1">
								<span class="block text-[12.5px] font-medium text-sc-ink">{headline(a)}</span>
								{#if a.reason}
									<p class="m-0 mt-0.5 line-clamp-2 text-[11.5px] text-sc-ink2" title={a.reason}>{a.reason}</p>
								{/if}
								<span class="block text-[11px] text-sc-ink3">
									{a.actor ? `Asked by ${a.actor}` : 'Asked'} {ago(a.created_at, Date.now())}{a.expires_at ? expired(a, checkedAt) ? ' · deadline passed or invalid' : ` · expires ${new Date(a.expires_at).toLocaleString()}` : ''}
								</span>
							</div>
							<div class="flex flex-wrap gap-1.5">
								<button
									type="button"
									class="rounded border border-sc-line2 px-2 py-0.5 text-[11px] text-sc-ink2 hover:border-sc-ink3 hover:text-sc-ink"
									aria-expanded={open.has(a.id)}
									on:click={() => toggle(a.id)}
								>{open.has(a.id) ? 'Hide details' : 'Details'}</button>
								<button
									type="button"
									class="rounded border border-[#7fb2ff]/45 px-2 py-0.5 text-[11px] text-[#a9cbff] hover:border-[#7fb2ff] hover:bg-[#7fb2ff]/10 disabled:opacity-50"
									disabled={busyId !== null || Boolean(loadError) || expired(a, checkedAt)}
									data-testid="decision-approve"
									on:click={() => onApprove(a)}
								>{busyId === a.id ? 'Working…' : approveLabel(a)}</button>
								<button
									type="button"
									class="rounded border border-sc-line2 px-2 py-0.5 text-[11px] text-sc-ink2 hover:border-sc-ink hover:text-sc-ink disabled:opacity-50"
									disabled={busyId !== null || Boolean(loadError) || expired(a, checkedAt)}
									data-testid="decision-deny"
									on:click={() => onDeny(a)}
								>{denyLabel(a)}</button>
							</div>
						</div>
						{#if denyPickerId === a.id}
							<div class="mt-2">
								<DenyReasonPicker
									busy={busyId === a.id}
									on:confirm={(event) => { denyPickerId = null; void decide(a, 'deny', event.detail.reason); }}
									on:cancel={() => (denyPickerId = null)}
								/>
							</div>
						{/if}
						{#if open.has(a.id)}
							<div class="mt-2 text-xs">
								{#if a.approval_type === 'skill_update_proposal' && a.payload && typeof a.payload === 'object'}
									<SkillUpdateProposalCard payload={a.payload} />
								{:else if payloadRenderer(a.approval_type) && a.payload && typeof a.payload === 'object'}
									<svelte:component this={payloadRenderer(a.approval_type)} approval={a} />
								{:else}
									<pre class="max-h-40 overflow-auto whitespace-pre-wrap rounded-md border border-sc-line bg-sc-bg p-2 text-[11px] text-sc-ink2">{JSON.stringify(a.payload ?? {}, null, 2)}</pre>
								{/if}
								{#if a.target_type === 'strategy' && a.target_id}
									<a class="mt-1.5 inline-block text-[11px] text-sc-ink3 hover:text-sc-ink hover:underline" href={`/lab/strategy/${encodeURIComponent(a.target_id)}`}>Open strategy →</a>
								{/if}
							</div>
						{/if}
					</li>
				{/each}
			</ul>
		{/if}
	</article>
{/if}

{#if goLive}
	<GoLiveApprovalDialog
		approval={goLive}
		busy={busyId === goLive.id}
		errorMessage={goLiveError}
		on:cancel={() => (goLive = null)}
		on:confirm={(event) => void confirmGoLive(event.detail.ceilingUsd)}
	/>
{/if}
