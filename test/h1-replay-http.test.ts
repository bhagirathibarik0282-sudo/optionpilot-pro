import { createRecordedDashboardDriveSource } from "../recorded-dashboard-drive-source.js";
import type { H1ReplayRequest } from "../h1-replay-http.js";
import test from "node:test";
import assert from "node:assert/strict";
import { buildH1ReplayContinuity, buildH1ReplayMarkerGapEvidence, limitH1ReplayReads, parseH1ReplayRequest, runH1ReplayRead, runH1ReplayPairRead } from "../h1-replay-http.js";

test('raw canonical read avoids wide database sort and retains exact microsecond row order privately',async()=>{
 const request={symbol:'NIFTY',tradeDate:'2026-10-19',fromTime:'10:45',toTime:'10:45',scope:'FULL'} as const;
 const input=[
   {minute_bucket:new Date('2026-10-19T05:15:00Z'),snapshot_id:'later',__h1_source_order_us:'1792386900000002',market:{value:2}},
   {minute_bucket:new Date('2026-10-19T05:15:00Z'),snapshot_id:'earlier',__h1_source_order_us:'1792386900000001',market:{value:1}},
   {minute_bucket:new Date('2026-10-19T05:15:00Z'),snapshot_id:'earlier',__h1_source_order_us:'1792386900000001',market:{value:1}}];
 const result=await runH1ReplayRead(request,async(sql:string)=>{
   if(sql.includes("kind = 'H1_CANONICAL_MARKET_ARCHIVE'")){
     assert.doesNotMatch(sql,/ORDER BY/);assert.match(sql,/EXTRACT\(EPOCH/);return input as any;
   }
   return [] as any;
 });
 assert.equal(result.ok,true);assert.deepEqual(result.canonical?.map(r=>r.snapshot_id),['earlier','earlier','later']);
 assert(result.canonical?.every(r=>!('__h1_source_order_us' in r)));
 assert.equal(result.canonical?.[0].market,input[1].market,'large JSON object is retained by reference');
 assert.equal(result.counts?.canonical,3);
 assert.equal(input[0].snapshot_id,'later','source array is not reordered');
});

test('paired sessions share two archive scans while preserving all rows, joins and coverage',async()=>{
 const requests=[{symbol:'NIFTY',tradeDate:'2026-10-19',fromTime:'10:42',toTime:'10:48',scope:'FULL'},
   {symbol:'NIFTY',tradeDate:'2026-10-16',fromTime:'09:15',toTime:'15:30',scope:'FULL'}] as const;
 const markers=[{minute_bucket:'2026-10-19T05:12:00.000Z',truth_verdict:'TRUE'},
   {minute_bucket:'2026-10-19T05:15:00.000Z',truth_verdict:'STALE'},
   {minute_bucket:'2026-10-16T10:00:00.000Z',truth_verdict:'TRUE'}];
 const canonical=markers.flatMap((m,i)=>[{...m,symbol:'NIFTY',snapshot_id:'s'+i,market:{value:i}},
   {...m,symbol:'NIFTY',snapshot_id:'s'+i,market:{value:i}}]);
 const calls:{sql:string;params:unknown[]}[]=[];
 const inWindow=(r:any,date:unknown,from:unknown,to:unknown)=>Date.parse(r.minute_bucket)>=Date.parse(date+'T'+from+':00+05:30')&&Date.parse(r.minute_bucket)<=Date.parse(date+'T'+to+':00+05:30');
 const read=async(sql:string,params:unknown[])=>{
   calls.push({sql,params});
   const source=sql.includes("kind = 'H1_TRUTH_MARKER'")?markers:sql.includes("kind = 'H1_CANONICAL_MARKET_ARCHIVE'")?canonical:null;
   if(source)return source.filter(r=>inWindow(r,params[1],params[2],params[3])||params.length===7&&inWindow(r,params[4],params[5],params[6])).sort((a,b)=>Date.parse(a.minute_bucket)-Date.parse(b.minute_bucket)) as any;
   if(sql.includes('jsonb_to_recordset'))return JSON.parse(String(params[1])).map((m:any)=>({...m,symbol:params[0]}));
   return [] as any;
 };
 const singles=await Promise.all(requests.map(q=>runH1ReplayRead(q,read)));calls.length=0;
 const paired=await runH1ReplayPairRead(requests,read);
 const stable=({queryTimingsMs,...value}:any)=>value;
 assert.deepEqual(paired.map(stable),singles.map(stable));
 assert.equal(calls.filter(c=>c.sql.includes("kind = 'H1_TRUTH_MARKER'")).length,1);
 assert.equal(calls.filter(c=>c.sql.includes("kind = 'H1_CANONICAL_MARKET_ARCHIVE'")).length,1);
 assert.equal(paired[0].canonical?.length,4);assert.equal(paired[1].canonical?.length,2);
 const joins=calls.filter(c=>c.sql.includes('jsonb_to_recordset'));
 assert.equal(joins.length,6);
 assert(joins.every(c=>JSON.parse(String(c.params[1])).every((m:any)=>inWindow(m,String(c.params[2]).slice(0,10),String(c.params[2]).slice(11,16),String(c.params[3]).slice(11,16)))));
});

test('failed combined archive scan falls back once per session and preserves prior-only failure',async()=>{
 const requests=[{symbol:'NIFTY',tradeDate:'2026-10-19',fromTime:'10:45',toTime:'10:45',scope:'FULL'},
   {symbol:'NIFTY',tradeDate:'2026-10-16',fromTime:'09:15',toTime:'15:30',scope:'FULL'}] as const;
 const canonicalCalls:unknown[][]=[];
 const read=async(sql:string,params:unknown[])=>{
   if(sql.includes("kind = 'H1_CANONICAL_MARKET_ARCHIVE'")){
     canonicalCalls.push(params);
     if(params.length===7||params[1]==='2026-10-16')throw Error('prior archive invalid');
   }
   return [] as any;
 };
 const paired=await runH1ReplayPairRead(requests,read);
 assert.equal(paired[0].ok,true);assert.equal(paired[1].ok,false);assert.equal(paired[1].reason,'prior archive invalid');
 assert.equal(canonicalCalls.length,3);assert.equal(canonicalCalls.filter(p=>p.length===7).length,1);
});

test('same-date or different-index requests retain original independent scans',async()=>{
 for(const second of [{symbol:'SENSEX',tradeDate:'2026-10-16'},{symbol:'NIFTY',tradeDate:'2026-10-19'}] as const){
   let scans=0;
   const first={symbol:'NIFTY',tradeDate:'2026-10-19',fromTime:'10:45',toTime:'10:45',scope:'FULL'} as const;
   const pair=await runH1ReplayPairRead([first,{...first,...second}],async(sql:string,params:unknown[])=>{
     if(sql.includes("kind = 'H1_CANONICAL_MARKET_ARCHIVE'")){scans++;assert.equal(params.length,4);}
     return [] as any;
   });
   assert(pair.every(r=>r.ok));assert.equal(scans,2);
 }
});

test('replay freezes one latest-marker lookup for all normalized tables and exposes read timings',async()=>{
 const request={symbol:'NIFTY',tradeDate:'2026-10-23',fromTime:'09:15',toTime:'09:15',scope:'CORE'} as const;
 const calls:{sql:string;params:unknown[]}[]=[],markers=[{minute_bucket:new Date('2026-10-23T03:45:00Z'),truth_verdict:'STALE'}];
 const read=async(sql:string,params:unknown[])=>{calls.push({sql,params});return (sql.includes("kind = 'H1_TRUTH_MARKER'")?markers:sql.includes('jsonb_to_recordset')?[{symbol:'NIFTY',minute_bucket:markers[0].minute_bucket,truth_verdict:'STALE'}]:[]) as any;};
 const r=await runH1ReplayRead(request,read);assert.equal(r.ok,true);assert.equal(calls.filter(c=>c.sql.includes("kind = 'H1_TRUTH_MARKER'")).length,1);
 const tableCalls=calls.filter(c=>c.sql.includes('jsonb_to_recordset'));assert.equal(tableCalls.length,3);
 for(const c of tableCalls){assert.equal(c.params[0],'NIFTY');assert.equal(c.params[1],JSON.stringify(markers));assert.equal(c.params[2],'2026-10-23T09:15:00+05:30');assert.equal(c.params[3],'2026-10-23T09:15:00+05:30');assert(c.sql.includes('JOIN markers'));assert.match(c.sql,/\.created_at, h\.created_at AS truth_marker_created_at/);assert(c.sql.includes('minute_bucket <= $4::timestamptz'));}
 assert(tableCalls.find(c=>c.sql.includes('option_snapshot_1m'))!.sql.includes('atm_offset BETWEEN -7 AND 7'));assert.equal(r.market?.[0].truth_verdict,'STALE');assert.equal(r.continuity?.truthCounts.STALE,1);assert.equal(r.counts?.markers,1);assert('markers' in r.queryTimingsMs!);
});

test('no markers never exposes unmarked normalized prices; failed reads remain failed with timings',async()=>{
 const request={symbol:'SENSEX',tradeDate:'2026-10-23',fromTime:'09:15',toTime:'09:15',scope:'FULL'} as const;const calls:string[]=[];
 const r=await runH1ReplayRead(request,async(sql:string)=>{calls.push(sql);return [] as any;});assert.equal(r.ok,true);assert.deepEqual(r.market,[]);assert(!calls.some(s=>s.includes('jsonb_to_recordset')));assert.equal(r.continuity?.complete,false);assert.equal(r.queryTimingsMs?.market,0);
 const bad=await runH1ReplayRead(request,async()=>{throw Error('read failed');});assert.equal(bad.ok,false);assert.equal(bad.reason,'read failed');assert(!bad.market);assert('markers' in bad.queryTimingsMs!);
});

test("accepts bounded NIFTY full-session replay request", () => {
  const parsed = parseH1ReplayRequest({
    symbol: "nifty",
    tradeDate: "2026-08-31",
    fromTime: "09:15",
    toTime: "15:30",
    scope: "core",
  });
  assert.equal(parsed.ok, true);
  if (parsed.ok) {
    assert.deepEqual(parsed.value, {
      symbol: "NIFTY",
      tradeDate: "2026-08-31",
      fromTime: "09:15",
      toTime: "15:30",
      scope: "CORE",
    });
  }
});

test("rejects symbols outside the fixed index whitelist", () => {
  const parsed = parseH1ReplayRequest({ symbol: "MIDCPNIFTY", tradeDate: "2026-08-31" });
  assert.deepEqual(parsed, { ok: false, reason: "INVALID_SYMBOL" });
});

test("rejects invalid calendar dates", () => {
  const parsed = parseH1ReplayRequest({ symbol: "NIFTY", tradeDate: "2026-02-31" });
  assert.deepEqual(parsed, { ok: false, reason: "INVALID_TRADE_DATE" });
});

test("rejects ranges outside the regular market session", () => {
  const beforeOpen = parseH1ReplayRequest({ symbol: "NIFTY", tradeDate: "2026-08-31", fromTime: "09:14", toTime: "15:30" });
  assert.deepEqual(beforeOpen, { ok: false, reason: "OUTSIDE_MARKET_SESSION" });

  const afterClose = parseH1ReplayRequest({ symbol: "NIFTY", tradeDate: "2026-08-31", fromTime: "09:15", toTime: "15:41" });
  assert.deepEqual(afterClose, { ok: false, reason: "OUTSIDE_MARKET_SESSION" });
});

test("rejects reverse time ranges and unknown scopes", () => {
  const reversed = parseH1ReplayRequest({ symbol: "NIFTY", tradeDate: "2026-08-31", fromTime: "12:00", toTime: "11:59" });
  assert.deepEqual(reversed, { ok: false, reason: "INVALID_TIME_RANGE" });

  const badScope = parseH1ReplayRequest({ symbol: "NIFTY", tradeDate: "2026-08-31", scope: "raw" });
  assert.deepEqual(badScope, { ok: false, reason: "INVALID_SCOPE" });
});


test("continuity audit exposes missing 3-minute recorder buckets instead of calling a partial day complete", () => {
  const request = {
    symbol: "SENSEX",
    tradeDate: "2026-09-03",
    fromTime: "09:15",
    toTime: "09:24",
    scope: "CORE",
  } as const;
  const rows = [
    { minute_bucket: "2026-09-03T03:45:00.000Z", truth_verdict: "TRUE" },
    { minute_bucket: "2026-09-03T03:51:00.000Z", truth_verdict: "STALE" },
  ];
  const canonical = [{ minute_bucket: "2026-09-03T03:45:00.000Z" }];
  const c = buildH1ReplayContinuity(request, rows, canonical);
  assert.equal(c.expectedBuckets, 4);
  assert.equal(c.observedMarkerBuckets, 2);
  assert.equal(c.complete, false);
  assert.deepEqual(c.missingBuckets, [
    "2026-09-03T03:48:00.000Z",
    "2026-09-03T03:54:00.000Z",
  ]);
  assert.equal(c.truthCounts.TRUE, 1);
  assert.equal(c.truthCounts.STALE, 1);
  assert.equal(c.canonicalArchiveBuckets, 1);
  assert.equal(c.allParameterArchiveSemantics, "FULL_RUNTIME_INDEX_METRICS_JSONB");
});


test("continuity coverage counts only expected 3-minute grid buckets", () => {
  const request = {
    symbol: "NIFTY",
    tradeDate: "2026-09-07",
    fromTime: "09:15",
    toTime: "09:24",
    scope: "CORE",
  } as const;
  const rows = [
    { minute_bucket: "2026-09-07T03:45:00.000Z", truth_verdict: "TRUE" },
    { minute_bucket: "2026-09-07T03:46:00.000Z", truth_verdict: "TRUE" },
    { minute_bucket: "2026-09-07T03:48:00.000Z", truth_verdict: "TRUE" },
    { minute_bucket: "2026-09-07T03:51:00.000Z", truth_verdict: "TRUE" },
    { minute_bucket: "2026-09-07T03:52:00.000Z", truth_verdict: "TRUE" },
    { minute_bucket: "2026-09-07T03:54:00.000Z", truth_verdict: "TRUE" },
  ];
  const canonical = rows.map((r) => ({ minute_bucket: r.minute_bucket }));
  const out = buildH1ReplayContinuity(request, rows, canonical);
  assert.equal(out.expectedBuckets, 4);
  assert.equal(out.observedMarkerBuckets, 6);
  assert.equal(out.coveragePct, 100);
  assert.equal(out.canonicalArchiveBuckets, 6);
  assert.equal(out.canonicalCoveragePct, 100);
  assert.equal(out.complete, true);
});


test("marker gap evidence reports raw normalized rows without granting authority", () => {
  const missing = [
    "2026-09-10T04:27:00.000Z",
    "2026-09-10T05:09:00.000Z",
  ];
  const out = buildH1ReplayMarkerGapEvidence(missing, [
    { source: "market", minute_bucket: "2026-09-10T04:27:00.000Z", row_count: 1 },
    { source: "option", minute_bucket: "2026-09-10T04:27:00.000Z", row_count: "12" },
    { source: "chain", minute_bucket: "2026-09-10T04:27:00.000Z", row_count: 2 },
    { source: "market", minute_bucket: "2026-09-10T05:09:00.000Z", row_count: 1 },
  ]);

  assert.equal(out.semantics, "RAW_NORMALIZED_TABLE_PRESENCE_WITHOUT_TRUTH_MARKER_JOIN");
  assert.equal(out.markerJoinBypassedForInspection, true);
  assert.deepEqual(out.buckets, [
    {
      minuteBucket: "2026-09-10T04:27:00.000Z",
      marketRows: 1,
      optionRows: 12,
      chainRows: 2,
    },
    {
      minuteBucket: "2026-09-10T05:09:00.000Z",
      marketRows: 1,
      optionRows: 0,
      chainRows: 0,
    },
  ]);
  assert.equal(out.writePerformed, false);
  assert.equal(out.affectsVerdict, false);
  assert.equal(out.affectsTelegram, false);
  assert.equal(out.affectsExecution, false);
});

async function replayReadHarness(missing = false, failGapRead = false) {
  const { readFileSync } = await import('node:fs');
  const { runInNewContext } = await import('node:vm');
  const { transformSync } = await import('esbuild');
  const source = readFileSync(new URL('../h1-replay-http.ts', import.meta.url), 'utf8');
  const module = { exports: {} as any }, calls: string[] = [];
  const bucket = '2026-10-16T03:45:00.000Z';
  const observed = [{ symbol: 'NIFTY', minute_bucket: bucket, truth_verdict: 'TRUE' }];
  runInNewContext(transformSync(source, { loader: 'ts', format: 'cjs' }).code, {
    module, exports: module.exports, performance, Date,
    require: (name: string) => name === './db.js' ? {
      dbIsConfigured: () => true,
      dbQuerySafe: async (sql: string) => {
        calls.push(sql);
        if (sql.includes("SELECT 'market'::text AS source")) return failGapRead ? null : { rows: [{ source: 'option', minute_bucket: '2026-10-16T03:48:00.000Z', row_count: '12' }] };
        if (sql.includes("kind = 'H1_CANONICAL_MARKET_ARCHIVE'")) return { rows: observed };
        if (sql.includes('SELECT minute_bucket, truth_verdict, created_at FROM markers')) return { rows: missing ? observed : [...observed, { ...observed[0], minute_bucket: '2026-10-16T03:48:00.000Z' }] };
        return { rows: observed };
      },
    } : { standardIndexObservationClose: () => '15:30' },
  });
  const result = await module.exports.runH1ReplayHttp({ symbol: 'NIFTY', tradeDate: '2026-10-16', fromTime: '09:15', toTime: '09:18', scope: 'CORE' });
  return { result: JSON.parse(JSON.stringify(result)), calls };
}

test('complete marker grid skips raw presence reads without changing observations', async () => {
  const { result, calls } = await replayReadHarness();
  assert.equal(result.ok, true);
  assert.equal(calls.length, 5);
  assert.deepEqual(result.markerGapEvidence.buckets, []);
  assert.equal(result.market.length, 1);
  assert.equal(result.counts.options, 1);
  assert.equal(result.queryTimingsMs.raw_gaps, 0);
  assert.equal(result.continuity.complete, true);
});

test('missing marker retains raw normalized evidence and read timing', async () => {
  const { result, calls } = await replayReadHarness(true);
  assert.equal(result.ok, true);
  assert.equal(calls.length, 6);
  assert.deepEqual(result.markerGapEvidence.buckets, [{ minuteBucket: '2026-10-16T03:48:00.000Z', marketRows: 0, optionRows: 12, chainRows: 0 }]);
  assert.equal(result.continuity.complete, false);
  assert.equal(typeof result.queryTimingsMs.raw_gaps, 'number');
});

test('required raw gap read failure remains fail closed', async () => {
  const { result } = await replayReadHarness(true, true);
  assert.equal(result.ok, false);
  assert.equal(result.reason, 'H1_REPLAY_DB_QUERY_FAILED');
  assert.equal(result.market, undefined);
});

test('only the explicit dashboard projection changes the canonical SQL; default research remains raw',async()=>{
 const request={symbol:'NIFTY',tradeDate:'2026-10-23',fromTime:'09:15',toTime:'09:15',scope:'CORE'} as const;
 for(const projected of [false,true]){const sqls:string[]=[];const r=await runH1ReplayRead(request,async(sql:string)=>{sqls.push(sql);return [] as any;},projected);assert.equal(r.ok,true);const canonical=sqls.find(s=>s.includes("kind = 'H1_CANONICAL_MARKET_ARCHIVE'"))!;assert.equal(canonical.includes('jsonb_array_elements'),projected);assert.equal(canonical.includes('AS MATERIALIZED'),projected);if(!projected)assert(canonical.includes("payload->'market' AS market"));}
});

test("replay SQL shares two slots and drains queued reads after a failure", async () => {
  const started: string[] = [];
  const finish = new Map<string, (error?: Error) => void>();
  const read = limitH1ReplayReads(async (sql: string) => {
    started.push(sql);
    await new Promise<void>((resolve, reject) => {
      finish.set(sql, error => error ? reject(error) : resolve());
    });
    return [];
  });

  const jobs = Array.from({ length: 26 }, (_, i) => read(String(i), []));
  const failed = assert.rejects(jobs[0], /database busy/);
  await assert.rejects(read("overflow", []), /H1_REPLAY_READ_QUEUE_FULL/);
  assert.deepEqual(started, ["0", "1"]);
  finish.get("0")!(new Error("database busy"));
  await failed;
  assert.deepEqual(started, ["0", "1", "2"]);

  // Keeping query 1 active makes FIFO handoff and the two-query limit observable.
  for (let i = 2; i < jobs.length; i++) {
    assert.equal(started.length, i + 1);
    assert.equal(started[i], String(i));
    finish.get(String(i))!();
    await jobs[i];
  }
  finish.get("1")!();
  await jobs[1];
  const recovered = read("recovered", []);
  finish.get("recovered")!();
  assert.deepEqual(await recovered, []);
});

const request: H1ReplayRequest = {
  tradeDate: "2026-09-03", symbol: "NIFTY", fromTime: "09:35", toTime: "09:38", scope: "CORE",
};
const minute = "2026-09-03T04:05:00Z";
const datedRow = { symbol: request.symbol, minute_bucket: minute };
const expectedArchive = {
  market: [datedRow],
  options: [{ ...datedRow, ltp: 150, atm_offset: 0 }],
  chain: [{ ...datedRow, expiry: "2026-09-08" }],
};
const payload = {
  schemaVersion: "EOD_ARCHIVE_V2", tradingDate: request.tradeDate,
  marketSnapshots: [...expectedArchive.market, { ...datedRow, symbol: "SENSEX" }],
  optionSnapshots: [...expectedArchive.options, { ...datedRow, minute_bucket: "2026-09-03T04:09:00Z" }],
  chainStates: expectedArchive.chain,
};
type Query = NonNullable<Parameters<typeof createRecordedDashboardDriveSource>[0]>;

test("only a verified receipt can load Drive rows, and the cache is scoped to its checksum", async () => {
  let checkout = "a".repeat(64);
  let downloads = 0;
  const query = (async (sql: string, values: unknown[]) => {
    assert.match(sql, /status = 'DRIVE_VERIFIED'/);
    assert.deepEqual(values, [request.tradeDate, `EOD:${request.tradeDate}`]);
    return { rows: checkout ? [{ drive_file_id: "file-123", checksum_sha256: checkout }] : [] };
  }) as Query;
  const read = createRecordedDashboardDriveSource(query, async (id, sha) => {
    assert.equal(id, "file-123");
    assert.equal(sha, checkout);
    downloads++;
    return payload;
  });
  assert.deepEqual(await read(request), expectedArchive);
  assert.deepEqual(await read(request), expectedArchive);
  assert.equal(downloads, 1);
  checkout = "b".repeat(64);
  assert.deepEqual(await read(request), expectedArchive);
  assert.equal(downloads, 2);
  checkout = "";
  await assert.rejects(() => read(request), /DRIVE_EOD_RECEIPT_UNAVAILABLE/);
  assert.equal(downloads, 2);
});

test("a bad date fails closed and does not poison the next archive read", async () => {
  const query = (async () => ({ rows: [{ drive_file_id: "file-123", checksum_sha256: "a".repeat(64) }] })) as Query;
  let badDate = true;
  const read = createRecordedDashboardDriveSource(query, async () =>
    badDate ? { ...payload, tradingDate: "2026-09-02" } : payload,
  );
  await assert.rejects(() => read(request), /DRIVE_EOD_SCHEMA_OR_DATE_MISMATCH/);
  badDate = false;
  assert.deepEqual(await read(request), expectedArchive);
});

test("Drive rows use the existing typed replay projection, PG markers, provenance and CORE scope", async () => {
  const calls: Array<{ sql: string; values: unknown[] }> = [];
  const read = async <T extends Record<string, unknown>>(sql: string, values: unknown[]): Promise<T[]> => {
    calls.push({ sql, values });
    const result = sql.includes("SELECT minute_bucket, truth_verdict, created_at FROM markers")
      ? [{ minute_bucket: minute, truth_verdict: "TRUE", created_at: minute }]
      : [];
    return result as unknown as T[];
  };
  const result = await runH1ReplayRead(request, read, true, expectedArchive);
  assert.equal(result.ok, true);
  assert.match(calls[0].sql, /H1_TRUTH_MARKER/);
  assert.match(calls[4].sql, /H1_CANONICAL_MARKET_ARCHIVE/);
  assert.match(calls[1].sql, /jsonb_populate_recordset\(NULL::market_snapshot_1m, \$5::jsonb\)/);
  assert.match(calls[2].sql, /jsonb_populate_recordset\(NULL::chain_state_1m, \$5::jsonb\)/);
  assert.match(calls[3].sql, /jsonb_populate_recordset\(NULL::option_snapshot_1m, \$6::jsonb\)/);
  assert.match(calls[3].sql, /o\.atm_offset BETWEEN -7 AND 7/);
  assert.equal(JSON.parse(String(calls[1].values[1]))[0].truth_verdict, "TRUE");
  assert.deepEqual(calls.slice(1, 4).map(call => JSON.parse(String(call.values.at(-1)))),
    [expectedArchive.market, expectedArchive.chain, expectedArchive.options]);
  const gaps = calls.at(-1)!;
  assert.match(gaps.sql, /jsonb_populate_recordset\(NULL::chain_state_1m, \$7::jsonb\)/);
  assert.deepEqual(gaps.values.slice(-3).map(value => JSON.parse(String(value))),
    [expectedArchive.market, expectedArchive.options, expectedArchive.chain]);
});

import { createHash } from "node:crypto";
import { streamReplay } from "../eod-replay-stream.js";

test("streamed Drive replay handles split UTF8, nested values and adjacent windows", async () => {
  const value = { ...payload, candidates: [{x:['ଓଡ଼ିଆ', 'a,"}'] }], optionSnapshots: [
    {...expectedArchive.options[0], text:'ଓଡ଼ିଆ ]}, " \\', nested: {arr:[1,2]}},
    payload.optionSnapshots[1]
  ] };
  const buf=Buffer.from(JSON.stringify(value,null,2));
  async function* pieces() { for(const b of buf) yield Buffer.from([b]); }
  const digest=createHash("sha256").update(buf).digest("hex");
  const parsed=await streamReplay(pieces(),digest);
  assert.deepEqual(parsed.read(request),{...expectedArchive,options:[value.optionSnapshots[0]]});
  assert.deepEqual(parsed.read({...request,fromTime:"09:39",toTime:"09:40"}).options,[value.optionSnapshots[1]]);
  assert.throws(()=>parsed.read({...request,tradeDate:"2026-09-04"}),/SCHEMA_OR_DATE/);
  await assert.rejects(streamReplay(pieces(),"0".repeat(64)),/CHECKSUM_MISMATCH/);
});

test("streaming rejects malformed or absent row arrays before serving data", async () => {
  for(const raw of [JSON.stringify({...payload,optionSnapshots:null}),JSON.stringify({...payload,marketSnapshots:[null]}),JSON.stringify(payload).slice(0,-2)]) {
    async function* parts(){yield Buffer.from(raw);}
    await assert.rejects(streamReplay(parts(),createHash("sha256").update(raw).digest("hex")));
  }
});
