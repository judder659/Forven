<script lang="ts">
	import { onDestroy } from 'svelte';
	import { getMarketInspection, type MarketInspection, type Venue } from '$lib/api/exchangeAccount';
	import { stamp } from './display';

	export let network:Venue;
	export let accountTag:string;
	export let markets:number;
	let result:MarketInspection|null=null;
	let issue='';
	let controller:AbortController|null=null;
	let timer:ReturnType<typeof setTimeout>;
	const reasons = {
		above_limit:'Above pilot limit', requires_cross:'Cross margin required',
		isolated_proof_required:'Verify 1× isolated margin and stops', unsupported_isolated_leverage:'Only 1× isolated is supported',
		leverage_review:'Leverage differs', missing_binding:'Strategy limits unverified', unverified:'Unavailable'
	};

	function reset() {
		controller?.abort();
		controller=null;
		clearTimeout(timer);
		result=null;
		issue='';
	}
	onDestroy(reset);

	async function check(event:Event) {
		if (!(event.currentTarget as HTMLDetailsElement).open) { reset(); return; }
		if (controller) return;
		const pending = new AbortController();
		const start=performance.now();
		controller=pending;
		issue='';
		try {
			const data=await getMarketInspection(pending.signal);
			if(pending.signal.aborted) return;
			const left=data.valid_ms-Math.ceil(performance.now()-start);
			if (data.activation_allowed!==false || data.version!==1 || data.network!==network || data.account_tag!==accountTag
				|| !Number.isSafeInteger(data.observed_ms) || data.observed_ms<=0 || !Number.isSafeInteger(left)
				|| left<=0 || left>120000 || !Array.isArray(data.rows) || data.rows.length!==markets
				|| new Set(data.rows.map(r=>r.asset)).size!==markets || !data.rows.every(row=>
					/^[A-Z0-9]{1,16}$/.test(row.asset) && Array.isArray(row.issues) && row.issues.every(i=>Object.hasOwn(reasons,i))
					&& (row.mode===null ? row.leverage===null && row.issues.includes('unverified')
						: ['cross','isolated'].includes(row.mode) && Number.isSafeInteger(row.leverage) && (row.leverage ?? 0)>0)
					&& (row.tested===null || (Array.isArray(row.tested) && row.tested.every(t=>typeof t==='string' && /^\d+(\.\d+)?$/.test(t))))))
				throw Error('Unverified market data');
			result=data;
			timer=setTimeout(()=>{
				result=null;
				issue='Settings expired. Reopen this section to check again.';
			},left);
		} catch {
			if (!pending.signal.aborted) issue='Market settings unavailable. Reopen this section in a minute to try again.';
		} finally {
			if(controller===pending) controller=null;
		}
	}
</script>

<details class="min-w-0 border-t border-sc-line pt-2" on:toggle={check} data-testid="pool-market-settings">
	<summary class="cursor-pointer font-medium text-sc-accent">Check margin mode and leverage · {markets} markets</summary>
	{#if result}
		<p class="my-2 text-sc-ink2">Read only · {stamp(result.observed_ms)} · Tested strategy leverage and current exchange settings are shown separately.</p>
		<div class="grid gap-2 md:grid-cols-2">
		{#each result.rows as row (row.asset)}
			<div class="grid grid-cols-[minmax(3rem,.4fr)_minmax(5rem,.8fr)_minmax(6rem,1fr)] items-baseline gap-1 rounded border border-sc-line px-2 py-1.5 tabular-nums">
				<strong class="text-sc-ink">{row.asset}</strong>
				<span>Tested {row.tested?.length ? row.tested.join('× / ')+'×' : '—'}</span>
				<span>{row.mode ? row.mode+' '+row.leverage+'×' : 'Unknown'}</span>
				{#if row.issues.length}<span class="col-span-3 text-amber-300">{row.issues.map(i=>reasons[i]).join(' · ')}</span>{/if}
			</div>
		{/each}
		</div>
	{:else}
		<p role="status" class="py-2 text-sc-ink2">{issue || 'Reading exchange settings…'}</p>
	{/if}
</details>
