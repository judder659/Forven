<script lang="ts">
	import { onMount } from 'svelte';
	import { accessTarget, checkAccess, signIn, type DashboardAccess } from '$lib/api/browserAccess';

	export let access: DashboardAccess | null;
	const target = accessTarget();
	const local = ['localhost', '127.0.0.1', '[::1]'].includes(target.hostname);
	let apiKey = '';
	let operatorKey = '';
	let pending = false;
	let error = '';
	let disposed = false;
	let timer: ReturnType<typeof setTimeout> | null = null;
	let retryDelay = 1_000;

	async function retry(): Promise<void> {
		if (pending || disposed) return;
		if (timer !== null) clearTimeout(timer);
		pending = true;
		const next = await checkAccess();
		if (disposed) return;
		pending = false;
		if (next?.granted) {
			window.location.reload();
			return;
		}
		access = next;
		if (!access) {
			timer = setTimeout(retry, retryDelay);
			retryDelay = Math.min(30_000, retryDelay * 2);
		}
	}

	onMount(() => {
		if (!access) timer = setTimeout(retry, retryDelay);
		return () => {
			disposed = true;
			if (timer !== null) clearTimeout(timer);
		};
	});

	async function submit(): Promise<void> {
		if (pending || !access) return;
		error = '';
		pending = true;
		try {
			await signIn({ apiKey: apiKey.trim(), operatorKey: operatorKey.trim() });
			apiKey = operatorKey = '';
			if (!disposed) window.location.reload();
		} catch (cause) {
			error = cause instanceof Error ? cause.message : 'Check both keys and try again.';
			pending = false;
		}
	}
</script>

<main class="grid h-dvh place-items-center overflow-y-auto bg-sc-bg p-4 text-sc-ink">
	<section class="terminal-card w-full max-w-md space-y-5 p-5 sm:p-7" aria-labelledby="access-title">
		<div>
			<h1 id="access-title" class="text-xl font-semibold">
				{!access ? 'Connecting to Forven' : access.configured ? 'Sign in to Forven' : 'Access keys need attention'}
			</h1>
			<p class="mt-1 break-all font-mono text-xs text-sc-ink2">{target.href}</p>
		</div>
		{#if !access || !access.configured}
			<p class="text-sm text-sc-ink2" role="status">
				{!access
					? 'Waiting for the backend. Make sure Forven is running and the dashboard and server are on the same version.'
					: 'This dashboard needs operator access. Set FORVEN_API_KEY and FORVEN_OPERATOR_KEY on the server, then restart Forven.'}
			</p>
			<button class="terminal-button" disabled={pending} on:click={retry}>{pending ? 'Checking…' : 'Retry connection'}</button>
		{:else}
			<p class="text-sm text-sc-ink2">Use the access keys configured on this Forven server. Your sign-in lasts for this tab. Never enter an exchange wallet key here.</p>
			{#if !local && target.protocol !== 'https:'}
				<p class="rounded border border-amber-700 bg-amber-500/10 p-3 text-sm text-amber-300" role="alert">This connection is unencrypted. Use HTTPS or a trusted local tunnel before entering keys.</p>
			{/if}
			<form class="space-y-4" on:submit|preventDefault={submit}>
				{#if access.api_required}
					<label class="block text-sm">Forven API key
						<input class="terminal-input mt-1 block w-full" type="password" bind:value={apiKey} required autocomplete="off" disabled={pending} />
					</label>
				{/if}
				{#if access.operator_required}
					<label class="block text-sm">Forven operator key
						<input class="terminal-input mt-1 block w-full" type="password" bind:value={operatorKey} required autocomplete="off" disabled={pending} />
					</label>
				{/if}
				{#if error}<p class="text-sm text-red-400" role="alert">{error}</p>{/if}
				<button class="terminal-button-primary w-full justify-center" type="submit" disabled={pending}>{pending ? 'Checking keys…' : 'Sign in'}</button>
			</form>
		{/if}
	</section>
</main>
