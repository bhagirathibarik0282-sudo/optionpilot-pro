import test from 'node:test';import assert from 'node:assert/strict';
import { buildDashboardLiveInventory,DashboardLiveStore,LIVE_INDICES,type LiveEntry } from '../dashboard-live-feed.js';
import type { KiteInstrumentMasterRow } from '../kite-immediate-registry-builder.js';
import type { KiteDecodedPacket } from '../kite-websocket-binary-decoder.js';
import { Hono } from 'hono';import { mountDashboardLiveRoutes } from '../dashboard-live-http.js';
import { KiteWebSocketTransport,registerKiteTickObserver } from '../kite-websocket-transport.js';
import { deriveDashboardModelDelta } from '../dashboard-model-delta.js';
import { deriveRestOiBandEvidence } from '../dashboard-oi-rest-band-evidence.js';
const date='2026-10-16',at='2026-10-16T04:30:00.000Z',now=Date.parse(at),expiry='2026-10-19';
const entries:LiveEntry[]=[{token:1,label:'NIFTY 50',symbol:'NIFTY',role:'SPOT'},{token:2,label:'FUT',symbol:'NIFTY',role:'FUTURE',expiry:'2026-10-27'},...['CE','PE'].flatMap((side,i)=>[22000,22100].map((strike,j)=>({token:10+i*2+j,label:side+strike,symbol:'NIFTY' as const,role:'OPTION' as const,expiry,strike,side:side as 'CE'|'PE'})))];
function packet(token:number,extra:Partial<KiteDecodedPacket>={}):KiteDecodedPacket{return {mode:'full',isIndex:token===1,instrumentToken:token,lastPrice:token===1?22005:token===2?22015:100,exchangeTimestamp:at,oi:100,close:90,...extra};}
function fixture(){const store=new DashboardLiveStore({entries,missing:[],omittedExpiries:[],date});store.ingest(entries.map(e=>packet(e.token)),at);return store;}
test('opt-in Model Delta reuses exact cached full packets and never changes the default feed',()=>{
 const store=fixture(),normal=store.premiums(now,{view:'ladder'});assert(normal.rows.every(r=>!('modelDelta' in r)));
 const modeled=store.premiums(now,{view:'ladder',modelDelta:true});assert(modeled.rows.some(r=>r.modelDelta?.source==='BLACK_SCHOLES_MODEL'));
 for(const row of modeled.rows){if(!row.modelDelta)continue;assert.equal(row.modelDelta.token,row.identity!.token);assert.equal(row.modelDelta.premium,row.price);assert.equal(row.modelDelta.annualRiskFreeRate,.05);assert.equal(row.modelDelta.annualDividendYield,0);assert.equal(Math.sign(row.modelDelta.delta),row.identity!.side==='CE'?1:-1);}
 assert.strictEqual(store.premiums(now+1,{view:'ladder',modelDelta:true}).rows[0].modelDelta,modeled.rows[0].modelDelta,'bounded same-second computation cache');
 assert(store.premiums(now+5001,{view:'ladder',modelDelta:true}).rows.every(r=>r.modelDelta===null));
 assert(store.premiums(now+5001,{view:'ladder',modelDelta:true}).rows.some(r=>r.price!==null),'price remains independently live');
 const oldSpot=fixture();oldSpot.ingest(entries.filter(e=>e.role==='OPTION').map(e=>packet(e.token,{exchangeTimestamp:new Date(now+2500).toISOString()})),new Date(now+2500).toISOString());assert(oldSpot.premiums(now+2500,{view:'ladder',modelDelta:true}).rows.every(r=>r.modelDelta===null),'Spot skew >2s cannot create a model');
});
test('Model Delta rejects wrong identity, stale/future/partial packets, expiry and impossible premium',()=>{
 const entry=entries[2],spotEntry=entries[0],spot=packet(1),option=packet(entry.token);
 assert(deriveDashboardModelDelta(entry,option,at,spotEntry,spot,at,now));
 for(const patch of [{instrumentToken:999},{mode:'quote'},{exchangeTimestamp:null},{exchangeTimestamp:new Date(now+1).toISOString()},{lastPrice:1e9}])assert.equal(deriveDashboardModelDelta(entry,{...option,...patch} as any,at,spotEntry,spot,at,now),null);
 assert.equal(deriveDashboardModelDelta({...entry,expiry:'2026-10-15'},option,at,spotEntry,spot,at,now),null);
 assert.equal(deriveDashboardModelDelta(entry,option,at,{...spotEntry,symbol:'SENSEX'},spot,at,now),null);
 assert.equal(deriveDashboardModelDelta(entry,option,at,spotEntry,{...spot,isIndex:false},at,now),null);
});
test('model request flag is explicit, ladder-only and rejects malformed values',async()=>{
 const app=new Hono();mountDashboardLiveRoutes(app);
 for(const path of ['/dashboard-live/premiums?modelDelta=1','/dashboard-live/premiums?view=ladder&modelDelta=0','/dashboard-live/premiums?view=ladder&modelDelta=true'])assert.equal((await app.request(path)).status,400);
 assert.equal((await app.request('/dashboard-live/premiums?view=ladder&modelDelta=1')).status,200);
});
test('full PCR and walls require the complete exact-expiry inventory; zero OI is valid',()=>{
 const s=fixture(),a=s.snapshot(now).indices[0];assert.equal(a.fullPcr,1);assert.equal(a.ceTotal,200);assert.equal(a.peTotal,200);assert.deepEqual(a.callWall?.tiedStrikes,[22000,22100]);assert.equal(a.strike,22000);assert.equal(a.futuresBasis,10);
 s.ingest([packet(12,{oi:0})],at);assert.equal(s.snapshot(now).indices[0].fullPcr,.5);
 assert.equal(s.snapshot(now).indices[0].greeks.iv,null);
 const missing=new DashboardLiveStore({entries,missing:[],omittedExpiries:[],date});missing.ingest(entries.slice(0,-1).map(e=>packet(e.token)),at);assert.equal(missing.snapshot(now).indices[0].fullPcr,null);assert.equal(missing.snapshot(now).indices[0].callWall,null);
});
test('stale, missing source time, old session, out-of-order, invalid prices and partial modes fail closed',()=>{
 const s=fixture();assert.equal(s.snapshot(now+31000).indices[0].spot.price,null);assert.equal(s.snapshot(now+86400000).indices[0].fullPcr,null);
 s.ingest([packet(1,{exchangeTimestamp:'2026-10-16T04:29:59Z',lastPrice:1})],at);assert.equal(s.snapshot(now).indices[0].spot.price,22005);
 s.ingest([packet(1,{exchangeTimestamp:null,lastPrice:2}),packet(1,{mode:'quote',lastPrice:3}),packet(1,{exchangeTimestamp:'2026-10-15T04:30:00Z',lastPrice:4}),packet(1,{exchangeTimestamp:'2026-10-16T04:31:00Z',lastPrice:5})],at);assert.equal(s.snapshot(now).indices[0].spot.price,22005);
 s.ingest([packet(1,{lastPrice:0})],at);assert.equal(s.snapshot(now).indices[0].spot.price,null);
 s.ingest([packet(10,{oi:undefined})],at);assert.equal(s.snapshot(now).indices[0].fullPcr,null);
});
test('selection never substitutes a missing exact strike and independent expiry inventory remains explicit',()=>{
 const s=fixture();assert.equal(s.snapshot(now,{NIFTY:{expiry:'2026-10-01',strike:22000}}).indices[0].expiry,null);const a=s.snapshot(now,{NIFTY:{expiry,strike:99999}}).indices[0];assert.equal(a.strike,null);assert.equal(a.ce.price,null);assert.equal(a.pe.oi,null);
 assert.equal(s.snapshot(now,{NIFTY:{expiry,strike:22100}}).indices[0].ce.identity?.strike,22100);
});
function master(){let token=1;const rows:KiteInstrumentMasterRow[]=[];for(const [symbol,label,exchange] of [['NIFTY','NIFTY 50','NSE'],['SENSEX','SENSEX','BSE'],['BANKNIFTY','NIFTY BANK','NSE']]){rows.push({instrument_token:token++,tradingsymbol:label,exchange,segment:'INDICES'});rows.push({instrument_token:token++,tradingsymbol:symbol+'FUT',exchange,instrument_type:'FUT',name:symbol,expiry:'2026-10-27'});for(const exp of [expiry,'2026-10-26'])for(const side of ['CE','PE'])rows.push({instrument_token:token++,tradingsymbol:symbol+exp+side,exchange,name:symbol,expiry:exp,strike:22000,instrument_type:side});}rows.push({instrument_token:token++,tradingsymbol:'INDIA VIX',exchange:'NSE',segment:'INDICES'});return rows;}
test('capacity retains whole chains across indices, reports omitted expiries and rejects ambiguous identities',()=>{
 const rows=master(),inventory=buildDashboardLiveInventory(rows,date,[],13);assert.equal(inventory.entries.length,13);assert.equal(inventory.omittedExpiries.length,3);
 for(const s of LIVE_INDICES)assert.equal(inventory.entries.filter(e=>e.symbol===s&&e.role==='OPTION').length,2);
 const ambiguous=master();ambiguous.push({...ambiguous.find(r=>r.name==='NIFTY'&&r.instrument_type==='CE')!,instrument_token:9999});const other=buildDashboardLiveInventory(ambiguous,date,[]);assert(other.omittedExpiries.includes('NIFTY|'+expiry));
});
test('read routes validate selection and default runtime has no live numbers when disabled',async()=>{
 const app=new Hono();mountDashboardLiveRoutes(app);let r=await app.request('/dashboard-live');assert.equal(r.status,200);const body=await r.json();assert.equal(body.connectionState,'DISABLED');assert.equal(body.snapshot,null);assert.equal(body.createsOrders,false);
 for(const path of ['/dashboard-live?NIFTY_strike=NaN','/dashboard-live/stream?NIFTY_expiry=bad']){r=await app.request(path);assert.equal(r.status,400);}
});
test('display-only socket does not broadcast into existing Telegram/selector tick observers',()=>{
 let callback:any,seen=0,ingested=0;const unsubscribe=registerKiteTickObserver(()=>{seen++;});
 const socket:any={binaryType:'',readyState:1,send(){},close(){},addEventListener(type:string,fn:any){if(type==='message')callback=fn;}};
 const transport=new KiteWebSocketTransport({apiKey:'test',accessToken:'test',instrumentTokens:[257],broadcastObservers:false,socketFactory:()=>socket,onTicks:()=>{ingested++;}});
 transport.connect();const frame=new ArrayBuffer(14),v=new DataView(frame);v.setUint16(0,1);v.setUint16(2,8);v.setInt32(4,257);v.setInt32(8,10000);callback({data:frame});assert.equal(ingested,1);assert.equal(seen,0);transport.disconnect();unsubscribe();
});
test('SSE sends a real snapshot envelope and respects stream cancellation',async()=>{
 const app=new Hono();const sample:any={connectionState:'DISABLED',snapshot:null,createsOrders:false};mountDashboardLiveRoutes(app,()=>sample);
 const controller=new AbortController();const response=await app.request('/dashboard-live/stream',{signal:controller.signal});assert.equal(response.status,200);assert(response.headers.get('Content-Type')?.includes('text/event-stream'));const reader=response.body!.getReader();const value=await reader.read();const text=new TextDecoder().decode(value.value);assert(text.includes('event: snapshot'));assert(text.includes('"connectionState":"DISABLED"'));controller.abort();await reader.cancel();
});
test('same-second packets retain real millisecond receipt times without inventing exchange precision',()=>{
 const store=fixture(),before=store.revision(),received='2026-10-16T04:30:00.125Z';store.ingest([packet(1,{lastPrice:22006})],received);const a=store.snapshot(now+125).indices[0];assert(store.revision()>before);assert.equal(a.spot.price,22006);assert.equal(a.spot.observedAt,at);assert.equal(a.spot.receivedAt,received);
});
test('SSE publishes changed revisions without waiting for its idle heartbeat',async()=>{
 const app=new Hono();let version=1,reads=0;mountDashboardLiveRoutes(app,()=>({connectionState:'OPEN',snapshot:{sequence:version},reads:++reads}) as any,()=>String(version));
 const controller=new AbortController(),response=await app.request('/dashboard-live/stream',{signal:controller.signal}),reader=response.body!.getReader();const first=new TextDecoder().decode((await reader.read()).value);assert(first.includes('"sequence":1'));version=2;const next=new TextDecoder().decode((await reader.read()).value);assert(next.includes('"sequence":2'));assert.equal(reads,2);controller.abort();await reader.cancel();
});
test('band ATM reader reuses the exact existing spot cache and cannot refresh a stale quote',()=>{
 const store=fixture(),before=store.revision();assert.deepEqual(store.spotQuote('NIFTY',now),store.snapshot(now).indices[0].spot);assert.equal(store.revision(),before);
 assert.equal(store.spotQuote('NIFTY',now+31000).price,null);assert.equal(store.spotQuote('SENSEX',now).price,null);assert.equal(store.revision(),before);
});

test('one ATM CE/PE pair per actual listed expiry; never treat expiry dates as numbered DTE rows',()=>{
 const other='2026-10-26';
 const extra:LiveEntry[]=[21900,22100].flatMap((strike,i)=>[
  {token:200+i, label:'NIFTY'+other+strike+'CE',symbol:'NIFTY' as const,role:'OPTION' as const,expiry:other,strike,side:'CE' as const},
  {token:210+i, label:'NIFTY'+other+strike+'PE',symbol:'NIFTY' as const,role:'OPTION' as const,expiry:other,strike,side:'PE' as const}
 ]);
 const all=[...entries,...extra],store=new DashboardLiveStore({entries:all,missing:[],omittedExpiries:[],date});
 store.ingest(all.map(e=>packet(e.token)),at);
 const view=store.snapshot(now,{NIFTY:{expiry:other,strike:22100}});
 const ladder=view.atmExpiryLadder.find(g=>g.symbol==='NIFTY')!;
 assert.deepEqual(ladder.rows.map(r=>r.expiry),[expiry,other]);
 assert.deepEqual(ladder.rows.map(r=>r.strike),[22000,22100]);
 assert(ladder.rows.every(r=>r.ce?.identity?.expiry===r.expiry&&r.pe?.identity?.expiry===r.expiry));
 assert(ladder.rows.every(r=>r.ce?.identity?.strike===r.strike&&r.pe?.identity?.strike===r.strike));
 assert(ladder.rows.every(r=>r.ce?.price===100&&r.pe?.price===100));
 assert(ladder.rows.every(r=>!('dte' in r)),'display identity is exact expiry, not a guessed weekly DTE');
 assert.equal(view.indices[0].expiry,other,'selected single-expiry chart remains separate');
 const old=store.snapshot(now+31000).atmExpiryLadder[0].rows;
 assert(old.every(r=>r.strike===null&&r.ce===null&&r.pe===null),'stale spot cannot select an ATM strike');
});
test('no invented opposite premium or ATM strike without an exact same-expiry paired strike',()=>{
 const solo:LiveEntry={token:250,label:'CE unmatched',symbol:'NIFTY',role:'OPTION',expiry:'2026-11-02',side:'CE',strike:22200};
 const store=new DashboardLiveStore({entries:[...entries,solo],missing:[],omittedExpiries:[],date});
 store.ingest([...entries,solo].map(e=>packet(e.token)),at);
 const row=store.snapshot(now).atmExpiryLadder[0].rows.find(r=>r.expiry===solo.expiry)!;
 assert.equal(row.strike,null);assert.equal(row.ce,null);assert.equal(row.pe,null);
});

test('daily Open/High in ATM expiry quote are broker packet fields only, gated by freshness',()=>{
 const store=fixture();
 const atFresh=new Date(now+1000).toISOString();
 store.ingest([packet(10,{open:110,high:110,low:89,lastPrice:100,exchangeTimestamp:atFresh})],atFresh);
 const q=store.snapshot(now+1000).atmExpiryLadder[0].rows.find(r=>r.expiry===expiry)?.ce;
 assert.equal(q?.dayOpen,110);
 assert.equal(q?.dayHigh,110);
 assert.equal(store.snapshot(now+32000).atmExpiryLadder[0].rows.find(r=>r.expiry===expiry)?.ce,null,'stale spot withholds ATM selection');
 const staleQuote=store.premiums(now+32000,{view:'ladder'}).rows.find(r=>r.identity?.token===10);
 assert.equal(staleQuote?.dayOpen,null,'stale option OHLC never remains published');
 assert.equal(staleQuote?.dayHigh,null);
 store.ingest([packet(10,{open:undefined,high:undefined,lastPrice:95,exchangeTimestamp:atFresh})],atFresh);
 assert.equal(store.snapshot(now+1000).atmExpiryLadder[0].rows.find(r=>r.expiry===expiry)?.ce?.dayOpen,null);
 assert.equal(store.snapshot(now+1000).atmExpiryLadder[0].rows.find(r=>r.expiry===expiry)?.ce?.dayHigh,null);
});


test('read-only WS OI diagnostic distinguishes fresh, valid zero, missing OI and stale quotes for exact 15 CE/PE strikes',()=>{
 const options:LiveEntry[]=Array.from({length:15},(_,i)=>['CE','PE'].map((side,j)=>({
  token:800+i*2+j,label:'TEST'+i+side,role:'OPTION' as const,symbol:'NIFTY' as const,expiry,
  strike:22000+(i-7)*50,side:side as 'CE'|'PE'
 }))).flat();
 const s=new DashboardLiveStore({date,missing:[],omittedExpiries:[],entries:[entries[0],...options]});
 s.ingest([packet(1),...options.map(e=>packet(e.token))],at);
 const before=s.revision(),audit=s.auditOiBand('NIFTY',expiry,now,22000);
 assert.equal(audit.state,'COMPLETE');assert.equal(audit.coverage.expected,30);assert.equal(audit.coverage.freshOi,30);
 assert.equal(audit.rows.length,30);assert.equal(audit.rows[0].strike,21650);
 assert.equal(s.revision(),before,'read-only audit cannot mutate cache');
 s.ingest([packet(800,{oi:0}),packet(801,{oi:undefined})],at);
 const partial=s.auditOiBand('NIFTY',expiry,now,22000);
 assert.equal(partial.state,'PARTIAL');assert.equal(partial.coverage.freshOi,29);
 assert.equal(partial.rows.find(r=>r.token===800)?.zeroOi,true,'real zero is valid');
 assert.equal(partial.rows.find(r=>r.token===801)?.reason,'OI_NOT_IN_FRESH_WS_PACKET');
 assert.equal(s.auditOiBand('NIFTY',expiry,now+31000,22000).rows[0].reason,'WS_SOURCE_STALE');
 assert.equal(s.auditOiBand('NIFTY',expiry,now,99999).state,'FOCUS_STRIKE_NOT_LISTED');
 const noSpot=new DashboardLiveStore({date,missing:[],omittedExpiries:[],entries:[entries[0],...options]});
 noSpot.ingest(options.map(e=>packet(e.token)),at);
 assert.equal(noSpot.auditOiBand('NIFTY',expiry,now).state,'NO_FRESH_SPOT_OR_STRIKES');
 assert.equal(noSpot.auditOiBand('NIFTY',expiry,now,22000).coverage.freshOi,30,'explicit focus remains auditable without spot');
});

test('PCR audit optional focus strike is validated and forwarded without invoking a broker',async()=>{
 const app=new Hono(),seen:(number|undefined)[]=[];
 mountDashboardLiveRoutes(app,undefined,undefined,((_symbol:string,_expiry:string,focus?:number)=>{
  seen.push(focus);return {readOnly:true,extraBrokerRequests:0,wsAudit:null};
 }) as any);
 const base='/dashboard-live/pcr-audit?symbol=NIFTY&expiry='+expiry;
 assert.equal((await app.request(base+'&strike=22000')).status,200);
 assert.deepEqual(seen,[22000]);
 for(const invalid of ['0','NaN','-1','2e4','Infinity']){
  assert.equal((await app.request(base+'&strike='+invalid)).status,400);
 }
 assert.deepEqual(seen,[22000],'bad audit selections never reach the read side');
 assert.equal((await app.request(base)).status,200);
 assert.deepEqual(seen,[22000,undefined],'existing audit clients remain compatible');
});


test('REST OI candidate restores separately verified exact 30 legs without promoting incomplete full PCR',()=>{
 const legs:LiveEntry[]=Array.from({length:15},(_,i)=>['CE','PE'].map((side,j)=>({
  token:900+i*2+j,label:'L'+i+side,symbol:'NIFTY' as const,role:'OPTION' as const,expiry,
  strike:22000+(i-7)*50,side:side as 'CE'|'PE'
 }))).flat();
 const store=new DashboardLiveStore({entries:[entries[0],...legs],date,missing:[],omittedExpiries:[]});
 store.ingest([packet(1)],at);
 const ws=store.auditOiBand('NIFTY',expiry,now,22000);
 assert.equal(ws.coverage.freshOi,0,'WebSocket remains independently missing');
 const rest:any={source:'KITE_REST_FULL_EXPIRY_SNAPSHOT',symbol:'NIFTY',expiry,fetchState:'OK',
  freshnessState:'INCOMPLETE',expected:30,checkedAt:at,cycleStartedAt:at,
  rows:legs.map((e,i)=>({symbol:e.symbol,expiry:e.expiry,strike:e.strike,side:e.side,token:e.token,
   responseToken:e.token,sourceAt:at,oi:i===0?0:100}))};
 const before=JSON.stringify(rest),read=deriveRestOiBandEvidence(ws,rest,now);
 assert.equal(read?.coverage.verifiedRestOi,30);
 assert.equal(read?.state,'COMPLETE_BAND');
 assert.equal(read?.bandWallRanks?.scope,'EXACT_ATM_PLUS_MINUS_7_ONLY');
 assert.equal(read?.bandWallRanks?.ce.length,3);
 assert.equal(read?.bandWallRanks?.pe.length,3);
 assert.equal(read?.bandWallRanks?.ce[0]?.tied,true,'equal CE OI is explicitly tied');
 assert.equal(read?.coverage.zeroOi,1,'real broker zero is not missing');
 assert.equal(read?.rows[0].oi,0);
 assert.equal(read?.fullPcr,null,'REST band never becomes full PCR');
 assert.equal(read?.rows[0].source,'KITE_REST_FULL_EXPIRY_SNAPSHOT');
 assert.equal(JSON.stringify(rest),before,'derivation is pure');
 assert.equal(store.premiums(now,{view:'ladder'}).rows.every(r=>r.oi===null),true,'WS quote and UI contract are not silently changed');
});

test('REST OI refuses token swaps, duplicate, carried prior-session, expired cycle and wrong expiry independently',()=>{
 const legs:LiveEntry[]=Array.from({length:15},(_,i)=>['CE','PE'].map((side,j)=>({
  token:950+i*2+j,label:'P'+i+side,symbol:'NIFTY' as const,role:'OPTION' as const,expiry,
  strike:22000+(i-7)*50,side:side as 'CE'|'PE'
 }))).flat();
 const store=new DashboardLiveStore({entries:[entries[0],...legs],date,missing:[],omittedExpiries:[]});
 store.ingest([packet(1)],at);
 const ws=store.auditOiBand('NIFTY',expiry,now,22000);
 const base:any={source:'KITE_REST_FULL_EXPIRY_SNAPSHOT',symbol:'NIFTY',expiry,fetchState:'OK',freshnessState:'INCOMPLETE',
  expected:30,checkedAt:at,cycleStartedAt:at,rows:legs.map(e=>({symbol:e.symbol,expiry:e.expiry,strike:e.strike,
  side:e.side,token:e.token,responseToken:e.token,sourceAt:at,oi:5}))};
 const changed=(fn:(a:any)=>void)=>{const a=structuredClone(base);fn(a);return deriveRestOiBandEvidence(ws,a,now);};
 assert.equal(changed(a=>a.rows[0].responseToken=123)?.coverage.verifiedRestOi,29);
 assert.equal(changed(a=>a.rows[0].responseToken=123)?.bandWallRanks,null,'incomplete band never publishes walls');
 assert.equal(changed(a=>a.rows[0].token=123)?.rows[0].reason,'REST_IDENTITY_MISMATCH');
 assert.equal(changed(a=>a.rows[0].sourceAt='2026-10-15T04:30:00.000Z')?.coverage.verifiedRestOi,29);
 assert.equal(changed(a=>a.rows[0].oi=null)?.coverage.verifiedRestOi,29);
 assert.equal(changed(a=>a.rows[0].oi=-1)?.coverage.verifiedRestOi,29);
 assert.equal(changed(a=>a.rows[1]={...a.rows[0]})?.coverage.verifiedRestOi,28);
 assert.equal(changed(a=>a.checkedAt='2026-10-16T04:28:00.000Z')?.coverage.verifiedRestOi,0);
 assert.equal(changed(a=>a.expiry='2026-11-17')?.coverage.verifiedRestOi,0);
 assert.equal(changed(a=>a.source='OTHER_SOURCE')?.coverage.verifiedRestOi,0);
 assert.equal(changed(a=>a.fetchState='RATE_LIMITED')?.coverage.verifiedRestOi,0);
 assert.equal(deriveRestOiBandEvidence(ws,base,now+86400000),null,'next session never borrows today');
 assert.equal(deriveRestOiBandEvidence(null,base,now),null,'no WS band identity means no substitution');
 assert.equal(deriveRestOiBandEvidence(ws,base,Date.parse(date+'T09:14:59+05:30')),null,
  '09:15 opening check cannot promote pre-open evidence');
 assert.equal(deriveRestOiBandEvidence(ws,base,Date.parse(date+'T15:30:00+05:30')),null,
  'market-close check must withhold OI');
 assert.equal(deriveRestOiBandEvidence({...ws,checkedAt:'2026-10-16T04:28:00Z'},base,now),null,
  'a stale WebSocket audit cannot authenticate a fresh REST result');
 const ranked=structuredClone(base);
 ranked.rows[0].oi=30;ranked.rows[2].oi=20;ranked.rows[4].oi=10;ranked.rows[1].oi=0;
 const order=deriveRestOiBandEvidence(ws,ranked,now);
 assert.deepEqual(order?.bandWallRanks?.ce.map((r:any)=>[r.rank,r.strike,r.oi,r.tied]),
  [[1,21650,30,false],[2,21700,20,false],[3,21750,10,false]],'current ATM band top-three CE ranks deterministic');
 assert.equal(order?.bandWallRanks?.pe[0]?.tied,true,'PE ties remain labelled; valid zero is not a wall');
});

test('supplemental participation stocks preserve existing option expiry coverage',()=>{
 const rows=master();
 const stocks=['BHARTIARTL','LT','ITC'];
 const stockRows=stocks.map((tradingsymbol,i)=>({
  instrument_token:100+i,tradingsymbol,exchange:'NSE',instrument_type:'EQ',
 }));
 const keys=stocks.map(symbol=>'NSE:'+symbol);
 rows.push(...stockRows);
 const original=buildDashboardLiveInventory(rows,date,[],13);
 const full=buildDashboardLiveInventory(rows,date,[],13,keys);
 assert.deepEqual(full.entries,original.entries);
 assert.deepEqual(full.omittedExpiries,original.omittedExpiries);
 assert(keys.every(key=>full.missing.includes(key)));
 const withAllExpiries=buildDashboardLiveInventory(rows,date,[],22);
 const spare=buildDashboardLiveInventory(rows,date,[],22,keys);
 assert.deepEqual(spare.entries.filter(entry=>entry.role==='STOCK').map(entry=>entry.label),stocks);
 assert.deepEqual(spare.entries.filter(entry=>entry.role!=='STOCK'),withAllExpiries.entries);
 const ambiguous=buildDashboardLiveInventory([...rows,{...stockRows[0],instrument_token:200}],date,[],22,keys);
 assert(ambiguous.missing.includes(keys[0]));
 assert(!ambiguous.entries.some(entry=>entry.label===stocks[0]));
});
