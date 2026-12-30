<script lang="ts">
	export let topInset = 0;
	function openProviderSetup() {
		closeAssistant();
		const back = location.pathname + location.search + location.hash;
		void goto('/agents?tab=providers&from=' + encodeURIComponent(back));
	}
	import { tick } from 'svelte';
	import { fly } from 'svelte/transition';
	import { goto } from '$app/navigation';
	import {
		activateAssistantThread,
		archiveAssistantThread,
		confirmAssistantAction,
		createOrGetAssistantThread,
		getAssistantStatus,
		listAssistantMessages,
		listAssistantThreads,
		setAssistantCostCap,
		streamAssistantSend,
		type AssistantMessage,
		type AssistantStatus,
		type AssistantStreamEvent,
		type AssistantThread,
	} from '$lib/api/assistant';
	import {
		assistantUI,
		closeAssistant,
		setAssistantWidth,
		toggleAssistantWide,
		WIDE_ASSISTANT_WIDTH,
	} from '$lib/stores/assistantUI';
	import { backendConnected } from '$lib/stores';
	import { pageContext, type PageContext } from '$lib/stores/pageContext';
	import { incrementChatUnread, markChatRead } from '$lib/stores/chatStore';
	import { renderMarkdown } from '$lib/utils/markdown';
	import {
		buildContextualSuggestions,
		formatRelativeTime,
		getActionMeta,
		getToolDisplay,
	} from '$lib/utils/assistantHelpers';

	type ActionStatus = 'pending' | 'confirming' | 'executed' | 'failed' | 'rejected' | 'approved';

	type ToolStep = {
		toolName: string;
		label: string;
		activeLabel: string;
		inputSummary?: string;
		output?: string;
		done: boolean;
	};

	type UIMsg = {
		kind: 'user' | 'assistant' | 'steps' | 'action' | 'error';
		content: string;
		steps?: ToolStep[];
		expanded?: boolean;
		actionId?: string;
		actionName?: string;
		actionInput?: Record<string, unknown>;
		actionStatus?: ActionStatus;
		summary?: string;
		errorCode?: string;
		retryText?: string;
		ts: string;
	};

	let threadId: string | null = null;
	let messages: UIMsg[] = [];
	let input = '';
	let sending = false;
	let allowActions = true;
	let loadingHistory = false;
	let initError = '';
	let liveAssistantIdx: number | null = null;
	let liveStepsIdx: number | null = null;
	let lastUserPrompt = '';
	let abortController: AbortController | null = null;

	let messagesEl: HTMLDivElement;
	let textareaEl: HTMLTextAreaElement;
	let openedOnce = false;
	let lastHandledSendKey = 0;
	let lastHandledPrefillKey = 0;

	let status: AssistantStatus | null = null;
	let showHistory = false;
	let loadingThreads = false;
	let threadList: AssistantThread[] = [];
	let showQuickBar = false;
	let copiedIdx: number | null = null;
	let resizing = false;

	$: open = $assistantUI.open;
	$: panelWidth = $assistantUI.width;
	$: isWide = panelWidth >= WIDE_ASSISTANT_WIDTH - 20;
	$: contextLabel = buildContextLabel($pageContext);
	$: suggestions = buildContextualSuggestions($pageContext);
	$: spendRatio = status && status.cap_usd > 0 ? status.thread_cost_usd / status.cap_usd : 0;
	$: statusTone = !$backendConnected
		? 'offline'
		: status && !status.ready
			? 'warn'
			: 'ready';
	$: modelLabel = status?.model
		? status.model.split('/').pop() || status.model
		: status?.provider || '';

	function buildContextLabel(pc: PageContext): string {
		const kind = (pc?.page_kind || '').replace(/_/g, ' ');
		const ent = pc?.entity?.label || pc?.entity?.id;
		return ent ? `${kind} · ${ent}` : kind;
	}

	function fmtTime(iso: string): string {
		try {
			return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
		} catch {
			return iso;
		}
	}

	function compactJson(obj: unknown): string {
		try {
			const s = JSON.stringify(obj);
			if (!s || s === '{}') return '';
			return s.length > 140 ? s.slice(0, 140) + '…' : s;
		} catch {
			return '';
		}
	}

	function scrollToBottom() {
		if (messagesEl) {
			requestAnimationFrame(() => {
				if (messagesEl) messagesEl.scrollTop = messagesEl.scrollHeight;
			});
		}
	}

	function resizeTextarea() {
		if (!textareaEl) return;
		textareaEl.style.height = 'auto';
		textareaEl.style.height = `${Math.min(textareaEl.scrollHeight, 128)}px`;
	}

	async function focusInput() {
		await tick();
		if (textareaEl) {
			textareaEl.focus();
			resizeTextarea();
		}
	}

	function pushMsg(m: UIMsg): number {
		messages = [...messages, m];
		scrollToBottom();
		return messages.length - 1;
	}

	function updateMsg(i: number, patch: Partial<UIMsg>) {
		if (i < 0 || i >= messages.length) return;
		const copy = [...messages];
		copy[i] = { ...copy[i], ...patch };
		messages = copy;
		scrollToBottom();
	}

	function toggleStepsExpanded(idx: number) {
		if (idx < 0 || idx >= messages.length) return;
		const copy = [...messages];
		copy[idx] = { ...copy[idx], expanded: !copy[idx].expanded };
		messages = copy;
	}

	function mapHistory(history: AssistantMessage[]): UIMsg[] {
		const out: UIMsg[] = [];
		for (const m of history) {
			if (m.role === 'user') {
				out.push({ kind: 'user', content: m.content, ts: m.created_at });
			} else if (m.role === 'assistant') {
				if (m.content.trim()) {
					out.push({ kind: 'assistant', content: m.content, ts: m.created_at });
				}
			} else if (m.role === 'tool') {
				if (m.content.startsWith('PENDING_CONFIRMATION')) continue;
				const toolName = m.tool_call?.name || 'tool';
				const display = getToolDisplay(toolName);
				const step: ToolStep = {
					toolName,
					label: display.label,
					activeLabel: display.activeLabel,
					inputSummary: compactJson(m.tool_call?.input),
					output: m.content,
					done: true,
				};
				const prev = out[out.length - 1];
				if (prev && prev.kind === 'steps' && prev.steps) {
					prev.steps = [...prev.steps, step];
					prev.ts = m.created_at;
				} else {
					out.push({
						kind: 'steps',
						content: '',
						steps: [step],
						expanded: false,
						ts: m.created_at,
					});
				}
			} else if (m.role === 'action') {
				out.push({
					kind: 'action',
					content: m.content,
					actionId: m.id,
					actionName: m.tool_call?.name,
					actionInput: m.tool_call?.input,
					summary: m.tool_call?.summary || m.content,
					actionStatus: (m.status as ActionStatus) || 'pending',
					ts: m.created_at,
				});
			}
		}
		return out;
	}

	async function refreshStatus(tid?: string | null) {
		try {
			status = await getAssistantStatus(tid ?? threadId);
		} catch {
			// best-effort; backendConnected store tracks connectivity
		}
	}

	async function ensureThread(): Promise<string | null> {
		if (threadId) return threadId;
		loadingHistory = true;
		initError = '';
		try {
			const t = await createOrGetAssistantThread({ pageRoute: $pageContext.route });
			threadId = t.id;
			messages = mapHistory(await listAssistantMessages(t.id));
			void refreshStatus(t.id);
			return t.id;
		} catch (err) {
			initError = String(err);
			return null;
		} finally {
			loadingHistory = false;
			scrollToBottom();
		}
	}

	function appendLiveStep(step: ToolStep) {
		if (liveStepsIdx !== null && messages[liveStepsIdx]?.kind === 'steps') {
			const cur = messages[liveStepsIdx];
			updateMsg(liveStepsIdx, {
				steps: [...(cur.steps ?? []), step],
				ts: new Date().toISOString(),
			});
		} else {
			liveStepsIdx = pushMsg({
				kind: 'steps',
				content: '',
				steps: [step],
				expanded: false,
				ts: new Date().toISOString(),
			});
		}
	}

	function completeLiveStep(toolName: string, output: string) {
		if (liveStepsIdx !== null && messages[liveStepsIdx]?.kind === 'steps') {
			const cur = messages[liveStepsIdx];
			const steps = [...(cur.steps ?? [])];
			for (let i = steps.length - 1; i >= 0; i--) {
				if (steps[i].toolName === toolName && !steps[i].done) {
					steps[i] = { ...steps[i], output, done: true };
					updateMsg(liveStepsIdx, { steps, ts: new Date().toISOString() });
					return;
				}
			}
		}
		const display = getToolDisplay(toolName);
		appendLiveStep({
			toolName,
			label: display.label,
			activeLabel: display.activeLabel,
			output,
			done: true,
		});
	}

	function onEvent(ev: AssistantStreamEvent) {
		if (ev.type === 'assistant_token') {
			liveStepsIdx = null;
			if (liveAssistantIdx === null) {
				liveAssistantIdx = pushMsg({
					kind: 'assistant',
					content: ev.content,
					ts: new Date().toISOString(),
				});
			} else {
				updateMsg(liveAssistantIdx, {
					content: messages[liveAssistantIdx].content + ev.content,
				});
			}
		} else if (ev.type === 'tool_call') {
			liveAssistantIdx = null;
			const display = getToolDisplay(ev.name);
			appendLiveStep({
				toolName: ev.name,
				label: display.label,
				activeLabel: display.activeLabel,
				inputSummary: compactJson(ev.input),
				done: false,
			});
		} else if (ev.type === 'tool_result') {
			liveAssistantIdx = null;
			completeLiveStep(ev.name, ev.output);
		} else if (ev.type === 'action_proposed') {
			liveAssistantIdx = null;
			liveStepsIdx = null;
			pushMsg({
				kind: 'action',
				content: ev.summary,
				actionId: ev.action_id,
				actionName: ev.name,
				actionInput: ev.input,
				summary: ev.summary,
				actionStatus: 'pending',
				ts: new Date().toISOString(),
			});
		} else if (ev.type === 'navigate') {
			if (ev.route && ev.route.startsWith('/') && !ev.route.startsWith('//')) {
				liveAssistantIdx = null;
				const display = getToolDisplay('open_app_page');
				appendLiveStep({
					toolName: 'navigate',
					label: `${display.label} ${ev.route}`,
					activeLabel: display.activeLabel,
					output: `Opened ${ev.route}`,
					done: true,
				});
				void goto(ev.route);
			}
		} else if (ev.type === 'error') {
			liveAssistantIdx = null;
			liveStepsIdx = null;
			pushMsg({
				kind: 'error',
				content: ev.message,
				errorCode: ev.code,
				retryText: lastUserPrompt,
				ts: new Date().toISOString(),
			});
		} else if (ev.type === 'done') {
			liveAssistantIdx = null;
			liveStepsIdx = null;
		}
	}

	async function send(text?: string) {
		const body = (text ?? input).trim();
		if (!body || sending) return;
		const tid = await ensureThread();
		if (!tid) {
			pushMsg({
				kind: 'error',
				content: initError || 'Could not open the assistant.',
				retryText: body,
				ts: new Date().toISOString(),
			});
			return;
		}
		if (text === undefined) {
			input = '';
			await tick();
			resizeTextarea();
		}
		showHistory = false;
		lastUserPrompt = body;
		sending = true;
		pushMsg({ kind: 'user', content: body, ts: new Date().toISOString() });
		liveAssistantIdx = null;
		liveStepsIdx = null;
		abortController = new AbortController();
		try {
			await streamAssistantSend(
				tid,
				body,
				$pageContext,
				onEvent,
				allowActions,
				abortController.signal,
			);
		} catch (err) {
			const isAbort =
				err instanceof DOMException && err.name === 'AbortError' ||
				String(err).toLowerCase().includes('aborted');
			if (isAbort) {
				// Mark any in-flight step done so the spinner stops cleanly.
				if (liveStepsIdx !== null && messages[liveStepsIdx]?.steps) {
					const doneSteps = messages[liveStepsIdx].steps!.map((s) => ({ ...s, done: true }));
					updateMsg(liveStepsIdx, { steps: doneSteps });
				}
				pushMsg({
					kind: 'assistant',
					content: '_Stopped._',
					ts: new Date().toISOString(),
				});
			} else {
				pushMsg({
					kind: 'error',
					content: String(err),
					retryText: body,
					ts: new Date().toISOString(),
				});
			}
		} finally {
			sending = false;
			abortController = null;
			liveAssistantIdx = null;
			liveStepsIdx = null;
			void refreshStatus(tid);
			if (!open) incrementChatUnread();
		}
	}

	function stopStream() {
		if (abortController) {
			abortController.abort();
		}
	}

	async function raiseCapAndRetry(retryText?: string) {
		const current = status?.cap_usd ?? 5;
		const nextCap = Math.round((current + 5) * 100) / 100;
		try {
			await setAssistantCostCap(nextCap);
			await refreshStatus(threadId);
			if (retryText) {
				void send(retryText);
			}
		} catch (err) {
			pushMsg({ kind: 'error', content: `Could not update cost cap: ${err}`, ts: new Date().toISOString() });
		}
	}

	async function confirm(idx: number, approve: boolean) {
		const m = messages[idx];
		if (!m?.actionId || !threadId || m.actionStatus !== 'pending') return;
		updateMsg(idx, { actionStatus: 'confirming' });
		try {
			const r = await confirmAssistantAction(threadId, m.actionId, approve);
			updateMsg(idx, {
				actionStatus: (r.status as ActionStatus) || (approve ? 'executed' : 'rejected'),
			});
			const note = approve && r.output ? `${r.message}\n\n${r.output}` : r.message;
			if (note) pushMsg({ kind: 'assistant', content: note, ts: new Date().toISOString() });
		} catch (err) {
			updateMsg(idx, { actionStatus: 'failed' });
			pushMsg({ kind: 'error', content: String(err), ts: new Date().toISOString() });
		}
	}

	async function newThread() {
		if (sending) return;
		showHistory = false;
		if (threadId) {
			try {
				await archiveAssistantThread(threadId);
			} catch {
				// best-effort
			}
		}
		threadId = null;
		messages = [];
		await ensureThread();
		void focusInput();
	}

	async function toggleHistory() {
		if (showHistory) {
			showHistory = false;
			return;
		}
		showHistory = true;
		loadingThreads = true;
		try {
			threadList = await listAssistantThreads(20);
		} catch {
			threadList = [];
		} finally {
			loadingThreads = false;
		}
	}

	async function selectThread(targetId: string) {
		if (sending) return;
		showHistory = false;
		if (targetId === threadId) return;
		loadingHistory = true;
		try {
			await activateAssistantThread(targetId);
			threadId = targetId;
			messages = mapHistory(await listAssistantMessages(targetId));
			void refreshStatus(targetId);
		} catch (err) {
			pushMsg({ kind: 'error', content: `Could not switch thread: ${err}`, ts: new Date().toISOString() });
		} finally {
			loadingHistory = false;
			scrollToBottom();
		}
	}

	function sendChip(text: string) {
		if (sending) return;
		showQuickBar = false;
		void send(text);
	}

	async function copyText(text: string, idx: number) {
		try {
			await navigator.clipboard.writeText(text);
			copiedIdx = idx;
			setTimeout(() => {
				if (copiedIdx === idx) copiedIdx = null;
			}, 1500);
		} catch {
			// clipboard unavailable
		}
	}

	function handleMarkdownClick(e: MouseEvent) {
		const target = e.target as HTMLElement | null;
		const anchor = target?.closest?.('a') as HTMLAnchorElement | null;
		if (!anchor) return;
		const href = anchor.getAttribute('href') || '';
		if (href.startsWith('/') && !href.startsWith('//')) {
			e.preventDefault();
			void goto(href);
		}
	}

	function handleKeydown(e: KeyboardEvent) {
		if (e.key === 'Enter' && !e.shiftKey) {
			e.preventDefault();
			void send();
		}
		if (e.key === 'Escape') {
			if (showHistory) {
				showHistory = false;
			} else {
				closeAssistant();
			}
		}
	}

	function startResize(e: PointerEvent) {
		e.preventDefault();
		resizing = true;
		const onMove = (ev: PointerEvent) => {
			const nextWidth = window.innerWidth - ev.clientX;
			setAssistantWidth(nextWidth);
		};
		const onUp = () => {
			resizing = false;
			window.removeEventListener('pointermove', onMove);
			window.removeEventListener('pointerup', onUp);
		};
		window.addEventListener('pointermove', onMove);
		window.addEventListener('pointerup', onUp);
	}

	function stepsSummary(steps: ToolStep[]): string {
		if (!steps.length) return 'Working…';
		const running = steps.find((s) => !s.done);
		if (running) return running.activeLabel;
		const uniqueLabels = Array.from(new Set(steps.map((s) => s.label)));
		const head = uniqueLabels.slice(0, 2).join(', ');
		const extra = uniqueLabels.length > 2 ? ` +${uniqueLabels.length - 2} more` : '';
		return `${head}${extra} (${steps.length} ${steps.length === 1 ? 'step' : 'steps'})`;
	}

	function actionStatusLabel(s?: ActionStatus): string {
		switch (s) {
			case 'executed':
				return '✓ Executed';
			case 'approved':
				return '✓ Approved';
			case 'failed':
				return '✗ Failed';
			case 'rejected':
				return 'Cancelled';
			case 'confirming':
				return 'Working…';
			default:
				return '';
		}
	}

	// Lifecycle: open the persistent thread + history once, on first open.
	$: if (open && !openedOnce) {
		openedOnce = true;
		markChatRead();
		void ensureThread();
	}
	$: if (open) {
		markChatRead();
		scrollToBottom();
		void focusInput();
	}
	// Prefill without auto-send: openAssistant(prefill, false).
	$: if (open && $assistantUI.prefillKey !== lastHandledPrefillKey) {
		lastHandledPrefillKey = $assistantUI.prefillKey;
		if ($assistantUI.prefill) {
			input = $assistantUI.prefill;
			void focusInput();
		}
	}
	// Quick-action auto-send: openAssistant(prefill, true).
	$: if (open && $assistantUI.sendKey !== lastHandledSendKey) {
		lastHandledSendKey = $assistantUI.sendKey;
		if ($assistantUI.prefill && !sending) void send($assistantUI.prefill);
	}
</script>

{#if open}
	<!-- Panel: no backdrop — the layout pushes the page content over (padding-right
	     in +layout.svelte) so the app stays fully usable alongside the chat. -->
	<div
		data-helper-panel
		on:outrostart={(event) => { event.currentTarget.inert = true; event.currentTarget.style.pointerEvents = 'none'; }}
		on:introstart={(event) => { event.currentTarget.inert = false; event.currentTarget.style.pointerEvents = ''; }}
		style:top={`${topInset}px`} class="fixed bottom-0 right-0 max-w-[92vw] bg-sc-panel border-l border-sc-line z-[9999] flex flex-col"
		style:width={`${panelWidth}px`}
		transition:fly={{ x: panelWidth, duration: 220 }}
	>
		<!-- Left-edge drag handle for resizing -->
		<div
			role="separator"
			aria-orientation="vertical"
			aria-label="Resize assistant panel"
			title="Drag to resize"
			on:pointerdown={startResize}
			class="absolute top-0 left-0 w-1.5 h-full cursor-col-resize hover:bg-sc-ink3/30 transition-colors z-20 {resizing ? 'bg-sc-ink3/40' : ''}"
		></div>

		<!-- Header -->
		<div class="relative flex items-center justify-between px-3.5 py-2.5 border-b border-sc-line gap-2">
			<div class="flex items-center gap-2 min-w-0">
				<span
					class="w-2 h-2 rounded-full shrink-0 {statusTone === 'ready'
						? 'bg-emerald-400'
						: statusTone === 'warn'
							? 'bg-amber-400'
							: 'bg-red-400'}"
					title={statusTone === 'ready'
						? `Connected (${status?.provider}/${status?.model})`
						: statusTone === 'warn'
							? status?.reason || 'Model credentials missing'
							: 'Backend disconnected'}
				></span>
				<span class="text-sm font-bold text-sc-ink uppercase tracking-wider shrink-0">Forven</span>
				{#if modelLabel}
					<button
						type="button"
						on:click={openProviderSetup}
						class="hidden sm:inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-mono bg-sc-panel2 border border-sc-line text-sc-ink3 hover:text-sc-ink truncate max-w-[125px] transition-colors"
						title={`Active model: ${status?.provider}/${status?.model} — click to change in Agents`}
					>
						{modelLabel}
					</button>
				{/if}
			</div>

			<div class="flex items-center gap-1 shrink-0">
				<button
					type="button"
					class="rounded-md text-[11px] text-sc-ink2 hover:text-sc-ink border border-sc-line2 px-2 py-0.5 transition-colors disabled:opacity-40 {showHistory ? 'bg-sc-panel2 text-sc-ink' : ''}"
					on:click={toggleHistory}
					disabled={sending}
					title="Recent conversations"
				>
					History
				</button>
				<button
					type="button"
					class="rounded-md text-[11px] text-sc-ink2 hover:text-sc-ink border border-sc-line2 px-2 py-0.5 transition-colors disabled:opacity-40"
					on:click={newThread}
					disabled={sending}
					title="Archive this conversation and start fresh"
				>
					New
				</button>
				<button
					type="button"
					class="rounded-md p-1 text-sc-ink3 hover:text-sc-ink transition-colors"
					on:click={toggleAssistantWide}
					aria-label={isWide ? 'Use compact width' : 'Use wide width'}
					title={isWide ? 'Compact width' : 'Wide width'}
				>
					<svg class="w-3.5 h-3.5" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8">
						{#if isWide}
							<path stroke-linecap="round" stroke-linejoin="round" d="M13 6l-4 4 4 4M7 6v8" />
						{:else}
							<path stroke-linecap="round" stroke-linejoin="round" d="M7 6l4 4-4 4M13 6v8" />
						{/if}
					</svg>
				</button>
				<button
					type="button"
					class="p-1 text-sc-ink3 hover:text-sc-ink transition-colors"
					aria-label="Close assistant"
					title="Close (Esc)"
					on:click={closeAssistant}
				>
					<svg class="w-4 h-4" viewBox="0 0 20 20" fill="currentColor">
						<path fill-rule="evenodd" d="M4.293 4.293a1 1 0 011.414 0L10 8.586l4.293-4.293a1 1 0 111.414 1.414L11.414 10l4.293 4.293a1 1 0 01-1.414 1.414L10 11.414l-4.293 4.293a1 1 0 01-1.414-1.414L8.586 10 4.293 5.707a1 1 0 010-1.414z" clip-rule="evenodd" />
					</svg>
				</button>
			</div>

			<!-- Thread History Popover -->
			{#if showHistory}
				<div class="absolute top-full left-0 right-0 bg-sc-panel border-b border-sc-line shadow-xl z-30 max-h-72 overflow-y-auto">
					<div class="px-3.5 py-2 border-b border-sc-line flex items-center justify-between">
						<span class="font-plex-cond text-[11px] uppercase tracking-[0.08em] text-sc-ink3">Recent chats</span>
						<button type="button" class="text-[11px] text-sc-ink3 hover:text-sc-ink" on:click={() => (showHistory = false)}>Done</button>
					</div>
					{#if loadingThreads}
						<div class="px-3.5 py-4 text-xs text-sc-ink3">Loading…</div>
					{:else if threadList.length === 0}
						<div class="px-3.5 py-4 text-xs text-sc-ink3">No previous chats yet.</div>
					{:else}
						{#each threadList as t}
							<button
								type="button"
								on:click={() => selectThread(t.id)}
								class="w-full text-left px-3.5 py-2 border-b border-sc-line/60 hover:bg-sc-panel2 transition-colors flex items-center justify-between gap-2 {t.id === threadId ? 'bg-sc-panel2/80' : ''}"
							>
								<div class="min-w-0">
									<div class="text-xs text-sc-ink truncate flex items-center gap-1.5">
										{#if t.id === threadId}
											<span class="w-1.5 h-1.5 rounded-full bg-emerald-400 shrink-0"></span>
										{/if}
										<span class="truncate">{t.title || 'Untitled chat'}</span>
									</div>
									<div class="text-[10px] text-sc-ink3 mt-0.5">
										{t.message_count ?? 0} msgs · {formatRelativeTime(t.updated_at)}
									</div>
								</div>
								{#if t.id === threadId}
									<span class="text-[10px] text-emerald-400 shrink-0">Active</span>
								{/if}
							</button>
						{/each}
					{/if}
				</div>
			{/if}
		</div>

		<!-- Context & Readiness Strip -->
		<div class="px-3.5 py-1.5 border-b border-sc-line/80 bg-sc-panel2/40 flex items-center justify-between gap-2 text-[10px] text-sc-ink3">
			<div class="truncate">
				Viewing: <span class="text-sc-ink2 font-medium">{contextLabel || 'dashboard'}</span>
			</div>
			{#if status && spendRatio >= 0.65}
				<div class="flex items-center gap-1.5 shrink-0 {spendRatio >= 1 ? 'text-red-400' : 'text-amber-400'}">
					<span>${status.thread_cost_usd.toFixed(2)} / ${status.cap_usd.toFixed(2)}</span>
				</div>
			{/if}
		</div>

		{#if !$backendConnected}
			<div class="px-3.5 py-2 border-b border-red-900 bg-red-500/10 text-red-300 text-[11px] flex items-center justify-between gap-2">
				<span>Backend offline — waiting to reconnect.</span>
			</div>
		{:else if status && !status.ready}
			<div class="px-3.5 py-2 border-b border-amber-900 bg-amber-500/10 text-amber-300 text-[11px] flex items-center justify-between gap-2">
				<span class="min-w-0">{status.reason || 'Configure an AI provider to chat.'}</span>
				<button
					type="button"
					class="rounded px-2 py-0.5 border border-amber-700 text-amber-200 hover:bg-amber-500/20 shrink-0 transition-colors"
					on:click={openProviderSetup}
				>
					Connect provider
				</button>
			</div>
		{/if}

		<!-- Messages -->
		<div class="flex-1 overflow-y-auto px-3.5 py-3 space-y-3" bind:this={messagesEl}>
			{#if loadingHistory && messages.length === 0}
				<div class="text-center text-sc-ink3 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] mt-8">Opening…</div>
			{:else if messages.length === 0}
				<div class="text-center text-sc-ink3 text-xs mt-8 px-2">
					<div class="text-base font-bold uppercase tracking-widest mb-1.5 text-sc-ink">Forven Helper</div>
					<div class="leading-relaxed">
						Ask questions, inspect gates, or build &amp; backtest strategies — I can see
						<span class="text-sc-ink2 font-medium">{contextLabel || 'this page'}</span>.
					</div>
					<div class="mt-4 flex flex-wrap justify-center gap-1.5">
						{#each suggestions as suggestion}
							<button
								type="button"
								class="rounded-md px-2.5 py-1.5 text-[11px] border border-sc-line2 bg-sc-panel2 text-sc-ink2 hover:text-sc-ink hover:border-sc-ink3 transition-colors disabled:opacity-40"
								on:click={() => sendChip(suggestion)}
								disabled={sending}
							>
								{suggestion}
							</button>
						{/each}
					</div>
				</div>
			{/if}

			{#each messages as msg, idx}
				<div class="flex flex-col {msg.kind === 'user' ? 'items-end' : 'items-start'}">
					{#if msg.kind === 'steps' && msg.steps}
						{@const hasActive = msg.steps.some((s) => !s.done)}
						<div class="w-full max-w-[96%] rounded-md border border-sc-line bg-sc-panel2/70 text-xs">
							<button
								type="button"
								on:click={() => toggleStepsExpanded(idx)}
								class="w-full px-2.5 py-1.5 flex items-center justify-between gap-2 text-left text-[11px] text-sc-ink2 hover:text-sc-ink transition-colors"
							>
								<span class="flex items-center gap-2 min-w-0">
									{#if hasActive}
										<span class="w-3 h-3 border border-emerald-400 border-t-transparent rounded-full animate-spin shrink-0"></span>
									{:else}
										<span class="text-emerald-400 shrink-0">✓</span>
									{/if}
									<span class="truncate">{stepsSummary(msg.steps)}</span>
								</span>
								<span class="text-[10px] text-sc-ink3 shrink-0">{msg.expanded ? '▾' : '▸'}</span>
							</button>
							{#if msg.expanded}
								<div class="border-t border-sc-line px-2.5 py-2 space-y-2">
									{#each msg.steps as step}
										<div class="text-[11px]">
											<div class="flex items-center justify-between gap-2 text-sc-ink2">
												<span class="font-medium">{step.label}</span>
												<span class="font-mono text-[10px] text-sc-ink3">{step.toolName}</span>
											</div>
											{#if step.inputSummary}
												<div class="font-mono text-[10px] text-sc-ink3 mt-0.5 break-all">{step.inputSummary}</div>
											{/if}
											{#if step.output}
												<pre class="mt-1 p-1.5 rounded bg-sc-bg border border-sc-line/60 font-mono text-[10px] text-sc-ink2 whitespace-pre-wrap break-words max-h-40 overflow-y-auto">{step.output.length > 900 ? step.output.slice(0, 900) + '\n…' : step.output}</pre>
											{/if}
										</div>
									{/each}
								</div>
							{/if}
						</div>
					{:else if msg.kind === 'action'}
						{@const meta = getActionMeta(msg.actionName, msg.actionInput)}
						<div class="max-w-[96%] w-full rounded-md border {meta.tone === 'rose' ? 'border-red-900 bg-red-500/5' : meta.tone === 'sky' ? 'border-sky-900 bg-sky-500/5' : 'border-amber-900 bg-amber-500/5'} px-3 py-2.5 text-xs text-sc-ink">
							<div class="flex items-center justify-between gap-2 mb-1.5">
								<span class="font-plex-cond text-[10px] font-semibold uppercase tracking-[0.08em] px-1.5 py-0.5 rounded {meta.tone === 'rose' ? 'bg-red-500/15 text-red-300' : meta.tone === 'sky' ? 'bg-sky-500/15 text-sky-300' : 'bg-amber-500/15 text-amber-300'}">
									{meta.badge}
								</span>
								{#if msg.actionStatus !== 'pending'}
									<span class="text-[11px] font-medium {msg.actionStatus === 'failed' ? 'text-red-400' : msg.actionStatus === 'rejected' ? 'text-sc-ink3' : 'text-emerald-400'}">
										{actionStatusLabel(msg.actionStatus)}
									</span>
								{/if}
							</div>
							<div class="mb-2 text-sc-ink leading-snug whitespace-pre-wrap">{msg.summary || msg.content}</div>
							{#if meta.details.length > 0}
								<div class="mb-2.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[11px] bg-sc-bg/60 border border-sc-line/70 rounded px-2 py-1.5">
									{#each meta.details as item}
										<span class="text-sc-ink3">{item.label}</span>
										<span class="text-sc-ink font-mono break-all">{item.value}</span>
									{/each}
								</div>
							{/if}
							{#if msg.actionStatus === 'pending'}
								<div class="flex items-center gap-2">
									<button
										type="button"
										class="terminal-button-primary px-3 py-1 text-[11px] rounded"
										on:click={() => confirm(idx, true)}
									>
										Approve
									</button>
									<button
										type="button"
										class="terminal-button px-3 py-1 text-[11px] rounded"
										on:click={() => confirm(idx, false)}
									>
										Cancel
									</button>
								</div>
							{/if}
						</div>
					{:else if msg.kind === 'error'}
						<div class="max-w-[94%] rounded-md px-3 py-2 text-xs bg-red-500/5 border border-red-900 text-red-300">
							<div class="whitespace-pre-wrap break-words">{msg.content}</div>
							<div class="mt-2 flex flex-wrap items-center gap-2">
								{#if msg.errorCode === 'cost_cap'}
									<button
										type="button"
										class="rounded px-2 py-0.5 text-[11px] border border-sc-line2 bg-sc-panel2 text-sc-ink hover:border-sc-ink3 transition-colors"
										on:click={newThread}
									>
										Start new chat
									</button>
									<button
										type="button"
										class="rounded px-2 py-0.5 text-[11px] border border-red-800 text-red-200 hover:bg-red-500/15 transition-colors"
										on:click={() => raiseCapAndRetry(msg.retryText)}
									>
										Raise cap (+$5)
									</button>
								{:else if msg.retryText}
									<button
										type="button"
										class="rounded px-2 py-0.5 text-[11px] border border-red-800 text-red-200 hover:bg-red-500/15 transition-colors disabled:opacity-40"
										disabled={sending}
										on:click={() => send(msg.retryText)}
									>
										Retry
									</button>
								{/if}
							</div>
						</div>
					{:else if msg.kind === 'user'}
						<div class="max-w-[88%] rounded-md px-3 py-2 text-xs bg-sc-ink text-black whitespace-pre-wrap break-words">
							{msg.content}
						</div>
					{:else}
						<div class="group relative max-w-[94%] rounded-md px-3 py-2 text-xs bg-sc-panel2 border border-sc-line text-sc-ink2">
							{#if !msg.content && sending}
								<div class="flex items-center gap-2 text-sc-ink3">
									<div class="w-3 h-3 border border-sc-line2 border-t-transparent rounded-full animate-spin"></div>
									<span>Thinking…</span>
								</div>
							{:else}
								<!-- svelte-ignore a11y-click-events-have-key-events -->
								<!-- svelte-ignore a11y-no-static-element-interactions -->
								<div
									class="chat-markdown prose prose-invert prose-xs break-words"
									on:click={handleMarkdownClick}
								>
									{@html renderMarkdown(msg.content, { linkifyAppRefs: true })}
								</div>
								<button
									type="button"
									on:click={() => copyText(msg.content, idx)}
									class="opacity-0 group-hover:opacity-100 focus:opacity-100 absolute top-1.5 right-1.5 rounded px-1.5 py-0.5 text-[10px] bg-sc-bg/90 border border-sc-line text-sc-ink3 hover:text-sc-ink transition-opacity"
									title="Copy response"
								>
									{copiedIdx === idx ? 'Copied' : 'Copy'}
								</button>
							{/if}
						</div>
					{/if}
					<div class="text-[9px] text-sc-ink3 mt-0.5 px-1">{fmtTime(msg.ts)}</div>
				</div>
			{/each}

			{#if sending && liveAssistantIdx === null && liveStepsIdx === null}
				<div class="flex items-start">
					<div class="rounded-md px-3 py-2 text-xs bg-sc-panel2 border border-sc-line text-sc-ink3 flex items-center gap-2">
						<div class="w-3 h-3 border border-sc-line2 border-t-transparent rounded-full animate-spin"></div>
						<span>Thinking…</span>
					</div>
				</div>
			{/if}
		</div>

		<!-- Always-accessible contextual quick prompts (when conversation already has messages) -->
		{#if messages.length > 0 && suggestions.length > 0}
			<div class="border-t border-sc-line/70 px-3.5 py-1.5 bg-sc-panel2/30">
				<button
					type="button"
					on:click={() => (showQuickBar = !showQuickBar)}
					class="text-[10px] text-sc-ink3 hover:text-sc-ink2 flex items-center gap-1 transition-colors"
				>
					<span>{showQuickBar ? '▾' : '▸'}</span>
					<span>Quick prompts for {contextLabel || 'this page'}</span>
				</button>
				{#if showQuickBar}
					<div class="mt-1.5 flex flex-wrap gap-1.5">
						{#each suggestions as suggestion}
							<button
								type="button"
								class="rounded-md px-2 py-1 text-[11px] border border-sc-line2 bg-sc-panel2 text-sc-ink2 hover:text-sc-ink hover:border-sc-ink3 transition-colors disabled:opacity-40"
								on:click={() => sendChip(suggestion)}
								disabled={sending}
							>
								{suggestion}
							</button>
						{/each}
					</div>
				{/if}
			</div>
		{/if}

		<!-- Composer -->
		<div class="border-t border-sc-line px-3.5 py-2.5">
			<div class="flex items-center justify-between gap-2 mb-2">
				<div
					class="inline-flex rounded-md border border-sc-line2 bg-sc-bg p-0.5 text-[10px]"
					role="group"
					aria-label="Assistant mode"
				>
					<button
						type="button"
						class="px-2 py-0.5 rounded transition-colors {!allowActions ? 'bg-sc-ink text-black font-semibold' : 'text-sc-ink3 hover:text-sc-ink'}"
						on:click={() => (allowActions = false)}
						disabled={sending}
						title="Read-only answers, explanations, and page navigation"
					>
						Ask
					</button>
					<button
						type="button"
						class="px-2 py-0.5 rounded transition-colors {allowActions ? 'bg-emerald-500/20 text-emerald-300 font-semibold' : 'text-sc-ink3 hover:text-sc-ink'}"
						on:click={() => (allowActions = true)}
						disabled={sending}
						title="Can also create draft strategies, run backtests, and propose promotions"
					>
						Act
					</button>
				</div>
				<span class="text-[10px] text-sc-ink3 truncate">
					{allowActions ? 'Drafts & backtests run · promotions confirm' : 'Read-only · no changes'}
				</span>
			</div>

			<div class="flex items-end gap-2">
				<textarea
					bind:this={textareaEl}
					bind:value={input}
					on:input={resizeTextarea}
					on:keydown={handleKeydown}
					rows="1"
					placeholder={allowActions ? 'Ask, or tell me what to do…' : 'Ask a question about this page…'}
					class="flex-1 terminal-input text-xs resize-none leading-relaxed py-2 min-h-[36px] max-h-[128px]"
					disabled={sending}
				></textarea>
				{#if sending}
					<button
						type="button"
						class="rounded-md px-3 py-2 text-[12px] border border-red-800 bg-red-500/15 text-red-300 hover:bg-red-500/25 transition-colors shrink-0"
						on:click={stopStream}
						title="Stop generating"
					>
						Stop
					</button>
				{:else}
					<button
						type="button"
						class="terminal-button-primary px-3 py-2 text-[12px] disabled:opacity-30 shrink-0"
						on:click={() => send()}
						disabled={!input.trim()}
					>
						Send
					</button>
				{/if}
			</div>
			<div class="mt-1 flex items-center justify-between text-[9px] text-sc-ink3">
				<span>Enter to send · Shift+Enter for newline</span>
				<span>Ctrl+/ to toggle</span>
			</div>
		</div>
	</div>
{/if}

<style>
	.chat-markdown :global(p) { margin: 0.25em 0; }
	.chat-markdown :global(ul), .chat-markdown :global(ol) { margin: 0.25em 0; padding-left: 1.25em; }
	.chat-markdown :global(li) { margin: 0.1em 0; }
	.chat-markdown :global(code) { background: #181c23; padding: 0.1em 0.3em; border-radius: 2px; font-size: 0.9em; }
	.chat-markdown :global(pre) { background: #181c23; padding: 0.5em; border-radius: 3px; overflow-x: auto; margin: 0.4em 0; }
	.chat-markdown :global(pre code) { background: none; padding: 0; }
	.chat-markdown :global(h1), .chat-markdown :global(h2), .chat-markdown :global(h3) { font-size: 1em; font-weight: 600; margin: 0.4em 0 0.2em; }
	.chat-markdown :global(a) { color: #93c5fd; text-decoration: underline; text-underline-offset: 2px; }
	.chat-markdown :global(a:hover) { color: #dbeafe; }
	.chat-markdown :global(blockquote) { border-left: 2px solid #2a2f38; padding-left: 0.5em; margin: 0.3em 0; color: #aab1bc; }
	.chat-markdown :global(table) { border-collapse: collapse; margin: 0.3em 0; font-size: 0.9em; width: 100%; }
	.chat-markdown :global(th), .chat-markdown :global(td) { border: 1px solid #2a2f38; padding: 0.2em 0.5em; }
	.chat-markdown :global(hr) { border-color: #2a2f38; margin: 0.5em 0; }
</style>
