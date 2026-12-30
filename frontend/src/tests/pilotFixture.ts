import type { PilotStatus } from '../lib/api/pool';

export function snapshot(t:number):PilotStatus {
	const a='S02118',b='S20481', c='S32100';
	const common={asset:'BTC',stage:'trial' as const,required:2,credited:1,tier:'0.25',holds:[],reviewed:false,
		consent_used:false,consent_until_ms:null};
	return {version:1,allocation:'pool',as_of_ms:t,verified:true,valid_ms:2600,activation_allowed:false,reason:null,
		current:{
			account_tag:'ab0102030405',release_tag:'ff04030201aa',network:'testnet',state:'running',active:true,at_ms:t-50,
			incident:null,blockers:[],pending:false,connected:true,feed_ms:t-80,observation_ms:t-300,observation_kind:'full',
			watch_ms:t-200,watch_until_ms:t+2800,outstanding_funding:0,
			gaps:0,request_room:805,lease_until_ms:t+11000,controls_ms:t-125,effective_ms:t-180000,expires_ms:t+845000,
			protect_until_ms:t+4000000,max_loss:'20',max_stress:'0.01',days:12,eligible_signals:96,last_result:'resume',
			due_count:0,equity:'2000',available:'1956.4',
			checks:['pool_stress','margin','daily_room','drawdown_room'].map((name,j)=>({name,used:j===1?'100':'11.45',
				limit:['20','1560','54.2','80'][j]})),
			markets:[{asset:'BTC',long:'0.001',short:'0.001',venue:'0',leverage:'1',mark:'100000',stop:null,
				covered:true,confirmation_ms:t-300,deadline_ms:null,stress:'11.45',margin:'100',after_long_exit:'-0.001',after_short_exit:'0.001'}],
			legs:[{strategy:a,side:'long',asset:'BTC',units:'0.001',entry:'98600',stop:'95250',target:'112400',leverage:'1',net:'1.3085',fees:'0.09',funding:'-0.0015',due_ms:null},
				{strategy:b,side:'short',asset:'BTC',units:'0.001',entry:'100000',stop:'103200',target:'96000',leverage:'2',net:'-0.0885',fees:'0.09',funding:'0.0015',due_ms:null}],
			roster:[{...common,strategy:a},{...common,strategy:b},{...common,strategy:c,stage:'select',reviewed:true,tier:null,credited:0}],
			choices:[{strategy:c,at_ms:t-300,decision:'skipped',fit:'normal_only',side:'long',reasons:['normal_only'],
				tier:null,normal:'13',requested:null,minimum:'12',exit_value:'11.05',loss:'2.028',initial:'0.715',forward:'0.728',
				costs:'0.013',stop:'95000',units:'0.00013',min_exit:'10.2'}],
			activity:[{at_ms:t-12000,kind:'funding',asset:'BTC',units:'0',price:null,charges:'0',funding:'0',strategies:[a,b],
				allocations:[{strategy:a,units:'0',charges:'0',funding:'-0.0015'},{strategy:b,units:'0',charges:'0',funding:'0.0015'}]},
				{at_ms:t-14000,kind:'fill',asset:'BTC',units:'-0.001',price:'100000',charges:'0.09',funding:'0',strategies:[b],allocations:[{strategy:b,units:'-0.001',charges:'0.09',funding:'0'}]},
				{at_ms:t-29700,kind:'fill',asset:'BTC',units:'0.001',price:'98600',charges:'0.09',funding:'0',strategies:[a],allocations:[{strategy:a,units:'0.001',charges:'0.09',funding:'0'}]}],
		}};
}
