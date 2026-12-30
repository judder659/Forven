import {cleanup,render,screen,fireEvent} from '@testing-library/svelte';
import {afterEach,expect,it,vi} from 'vitest';
import {tick} from 'svelte';
import type {Writable} from 'svelte/store';
import {page} from '$app/stores';
import {pilot,type PilotState} from '$lib/stores/pilot';
import {snapshot} from './pilotFixture';
import Risk from '../routes/risk/+page.svelte';
import Live from '../routes/live-trades/+page.svelte';

vi.mock('$app/navigation',()=>({goto:vi.fn(),afterNavigate:vi.fn(),beforeNavigate:vi.fn()}));
vi.mock('$app/stores',async()=>({page:(await import('svelte/store')).writable()}));
vi.mock('$lib/stores/pilot',async()=>({pilot:(await import('svelte/store')).writable()}));
vi.mock('$lib/utils/realtime',()=>({createRealtimeRefresh:()=>({start:vi.fn(),stop:vi.fn()})}));
vi.mock('$lib/api',()=>({
  getPaperSessions:async()=>[],getForvenEquityHistory:async()=>({points:[]}),getForvenAllTrades:async()=>[],
  getForvenDashboard:async()=>({account:{network:'testnet',source:'exchange',account_scope:'a'.repeat(64)}}),
  getForvenRisk:async()=>({portfolio_budget_live:{allocator:'pool',shared_pool:{active:true}}}),
}));
vi.mock('$lib/api/dashboard',()=>({getSchedulerJobs:async()=>[]}));
vi.mock('$lib/api/desk',()=>({getFleet:async()=>null,getMarketContext:async()=>null,getJournal:async()=>({events:[]}),getDeskFills:async()=>({fills:[]})}));
vi.mock('$lib/api/probation',()=>({getProbationOverview:async()=>({shared_pool_active:true,strategies:[]})}));
vi.mock('$lib/stores/forvenWebSocket',async()=>{
  const {writable}=await import('svelte/store');
  return {forvenLivePrices:writable({}),forvenWsConnected:writable(false)};
});
const netting=vi.hoisted(()=>vi.fn());
vi.mock('$lib/api/liveNetting',async original=>({...await original<typeof import('$lib/api/liveNetting')>(),getLiveNetting:netting}));
afterEach(()=>{cleanup();vi.unstubAllGlobals();netting.mockReset()});
it.each([
  ['live-trades','local'],['risk?scope=live#netting','local'],
  ['live-trades','signed'],['risk?scope=live#netting','signed'],
])('can reach the replay review via the %s pool page using the %s view',async(path,mode)=>{
  const http=vi.fn(async (url:string)=>{
    if(url==='/api/portfolio/pool/account') return new Response(JSON.stringify({
      source:'hyperliquid',network:'testnet',account_tag:'ab0102030405',observed_ms:Date.now()-10,as_of_ms:Date.now(),
      valid_ms:25_000,activation_allowed:false,cash:{total:'2000',hold:'0'},margin:'0',positions:[],orders:[],fills:[]
    }),{status:200});
    return new Response('{}',{status:503});
  });
  vi.stubGlobal('fetch',http);
  netting.mockResolvedValue({
    enabled:true,active:true,allocator:'pool',shared_pool:{active:true},coins:[],
    settings:{live_netting_slots_override:0},entry_holds:{scanned_at:'2026-12-01T00:00:00Z',cohort_size:1,
      strategies:[{strategy_id:'S02118',engine_changed:true,has_position:true}]},
  });
  (page as unknown as Writable<unknown>).set({url:new URL('https://fixture.invalid/'+path),state:{}});
  const sample=snapshot(Date.now()).current!;
  sample.roster[0]={...sample.roster[0],stage:'normal',tier:'1',reviewed:true,holds:['engine_changed']};
  (pilot as unknown as Writable<PilotState>).set(mode==='signed'?
    {mode:'pool',reason:null,view:sample}:
    {mode:'pool',reason:'signed_status_required',view:null,localNetwork:'testnet'});
  if(path==='live-trades') render(Live); else render(Risk);
  await screen.findByTestId('pilot-monitor');
  if(mode==='local' && path==='live-trades'){
    await fireEvent.click(screen.getByText('Desk controls'));
    await screen.findByTestId('desk-exchange-strip');
    await fireEvent.click(screen.getByRole('button',{name:/Exchange details/}));
  }
  if(mode==='local') await screen.findByText(/Exchange checked/);
  else await screen.findByText('ab0102030405');
  await tick();
  const links=Array.from(document.querySelectorAll('a'),a=>a.getAttribute('href'));
  const message='Netting reads '+netting.mock.calls.length+', slots '+!!screen.queryByTestId('desk-slots')+
    ', netting panel '+!!screen.queryByTestId('live-netting-panel')+', links '+links.join(' ');
  expect(links,message).toContain('/pipeline#live-engine-review');
});
