import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import Operations from '../routes/pipeline/+page.svelte';
import LiveEngineReview from '$lib/components/lifecycle/LiveEngineReview.svelte';
import LiveNettingPanel from '$lib/components/risk/LiveNettingPanel.svelte';
import DeskSlots from '$lib/components/trading/desk/DeskSlots.svelte';
import { forgetAccess, rememberAccess } from '$lib/api/core';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$app/stores', async () => ({ page: (await import('svelte/store')).readable({
  url: new URL('https://fixture.invalid/pipeline#live-engine-review') }) }));
vi.mock('$lib/stores/processTracker', async () => ({ activeProcesses: (await import('svelte/store')).readable([]) }));
vi.mock('$lib/utils/realtime', () => ({ createRealtimeRefresh: () => ({ start: vi.fn(), stop: vi.fn() }) }));
vi.mock('$lib/api', () => ({ getJobs: vi.fn(), getDashboardOverview: vi.fn() }));
vi.mock('$lib/api/lifecycle', () => ({ getCodeReviewLog: vi.fn(), explainPipeline: async () => ({ok:false}),
  getPipelineInventory: async () => ({ok:true, workers:{state:'recent',active:0}, workflows:{unassigned:0},generated_at:'2026-01-01T00:00:00Z'}) }));
vi.mock('$lib/api/paper', () => ({getPaperRevalidation: async () => ({ total:0 }),retryPaperRevalidation:vi.fn()}));

const route = '/api/live/netting/engine-review';
const fragment = '/pipeline#live-engine-review';
const matched = { strategy_id: 'S00001', result_id: 'replay-42', previous_result_id: 'prior-12', attempt: 'r1',
  status:'matched', previous_version:15, symbol:'ETH', timeframe:'4h', trades:12, warnings:['Funding policy note'],
  total_return_pct:0.2, max_drawdown_pct:0.05, start_date:'2024-01-01', end_date:'2025-01-01', leverage:1,
  fee_bps:3, slippage_bps:1, include_funding:true, funding_complete:true };
const group = { engine_version:16, network:'testnet', review_id:'a'.repeat(64), hold:null, items:[matched] };
const empty = { engine_version:16, network:null, review_id:null, hold:null, items:[] };
const http = vi.fn();
const response = (data: unknown, status=200) => new Response(JSON.stringify(data), {status, headers:{'Content-Type':'application/json'}});
beforeEach(() => {
  vi.stubGlobal('fetch',http);
  window.history.replaceState({}, '', fragment);
});
afterEach(() => { cleanup(); forgetAccess(); http.mockReset(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it('a delayed read has an initial fragment target or restores the jump after the section loads', async () => {
  let resolve!: (value:Response) => void;
  http.mockImplementationOnce(() => new Promise<Response>(r => {resolve=r;}));
  const scroll = vi.fn();
  Object.defineProperty(HTMLElement.prototype,'scrollIntoView',{configurable:true, value:scroll});
  try {
    render(Operations);
    await waitFor(() => expect(http).toHaveBeenCalledTimes(1));
    expect(http.mock.calls[0][0]).toBe(route);
    const initial = document.getElementById('live-engine-review');
    resolve(response(group));
    await screen.findByText('Review live replays');
    expect(document.getElementById('live-engine-review')).toBeTruthy();
    expect(Boolean(initial) || scroll.mock.calls.length > 0).toBe(true);
  } finally { Reflect.deleteProperty(HTMLElement.prototype,'scrollIntoView'); }
});
it('a linked review that has already cleared explains the empty group in Operations', async () => {
  let read = false;
  http.mockImplementationOnce(async () => ({ok:true,status:200,json:async () => {read=true;return empty;}}));
  render(Operations);
  await waitFor(() => expect(read).toBe(true));
  await tick();
  expect(screen.getByText('Operations')).toBeTruthy();
  expect(http.mock.calls.map(x=>x[0])).toEqual([route]);
  expect(document.getElementById('live-engine-review')?.textContent?.trim()).toBeTruthy();
});
it('open, unfinished review stays current or clearly marks its paused status', async () => {
  vi.useFakeTimers({toFake:['setInterval','clearInterval']});
  http.mockResolvedValueOnce(response({...empty,items:[{strategy_id:matched.strategy_id,previous_version:15,status:'running'}]}))
    .mockImplementation(async () => response(group));
  render(LiveEngineReview);
  await fireEvent.click(await screen.findByText('Review live replays'));
  expect(screen.queryByRole('textbox')).toBeNull();
  await vi.advanceTimersByTimeAsync(90_000);
  await tick();
  const after90 = screen.getByRole('region').textContent || '';
  const currentOrLabeled = after90.includes('1 matched') || /paused|frozen|snapshot|last checked/i.test(after90);
  await fireEvent.click(screen.getByText('Close and refresh'));
  await screen.findByText(/1 matched/);
  expect(http.mock.calls.length).toBeGreaterThanOrEqual(2);
  expect(http.mock.calls.every(([url])=>url===route)).toBe(true);
  expect(currentOrLabeled,after90).toBe(true);
});
it.each(['401','409','lost'])('sends one authenticated POST on %s, then reads the new group and requires fresh consent', async fault => {
  rememberAccess({apiKey:'synthetic',operatorKey:'synthetic-operator'});
  http.mockResolvedValueOnce(response(group));
  if (fault === '401') http.mockResolvedValueOnce(response({detail:'Invalid or missing operator key'},401));
  else if (fault === '409') http.mockResolvedValueOnce(response({detail:'The reviewed group changed.'},409));
  else http.mockRejectedValueOnce(new TypeError('test response lost'));
  http.mockResolvedValueOnce(response({...group,review_id:'b'.repeat(64),network:'mainnet',items:[{...matched,strategy_id:'S00002'}]}));
  render(LiveEngineReview);
  await fireEvent.click(await screen.findByText('Review live replays'));
  expect(screen.getByText('Replay report').getAttribute('href')).toBe('/lab/strategy/S00001?resultId=replay-42');
  expect(screen.getByText(/Return 20.00%/).textContent).toContain('Drawdown 5.00%');
  const approve=screen.getByRole('button',{name:/Approve 1/}) as HTMLButtonElement;
  await fireEvent.input(screen.getByRole('textbox'),{target:{value:'renew live'}});
  expect(approve.disabled).toBe(true);
  await fireEvent.input(screen.getByRole('textbox'),{target:{value:'RENEW LIVE'}});
  approve.click(); approve.click();
  await screen.findByText(fault === '401' ? /Invalid or missing operator key/ : fault === '409' ? /reviewed group changed/ : /operation may have completed/);
  await fireEvent.click(await screen.findByText('Review live replays'));
  expect(screen.getByText(/Approving 1/).textContent).toContain('mainnet');
  expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('');
  expect((screen.getByRole('button',{name:/Approve 1/}) as HTMLButtonElement).disabled).toBe(true);
  expect(http.mock.calls.map(x=>x[0])).toEqual([route,route+'/approve',route]);
  const opts=http.mock.calls[1][1];
  expect(opts.method).toBe('POST');
  expect(opts.headers.get('X-Operator-Key')).toBe('synthetic-operator');
  expect(opts.headers.get('X-API-Key')).toBe('synthetic');
  expect(JSON.parse(opts.body)).toEqual({review_id:group.review_id,confirm:'RENEW LIVE'});
});
it.each(['risk','desk'])('shows a link in %s for pooled engine holds without a write',async surface=>{
  http.mockResolvedValueOnce(response({enabled:true,active:true,allocator:'pool',shared_pool:{active:true},coins:[],
    settings:{live_netting_slots_override:0},entry_holds:{scanned_at:'2026-12-01T00:00:00Z',cohort_size:1,
      strategies:[{strategy_id:matched.strategy_id,engine_changed:true,has_position:false}]}}));
  if(surface==='desk')render(DeskSlots);else render(LiveNettingPanel);
  const link=await screen.findByText('Review shared-pool replays in Operations');
  expect(link.getAttribute('href')).toBe(fragment);
  expect(http.mock.calls.map(x=>x[0])).toEqual(['/api/live/netting']);
});
it('a 401 during a refresh removes stale actions and distinguishes lost access from connectivity',async () => {
  vi.useFakeTimers({toFake:['setInterval','clearInterval']});
  http.mockResolvedValueOnce(response(group))
    .mockResolvedValueOnce(response({detail:'Invalid or missing operator key'},401));
  render(LiveEngineReview);
  await screen.findByText('Review live replays');
  await vi.advanceTimersByTimeAsync(30_000);
  const result=await screen.findByRole('alert');
  expect(screen.queryByText('Review live replays')).toBeNull();
  expect(http.mock.calls.map(x=>x[0])).toEqual([route,route]);
  expect(result.textContent).toMatch(/authenticat|access|operator|sign in|reload|key/i);
});
it('the operator can identify both reports referenced by the group comparison',async () => {
  http.mockResolvedValueOnce(response(group));
  render(LiveEngineReview);
  await fireEvent.click(await screen.findByText('Review live replays'));
  const links=screen.getAllByRole('link').map(x=>x.getAttribute('href'));
  expect(links).toContain('/lab/strategy/S00001?resultId=replay-42');
  const section=screen.getByRole('region');
  expect(section.textContent?.includes(matched.previous_result_id) ||
    links.includes('/lab/strategy/S00001?resultId=prior-12'),String(links)).toBe(true);
});
it('a retry conflict cannot reuse a replacement attempt or trigger the previously typed renewal',async () => {
  http.mockResolvedValueOnce(response(group))
    .mockResolvedValueOnce(response({detail:'The replay changed. Refresh the review.'},409))
    .mockResolvedValueOnce(response({...group,review_id:'c'.repeat(64), items:[{...matched,attempt:'r2'}]}));
  render(LiveEngineReview);
  await fireEvent.click(await screen.findByText('Review live replays'));
  await fireEvent.input(screen.getByRole('textbox'),{target:{value:'RENEW LIVE'}});
  const retry=screen.getByText('Replay again');
  retry.click();retry.click();
  await screen.findByText(/replay changed/);
  await fireEvent.click(await screen.findByText('Review live replays'));
  expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('');
  expect(http.mock.calls.map(x=>x[0])).toEqual([route,route+'/retry',route]);
  expect(JSON.parse(http.mock.calls[1][1].body)).toEqual({strategy_id:matched.strategy_id,attempt:matched.attempt});
});
it('an account hold on a matched replay withholds confirmation even if the network is available',async () => {
  http.mockResolvedValueOnce(response({...group,review_id:null,hold:'Review account limits.'}));
  render(LiveEngineReview);
  await fireEvent.click(await screen.findByText('Review live replays'));
  expect(screen.getByText('Review account limits.')).toBeTruthy();
  expect(screen.queryByRole('textbox')).toBeNull();
  expect(screen.queryByRole('button',{name:/Approve/})).toBeNull();
  expect(http.mock.calls.map(x=>x[0])).toEqual([route]);
});
