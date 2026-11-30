import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {readFileSync} from 'node:fs';
import {deriveSessionBrief as brief,renderBusinessDashboardV1Html} from '../business-dashboard-v1-view.js';
function kiteSessionHarness(fetchImpl:any){
 const src=readFileSync(new URL('../server.ts',import.meta.url),'utf8');
 const status=src.slice(src.indexOf('    async function checkKiteStatus()'),src.indexOf('    // Rule 2: single shared connection state'));
 const gate=src.slice(src.indexOf('    function computeConnectionState()'),src.indexOf('    // Step 5: Haiku explanation state'));
 const resume=src.slice(src.indexOf('    async function resumeVerifiedKiteSession()'),src.indexOf('    // MOBILE RESYNC — PHASE 3:'));
 const els=new Map<string,any>();['statusDot','statusText','statusUser','kiteConnectBtn'].forEach(id=>els.set(id,{textContent:'',disabled:false,classList:{add(){},remove(){}}}));
 const listeners:any={},ctx:any={console:{error(){}},Date,fetch:fetchImpl,document:{visibilityState:'visible',getElementById:(id:string)=>els.get(id),addEventListener:(e:string,fn:any)=>listeners[e]=fn},window:{location:{href:''},addEventListener:(e:string,fn:any)=>listeners[e]=fn},refreshes:0};
 vm.createContext(ctx);vm.runInContext("let kiteConnected=false,currentUser=null,kiteSessionState='UNKNOWN',kiteStatusInFlight=null,kiteResumeInFlight=null,consecutiveFetchFailures=0,lastSuccessfulFetchTime=Date.now();function updateUI(){};async function checkBackendRuntimeAndResync(){refreshes++;}"+status+gate+resume+"globalThis.readState=()=>({connected:kiteConnected,user:currentUser,state:kiteSessionState,live:computeConnectionState()});",ctx);
 return {ctx,els,listeners};
}
test('Kite session transport failure does not claim logout or expose stale live state',async()=>{
 let mode='connected';const h=kiteSessionHarness(async()=>{if(mode==='network')throw Error('offline');return {ok:mode!=='http',json:async()=>mode==='malformed'?{}:{connected:mode!=='missing',user:{userId:'test-user',email:'test@example.test'}}};});
 await h.ctx.checkKiteStatus();assert.equal(h.ctx.readState().live,'LIVE');
 for(const failure of ['network','http','malformed']){mode=failure;await h.ctx.checkKiteStatus();assert.equal(h.ctx.readState().state,'UNKNOWN');assert.equal(h.ctx.readState().connected,true);assert.equal(h.ctx.readState().live,'DISCONNECTED');assert.equal(h.els.get('kiteConnectBtn').disabled,true);assert.match(h.els.get('statusText').textContent,/Reconnecting/);h.ctx.connectKite();assert.equal(h.ctx.window.location.href,'');}
 mode='connected';await h.ctx.checkKiteStatus();assert.equal(h.ctx.readState().state,'CONNECTED');assert.equal(h.ctx.readState().live,'LIVE');
 mode='missing';await h.ctx.checkKiteStatus();assert.equal(h.ctx.readState().connected,false);assert.equal(h.ctx.readState().user,null);assert.equal(h.els.get('kiteConnectBtn').disabled,false);h.ctx.connectKite();assert.equal(h.ctx.window.location.href,'/api/kite/login');
});
test('app-return events share one session check and refresh only after verified connection',async()=>{
 let requests=0,release:any;const h=kiteSessionHarness(()=>{requests++;return new Promise(resolve=>release=resolve);});
 const a=h.listeners.visibilitychange(),b=h.listeners.online(),c=h.ctx.checkKiteStatus();assert.equal(requests,1);assert.equal(h.ctx.refreshes,0);
 release({ok:true,json:async()=>({connected:true,user:{userId:'test-user',email:'test@example.test'}})});await Promise.all([a,b,c]);assert.equal(h.ctx.refreshes,1);
 h.ctx.document.visibilityState='hidden';await h.listeners.visibilitychange();assert.equal(requests,1);
 h.ctx.document.visibilityState='visible';const missing=h.ctx.resumeVerifiedKiteSession();release({ok:true,json:async()=>({connected:false,user:null})});await missing;assert.equal(h.ctx.refreshes,1);
});
test('refresh reliability, incremental merge and freshness isolation', async () => {
const symbol='NIFTY',expiry='2026-10-13',key='NIFTY|2026-10-13|24000|CE';
const prior={market:[{symbol,minute_bucket:'2026-10-05T09:55:00Z',spot_ltp:24000,spot_high:24100,spot_low:23900,india_vix:12}],options:[{symbol,expiry,strike:24000,option_type:'CE',minute_bucket:'2026-10-05T09:55:00Z',ltp:100,oi:1000,day_high:120,day_low:80}],chain:[{symbol,expiry,minute_bucket:'2026-10-05T09:55:00Z',full_chain_oi_pcr:1.1,call_wall_strike:24200,put_wall_strike:23900}]};
const current={market:[{symbol,minute_bucket:'2026-10-06T03:45:00Z',spot_ltp:24050,spot_open:24050,spot_prev_close:24000,future_ltp:24100},{symbol,minute_bucket:'2026-10-06T03:48:00Z',spot_ltp:24060,spot_open:24050,spot_prev_close:24000,future_ltp:24110}],options:[{...prior.options[0],minute_bucket:'2026-10-06T03:48:00Z',ltp:110}],chain:[{...prior.chain[0],minute_bucket:'2026-10-06T03:48:00Z',full_chain_oi_pcr:1.2}]};
const b=brief(current,prior,[prior],symbol,expiry,key,'2026-10-06');assert.equal(b.pre.spot,24000);assert.equal(b.pre.premium,100);assert.equal(b.after.spot,24060);assert(Math.abs(b.after.gapPct-(24050/24000-1)*100)<1e-9);assert.equal(b.after.first15.count,2);assert.equal(b.after.sourceSpan,0);assert.equal(b.after.indexAgreement,'Same direction');assert.equal(b.pre.memory.length,1);
const newer=structuredClone(current);newer.market[1].spot_ltp=99999;assert.deepEqual(brief(newer,prior,[prior],symbol,expiry,key,'2026-10-06').pre,b.pre,'no after-open leakage into premarket');assert.equal(brief(current,current,[],symbol,expiry,key,'2026-10-06').pre.spot,null,'same-day rows not prior-day references');assert.equal(brief(current,{},[],symbol,'other',key,'2026-10-06').after.pcr,null);
const html=renderBusinessDashboardV1Html({}),ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(m=>m[1]),nodes=new Map();
class El{constructor(id){this.id=id;this.value='';this.innerHTML='';this.textContent='';this.dataset={};this.attributes={};this.selectedOptions=[];this.classList={add(){},remove(){},toggle(){},contains(){return false;}};}addEventListener(){}setAttribute(k,v){this.attributes[k]=v;}focus(){}click(){this.onclick?.({target:this});}insertAdjacentHTML(_,s){this.innerHTML+=s;}}
ids.forEach(id=>nodes.set(id,new El(id)));nodes.set('header-nav',new El('header-nav'));for(const [id,val]of Object.entries({'detail-symbol':'NIFTY','date':'2026-10-06','baseline':'','from':'09:15','to':'15:30','summary-mode':'after','pcr-basis':'Intraday','oi-basis':'Intraday','oi-direction':'all','ladder-filter':'all','measure':'ltp','event-basis':'Intraday','event-filter':'remarkable'}))nodes.get(id).value=val;
let mode='success',calls=[];const response=(status,body)=>({status,ok:status>=200&&status<300,json:async()=>body});
const sandbox={console,Date,Map,Set,Math,Number,String,Array,Object,JSON,URL,Blob,AbortController,setTimeout:(fn,ms)=>ms===400?setTimeout(fn,0):setTimeout(fn,ms),clearTimeout,setInterval:()=>{},window:{addEventListener:()=>{}},document:{addEventListener:()=>{},getElementById:id=>nodes.get(id),querySelector:()=>nodes.get('header-nav'),hidden:false},fetch:async url=>{calls.push(url);if(url==='/auth')return response(401,{});if(url==='/transient')return response(calls.filter(x=>x===url).length===1?503:200,{ok:true});const u=new URL(url,'https://example.test'),s=u.searchParams.get('symbol');if(mode==='all-fail'||mode==='nifty-fail'&&s==='NIFTY')return response(503,{error:'TEMPORARY'});return response(200,{ok:true,market:[{symbol:s,minute_bucket:u.searchParams.get('date')+'T09:55:00Z',spot_ltp:24000}],chain:[],options:[]});}};
vm.createContext(sandbox);const scripts=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m=>m[1]);vm.runInContext(scripts[0],sandbox);
const body=scripts[1];const start=body.indexOf("selectDashboardTab('observations');\nget('Recorded dates'");assert(start>0);vm.runInContext(body.slice(0,start)+"globalThis.__test={completedReplayLoaded,resumeRefresh,ensureAnnexMemory,renderDataAnnex,sign,renderAllIndexGraphs,refreshQuoteSnapshots,selectDashboardTab,renderSourceHealth,restoreRefreshPreference,rememberRefreshPreference,load,get,getReplay,replayWindows,mergeReplayParts,replayFreshness,loadMemory,setRecordedDates:dates=>{recordedDates=dates},getMemory:()=>memory,getPreview:()=>replayPreview,getState:()=>({data,raw,loadedScope,indexLoadState,busy,memoryVersion})};})();",sandbox);
assert.deepEqual(JSON.parse(JSON.stringify(sandbox.__test.replayWindows('09:15','15:30'))), [['09:15','10:15'],['10:15','11:15'],['11:15','12:15'],['12:15','13:15'],['13:15','14:15'],['14:15','15:15'],['15:15','15:30']]);
const merged=sandbox.__test.mergeReplayParts([{market:{columns:['minute_bucket','spot_ltp'],rows:[['2026-10-06T03:45:00Z',24000]]},options:{columns:[],rows:[]},chain:{columns:[],rows:[]},canonical:{columns:[],rows:[]}},{market:{columns:[],rows:[]},options:{columns:[],rows:[]},chain:{columns:[],rows:[]},canonical:{columns:[],rows:[]}}],{});assert.equal(merged.market.rows.length,1);assert.equal(merged.counts.market,1);
await sandbox.__test.load();let state=sandbox.__test.getState();assert.equal(Object.keys(state.data).length,3);assert.equal(state.indexLoadState.NIFTY.state,'LOADED');assert.equal(state.indexLoadState.NIFTY.freshness.state,'RECORDED');assert.equal(state.loadedScope.baseline,'');assert.equal(nodes.get('load').disabled,false);assert(nodes.get('reading-facts').innerHTML.includes('Market କଣ କରୁଛି?'));assert(nodes.get('reading-facts').innerHTML.includes('Previous-close quote comparisons'));nodes.get('reading-guide').open=true;assert(nodes.get('summary-source').textContent.includes('RECORDED'));assert.equal(calls.filter(x=>x.includes('/api/research/h1-replay')).length,12,'completed CORE session combines older windows while retaining newest slice');assert.equal(state.data.NIFTY.market.length,1,'chunk boundary duplicates must be removed');
const memoryVersionBeforeSameDateRefresh=state.memoryVersion;mode='nifty-fail';await sandbox.__test.load();state=sandbox.__test.getState();assert.equal(nodes.get('reading-guide').open,true,'refresh preserves expanded reading definitions');assert.equal(state.memoryVersion,memoryVersionBeforeSameDateRefresh,'same-date refresh must not cancel memory loading');assert.equal(state.indexLoadState.NIFTY.state,'RETAINED');assert.equal(state.indexLoadState.SENSEX.state,'LOADED');assert.equal(state.data.NIFTY.market[0].spot_ltp,24000);assert(nodes.get('source-health').innerHTML.includes('RETAINED'));
nodes.get('date').value='2026-10-07';mode='all-fail';await sandbox.__test.load();state=sandbox.__test.getState();assert.equal(Object.keys(state.data).length,0,'old data must not be relabeled a new date');assert.equal(state.indexLoadState.NIFTY.state,'UNAVAILABLE');assert.equal(state.memoryVersion,memoryVersionBeforeSameDateRefresh+1,'different-date refresh must cancel obsolete memory');assert.equal(state.busy,false);assert.equal(nodes.get('load').disabled,false);
// A new date publishes only its returned latest slice; an older failure preserves explicit partial state.
const beforePartialFetch=sandbox.fetch;nodes.get('date').value='2026-10-08';let observedPartial=false;
sandbox.fetch=async url=>{const u=new URL(url,'https://example.test');if(u.pathname!=='/api/research/h1-replay')return beforePartialFetch(url);const s=u.searchParams.get('symbol');if(u.searchParams.get('from')==='15:15')return response(200,{ok:true,market:[{symbol:s,minute_bucket:'2026-10-08T09:55:00Z',spot_ltp:25000}],options:[],chain:[]});const preview=sandbox.__test.getPreview();assert.equal(preview.scope.date,'2026-10-08');for(const d of Object.values(preview.data))assert(d.market.every(r=>r.minute_bucket.startsWith('2026-10-08')),'previous dates never appear in progressive preview');observedPartial=true;return response(400,{error:'OLDER_HISTORY_FAILED'});};
await sandbox.__test.load();sandbox.fetch=beforePartialFetch;state=sandbox.__test.getState();assert(observedPartial);assert.equal(state.indexLoadState.NIFTY.state,'PARTIAL');assert(state.indexLoadState.NIFTY.message.includes('OLDER_HISTORY_FAILED'));assert.equal(state.data.NIFTY.market[0].spot_ltp,25000);assert.equal(sandbox.__test.getPreview(),null);assert.equal(state.busy,false);assert(nodes.get('source-health').innerHTML.includes('PARTIAL'));
await assert.rejects(sandbox.__test.get('auth','/auth'));assert.equal(calls.filter(x=>x==='/auth').length,1,'no authentication retry');await sandbox.__test.get('transient','/transient');assert.equal(calls.filter(x=>x==='/transient').length,2,'one transient retry');
console.log('PASS: pre/after-open isolation, opening gap, timestamp spread, prior-day references, first15 sample counts; bounded replay chunking and dedupe; RECORDED freshness; optional baseline; per-index partial failures; same-scope retained data; different-date isolation; auth no-retry; transient retry; controls unlock.');
const replacement=sandbox.__test.mergeReplayParts([{market:[{symbol:'NIFTY',minute_bucket:'2026-10-06T09:55:00Z',spot_ltp:1}]},{market:[{symbol:'NIFTY',minute_bucket:'2026-10-06T09:55:00Z',spot_ltp:2}]}],{});assert.equal(replacement.market.length,1);assert.equal(replacement.market[0].spot_ltp,2);
const realNow=Date.now;try{Date.now=()=>Date.parse('2026-10-06T10:30:00Z');nodes.get('date').value='2026-10-06';mode='success';await sandbox.__test.load();calls=[];await sandbox.__test.load();assert.equal(calls.filter(x=>x.includes('/api/research/h1-replay')).length,3,'refresh only overlap tail per index');assert(calls.every(url=>!url.includes('from=09:15')),'no whole-day re-download');}finally{Date.now=realNow;}
console.log('PASS: refreshed row replaces previous same observation; refresh only downloads overlapping tail.');
const saved=new Map();sandbox.window.localStorage={getItem:k=>saved.get(k)??null,setItem:(k,v)=>saved.set(k,v)};
sandbox.__test.restoreRefreshPreference();assert.equal(nodes.get('auto').checked,true,'auto ON for first visit');nodes.get('auto').checked=false;sandbox.__test.rememberRefreshPreference();nodes.get('auto').checked=true;sandbox.__test.restoreRefreshPreference();assert.equal(nodes.get('auto').checked,false,'explicit OFF persists');
try{Date.now=()=>Date.parse('2026-10-06T09:56:00Z');const st=sandbox.__test.getState();for(const s of ['NIFTY','SENSEX','BANKNIFTY']){st.data[s].market=[{symbol:s,minute_bucket:'2026-10-06T09:55:00Z'}];st.data[s].options=[{symbol:s,minute_bucket:'2026-10-06T09:55:00Z'}];st.data[s].chain=[{symbol:s,minute_bucket:'2026-10-06T09:55:00Z'}];}sandbox.__test.renderSourceHealth();assert(nodes.get('summary-source').textContent.startsWith('LIVE'));assert(nodes.get('pcr-source-status').textContent.includes('NIFTY: LIVE'));nodes.get('annex-raw').open=true;nodes.get('annex-raw').ontoggle();const graph=nodes.get('pcr-index-grid').innerHTML,oldCalls=calls.length;Date.now=()=>Date.parse('2026-10-06T10:00:00Z');sandbox.__test.renderSourceHealth();assert(nodes.get('source-health').innerHTML.includes('DELAYED'));assert(nodes.get('summary-source').textContent.startsWith('DELAYED'));assert(nodes.get('pcr-source-status').textContent.includes('NIFTY: DELAYED'));assert(nodes.get('status').textContent.includes('NIFTY DELAYED'));assert(nodes.get('coverage').textContent.includes('DELAYED'));assert.equal(nodes.get('pcr-index-grid').innerHTML,graph,'age tick preserves graph/inspector');assert.equal(calls.length,oldCalls,'age tick needs no network');}finally{Date.now=realNow;nodes.get('annex-raw').open=false;}
assert(html.includes('id="auto" type="checkbox" checked'));assert(html.includes('@media(max-width:1100px),(pointer:coarse)'));console.log('PASS: automatic refresh preference; synchronized aging labels; chart preservation and no network on age ticks.');

mode='success';nodes.get('memory-days').value='2';sandbox.__test.setRecordedDates(['2026-10-01','2026-10-05']);calls=[];
const originalFetch=sandbox.fetch;let progressiveMemory=null;
sandbox.fetch=async url=>{if(url.includes('date=2026-10-01')&&progressiveMemory===null)progressiveMemory=JSON.parse(JSON.stringify(sandbox.__test.getMemory().NIFTY));return originalFetch(url);};
await sandbox.__test.loadMemory();sandbox.fetch=originalFetch;
const memoryCalls=calls.filter(url=>url.includes('/api/research/h1-replay'));assert(memoryCalls[0].includes('date=2026-10-05'),'latest completed memory session loads first');assert.equal(progressiveMemory.sessions.length,1,'latest session must be published before older sessions finish');assert.equal(progressiveMemory.loading,true);
const loadedMemory=JSON.parse(JSON.stringify(sandbox.__test.getMemory().NIFTY));assert.equal(loadedMemory.loading,false);assert.deepEqual(loadedMemory.sessions.map(d=>d.market[0].minute_bucket.slice(0,10)),['2026-10-01','2026-10-05'],'publish history chronologically despite newest-first loading');
// All-index overview uses exact per-index expiry and the latest sampled value, including null.
const graphState=sandbox.__test.getState();for(const symbol of ['NIFTY','SENSEX','BANKNIFTY']){graphState.data[symbol]={market:[{symbol,minute_bucket:'2026-10-06T09:55:00Z',spot_ltp:24000}],chain:[{symbol,expiry:'2026-10-05',minute_bucket:'2026-10-06T09:52:00Z',full_chain_oi_pcr:9},{symbol,expiry:'2026-10-13',minute_bucket:'2026-10-06T09:52:00Z',full_chain_oi_pcr:1.123},{symbol,expiry:'2026-10-13',minute_bucket:'2026-10-06T09:55:00Z',full_chain_oi_pcr:null,band_pcr:88}],options:[]};}
sandbox.__test.renderAllIndexGraphs();let overview=nodes.get('all-index-grid').innerHTML;assert.equal((overview.match(/class="index-graph"/g)||[]).length,3);assert(overview.includes('2026-10-13'));assert(!overview.includes('88.000'));assert(!overview.includes('9.000000'));assert.equal((overview.match(/<svg/g)||[]).length,6,'each index has separate spot and PCR chart');assert.equal((overview.match(/Full PCR · ratio<strong class="annex-current">—/g)||[]).length,3,'latest null must not carry forward older PCR');
// Preserve each index's disclosure across refresh, expiry changes and explicit closure.
const graphDetails=['NIFTY','SENSEX','BANKNIFTY'].map(symbol=>({dataset:{indexGraph:symbol},open:symbol==='NIFTY'}));
sandbox.document.querySelectorAll=selector=>selector==='#all-index-grid details[data-index-graph]'?graphDetails:[];
sandbox.__test.renderAllIndexGraphs();assert(nodes.get('all-index-grid').innerHTML.includes('<details data-index-graph="NIFTY" open>'));assert(!nodes.get('all-index-grid').innerHTML.includes('<details data-index-graph="SENSEX" open>'));
nodes.get('all-index-grid').onchange({target:{dataset:{allIndexExpiry:'NIFTY'},value:'2026-10-05'}});assert(nodes.get('all-index-grid').innerHTML.includes('<details data-index-graph="NIFTY" open>'),'expiry selection preserves graph disclosure');assert(nodes.get('all-index-grid').innerHTML.includes('NIFTY Full PCR · ratio · 2026-10-05'));
graphDetails[0].open=false;graphDetails[1].open=true;sandbox.__test.renderAllIndexGraphs();assert(!nodes.get('all-index-grid').innerHTML.includes('<details data-index-graph="NIFTY" open>'),'explicit closure stays closed');assert(nodes.get('all-index-grid').innerHTML.includes('<details data-index-graph="SENSEX" open>'),'another index opens independently');
// Nonzero changes smaller than display precision must not become positive/negative zero.
assert.equal(sandbox.__test.sign(-0.00018620025074622681,3),'-1.862003e-4');assert.equal(sandbox.__test.sign(0.00000001,3),'+1.000000e-8');assert.equal(sandbox.__test.sign(0,3),'0');assert.equal(sandbox.__test.sign(-0,3),'0');assert.equal(sandbox.__test.sign(null,3),'—');assert.equal(sandbox.__test.sign(-1.25,3),'-1.25');
sandbox.__test.selectDashboardTab('swing');assert.equal(nodes.get('reading-checklist').hidden,true);assert.equal(nodes.get('all-index-overview').hidden,true);sandbox.__test.selectDashboardTab('pcr-spot');assert.equal(nodes.get('all-index-overview').hidden,false);assert.equal(nodes.get('reading-checklist').hidden,false);assert.equal(nodes.get('tab-observations').attributes['aria-selected'],'true');
// Daily bridge exposes actual field timestamps; sparse recorded dates never claim consecutive trading sessions.
const evidenceNow=Date.now;Date.now=()=>Date.parse('2026-10-06T09:55:01Z');try{
const evidencePrior=structuredClone(prior);evidencePrior.chain[0].minute_bucket='2026-10-05T10:00:00Z';
sandbox.__test.getMemory().NIFTY={sessions:[evidencePrior],requested:['2026-09-22','2026-10-05']};
graphState.data.NIFTY.options=[{...prior.options[0],minute_bucket:'2026-10-06T09:55:00Z',ltp:110}];
graphState.data.NIFTY.chain=[{...prior.chain[0],minute_bucket:'2026-10-06T09:55:00Z',full_chain_oi_pcr:1.0998137997492538}];
nodes.get('summary-contract').value=key;nodes.get('summary-expiry').value=expiry;sandbox.__test.renderDataAnnex();
let bridgeHtml=nodes.get('annex-bridge').innerHTML;assert(bridgeHtml.includes('Sampled last observations; not official closes'));assert(bridgeHtml.includes('05 Oct, 15:25:00 IST'));assert(bridgeHtml.includes('05 Oct, 15:30:00 IST'));assert(bridgeHtml.includes('06 Oct, 15:25:00 IST'));assert(bridgeHtml.includes('Different sampled endpoint times; alignment unverified.'));assert(bridgeHtml.includes('title="Recorded change '),'raw delta remains inspectable');
sandbox.__test.selectDashboardTab('swing');nodes.get('summary-contract').value=key;nodes.get('summary-expiry').value=expiry;sandbox.__test.renderDataAnnex();
const swingHtml=nodes.get('annex-mode-body').innerHTML;assert(swingHtml.includes('1-recorded-session comparison · 2026-09-22 → 2026-10-05'));assert(swingHtml.includes('Consecutive trading-session continuity unverified'));assert(swingHtml.includes('Requested dates without loaded matching rows: 2026-09-22'));assert(!swingHtml.includes('1-session change'));
evidencePrior.chain[0].minute_bucket=evidencePrior.options[0].minute_bucket;sandbox.__test.renderDataAnnex();assert(!nodes.get('annex-bridge').innerHTML.includes('Different sampled endpoint times'),'equal epochs do not warn');
sandbox.__test.getMemory().NIFTY={sessions:[],requested:[]};sandbox.__test.renderDataAnnex();assert(nodes.get('annex-bridge').innerHTML.includes('Previous session unavailable'));assert(!nodes.get('annex-bridge').innerHTML.includes('Different sampled endpoint times'));
}finally{Date.now=evidenceNow;}
// Quotes share the existing auto preference and foreground cadence, without duplicate requests.
calls=[];nodes.get('auto').checked=false;await sandbox.__test.refreshQuoteSnapshots();assert.equal(calls.length,0);nodes.get('auto').checked=true;sandbox.document.hidden=true;await sandbox.__test.refreshQuoteSnapshots();assert.equal(calls.length,0);sandbox.document.hidden=false;
try{Date.now=()=>Date.parse('2026-10-06T10:00:00Z');const pending=sandbox.__test.refreshQuoteSnapshots();await sandbox.__test.refreshQuoteSnapshots();await pending;assert.equal(calls.length,4,'one request per existing quote source');await sandbox.__test.refreshQuoteSnapshots();assert.equal(calls.length,4,'resume within 60 seconds must not refetch');Date.now=()=>Date.parse('2026-10-06T10:01:00Z');await sandbox.__test.refreshQuoteSnapshots();assert.equal(calls.length,8,'quote snapshots refresh after 60 seconds');}finally{Date.now=realNow;}
console.log('PASS: memory survives same-date refresh, date changes invalidate it, newest session loads first and is published progressively.');

});

test('health ticks do not rebuild unchanged detailed panels but refresh them on freshness-state changes',()=>{
 const html=renderBusinessDashboardV1Html({} as any),body=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)][1][1];const fn=body.match(/function renderSourceHealth\(\)\{[^\n]+\}/)![0];const node:any={innerHTML:''};const ctx:any={draws:0,ticks:0,$:()=>node,esc:(s:any)=>String(s),when:(s:any)=>String(s),syncFreshnessLabels(){},renderDataAnnex(){ctx.draws++;},book:{refreshHealth(){ctx.ticks++;}},symbols:['NIFTY','SENSEX','BANKNIFTY'],loadedScope:{date:'2026-10-13'},data:{},annexView:{},indexLoadState:Object.fromEntries(['NIFTY','SENSEX','BANKNIFTY'].map(s=>[s,{state:'LOADED',freshness:{state:'RECORDED',latestAt:'2026-10-13T10:00:00Z',ageSeconds:null}}]))};vm.createContext(ctx);vm.runInContext("let annexHealthSignature='';"+fn,ctx);ctx.renderSourceHealth();ctx.renderSourceHealth();ctx.renderSourceHealth();assert.equal(ctx.draws,1);assert.equal(ctx.ticks,3);ctx.indexLoadState.NIFTY.freshness.state='DELAYED';ctx.renderSourceHealth();assert.equal(ctx.draws,2);assert(node.innerHTML.includes('DELAYED'));
});


test('completed replay refresh skips heavy requests only with exact recorded end coverage',()=>{
 const html=renderBusinessDashboardV1Html({} as any),body=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)][1][1];const ready=body.match(/function completedReplayLoaded\(\)\{[^\n]+\}/)![0],resume=body.slice(body.indexOf('function resumeRefresh(){'),body.indexOf('function restoreRefreshPreference()'));const actualNow=Date.now;
 try{Date.now=()=>Date.parse('2026-10-13T18:00:00Z');const nodes:any={auto:{checked:true},date:{value:'2026-10-13'}},symbols=['NIFTY','SENSEX','BANKNIFTY'],data=Object.fromEntries(symbols.map(s=>[s,Object.fromEntries(['market','options','chain'].map(k=>[k,[{truth_verdict:'TRUE',minute_bucket:'2026-10-13T10:00:00Z'}]]))]));const ctx:any={recordedOnly:false,Date,symbols,data,indexLoadState:Object.fromEntries(symbols.map(s=>[s,{state:'LOADED'}])),loadedScope:{date:'2026-10-13',to:'15:30'},document:{hidden:false},$:id=>nodes[id],loads:0,health:0,renderSourceHealth(){ctx.health++;},load(){ctx.loads++;},refreshQuoteSnapshots(){},loadCashContext(){},renderGiftContext(){}};vm.createContext(ctx);vm.runInContext(ready+resume,ctx);ctx.resumeRefresh();ctx.resumeRefresh();assert.equal(ctx.loads,0);assert.equal(ctx.health,2);data.SENSEX.chain=[];nodes.date.value='2026-10-12';ctx.resumeRefresh();assert.equal(ctx.loads,0,'incomplete historical archive never auto-fetches');nodes.date.value='2026-10-13';ctx.resumeRefresh();assert.equal(ctx.loads,1,'missing current-day component still recovers automatically');data.SENSEX.chain=[{truth_verdict:'TRUE',minute_bucket:'2026-10-13T10:00:00Z'}];Date.now=()=>Date.parse('2026-10-13T09:55:00Z');ctx.resumeRefresh();assert.equal(ctx.loads,2,'live window continues its existing refresh');nodes.date.value='2026-10-12';ctx.load();assert.equal(ctx.loads,3,'manual historical load is always available');ctx.recordedOnly=true;nodes.date.value='2026-10-13';ctx.resumeRefresh();assert.equal(ctx.loads,3,'off-hours dashboard does not auto-fetch');
 }finally{Date.now=actualNow;}
});

test('book controls do not trigger hidden annex history loading',async()=>{const html=renderBusinessDashboardV1Html({} as any),body=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)][1][1],fn=body.match(/async function ensureAnnexMemory\(\)\{[\s\S]*?\n\}/)![0];const ctx:any={$:()=>({classList:{contains:(name:string)=>name==='mb-focus'}})};vm.createContext(ctx);vm.runInContext(fn,ctx);await ctx.ensureAnnexMemory();});

test('fresh startup loads the latest saved session on Sunday instead of querying an empty today',async()=>{
 const html=renderBusinessDashboardV1Html({} as any),body=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)][1][1];
 const helper=body.match(/function initialRecordedDate\([^\n]+\n/)![0],startup=body.split('\n').find(l=>l.startsWith("get('Recorded dates'"))!;
 let now=Date.parse('2026-10-18T11:10:00Z');class Clock extends Date{static now(){return now;}}
 const nodes:any={date:{value:''},to:{value:''},baseline:{value:''},status:{textContent:''}},loads:any[]=[];
 const ctx:any={Date:Clock,recordedDates:[],recordedDateIndex:[],$:(id:string)=>nodes[id],get:async()=>({dates:[{tradeDate:'2026-10-15'},{tradeDate:'2026-10-16'}]}),load:()=>loads.push({date:nodes.date.value,baseline:nodes.baseline.value}),observationSessionClose:()=> '15:40',live(){},setInterval(){},renderSourceHealth(){}};
 vm.createContext(ctx);vm.runInContext(helper+startup,ctx);await Promise.resolve();await Promise.resolve();
 assert.deepEqual(loads,[{date:'2026-10-16',baseline:'2026-10-15'}]);assert.equal(nodes.date.value,'2026-10-16');
 assert.equal(ctx.initialRecordedDate(['2026-10-16','2026-10-19','2026-02-30','bad']), '2026-10-16');
 now=Date.parse('2026-10-19T04:00:00Z');assert.equal(ctx.initialRecordedDate(['2026-10-16','2026-10-19']),'2026-10-19');assert.equal(ctx.initialRecordedDate(['2026-10-16']),'2026-10-16');
 now=Date.parse('2026-10-18T18:31:00Z');assert.equal(ctx.initialRecordedDate(['2026-10-19']),'2026-10-19','IST date, independently of host timezone');
});

test('selected session displays distinct marker counts and hides unavailable coverage',()=>{
 const html=renderBusinessDashboardV1Html({} as any);
 const markerCoverage=html.match(/function renderSessionMarkerCoverage\(date\)\{[\s\S]*?\n\}/)![0];
 const target={hidden:true,textContent:''};
 const ctx:any={
  $:()=>target,
  symbols:['NIFTY','SENSEX','BANKNIFTY'],
  recordedDateIndex:[
   {tradeDate:'2026-11-30',symbol:'NIFTY',markerCoverage:{state:'IN_PROGRESS',recordedMinutes:9,expectedMinutes:10}},
   {tradeDate:'2026-11-30',symbol:'SENSEX',markerCoverage:null},
   {tradeDate:'2026-11-27',symbol:'BANKNIFTY',markerCoverage:{state:'CLOSED_WINDOW',recordedMinutes:370,expectedMinutes:386}},
  ],
 };
 vm.createContext(ctx);
 vm.runInContext(markerCoverage,ctx);
 ctx.renderSessionMarkerCoverage('2026-11-30');
 assert.equal(target.hidden,false);
 assert.equal(target.textContent,'Recorder minute markers · NIFTY 9/10 (90.0%) at page load');
 ctx.renderSessionMarkerCoverage('2026-11-27');
 assert.equal(target.textContent,'Recorder minute markers · BANKNIFTY 370/386 (95.9%)');
 ctx.renderSessionMarkerCoverage('2026-11-26');
 assert.equal(target.hidden,true);
 assert.equal(target.textContent,'');
});
