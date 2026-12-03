import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import vm from 'node:vm';
import test from 'node:test';
import {
  buildH1ReceiptClockShadow, captureH1OptionReceipt, captureH1SpotReceipt,
  classifyH1ReceiptClock, h1ReceiptClockPairAt, hasH1ReceiptClockPilot,
  linkH1ReceiptClockPilot, sealH1ReceiptClockPilot, startH1ReceiptClockPilot,
} from '../h1-receipt-clock-shadow.ts';
import { premiumRecordStatus } from '../h1-premium-record-quality.ts';

const start = "2026-12-03T06:32:32.083Z";
const ready = "2026-12-03T06:33:18.400Z";
const persisted = "2026-12-03T06:33:18.600Z";
const packet = "2026-12-03T06:32:48.000Z";
const receipt = "2026-12-03T06:32:49.300Z";
const tradeDate = "2026-12-03";
const expiry = "2026-12-08";
const proof = { receivedAt: receipt, packetAt: packet, lastTradeAt: packet };
const makeLeg = (side, attrs = {}) => ({ optionType: side, strike: 25550, expiryDate: expiry, lastPrice: 151, bid: 150, ask: 152, iv: 17, ...attrs });
const fixture = (opts = {}) => ({
  timestamp: start, snapshotId: 'nifty-fixture', symbol: 'NIFTY', atmStrike: 25550, spot: 25536.8, pdh: 25700, pdl: 25536.8, vix: 15.6,
  expiries: [{ expiry: 'Current Expiry', expiryDate: new Date(expiry), ceStrikes: [makeLeg('CE')], peStrikes: [makeLeg('PE')] }],
  ...opts,
});
function attach(m, {seal = true, evidence = proof, date = tradeDate, end = ready} = {}) {
  startH1ReceiptClockPilot(m, m.symbol, start, date);
  captureH1SpotReceipt(m, "2026-12-03T06:32:40.000Z", "2026-12-03T06:32:39.000Z");
  for (const side of ['CE', 'PE']) captureH1OptionReceipt(m, expiry, 25550, side, evidence);
  if (seal) sealH1ReceiptClockPilot(m, end);
}
const status = (e = proof, l = 'DIAGNOSTIC_FUTURE_SOURCE_TIME') => classifyH1ReceiptClock(start, ready, e, l);

test('corrects the archived early-anchor failure with simulated receipt, without changing the legacy gate', () => {
  assert.equal(premiumRecordStatus({ verdict: 'TRUE', quoteTimestamp: packet, now: new Date(start), expiry,
    legExpiry: expiry, strike: 25550, ltp: 151 }), 'DIAGNOSTIC_FUTURE_SOURCE_TIME');
  assert.deepEqual(status(), { status: 'SHADOW_TIMING_ELIGIBLE', usableAt: ready });
});
test('fails closed on missing, naive, impossible, wrong-date or stale clocks, partial truth', () => {
  for (const [attrs, expected] of [
    [{ packetAt: null }, 'DIAGNOSTIC_RECEIPT_EVIDENCE_MISSING'],
    [{ packetAt: packet.slice(0, -1) }, 'DIAGNOSTIC_RECEIPT_EVIDENCE_MISSING'],
    [{ receivedAt: '2026-12-03T06:32:32.000Z' }, 'DIAGNOSTIC_RECEIPT_ORDER'],
    [{ receivedAt: '2026-12-03T06:33:18.401Z' }, 'DIAGNOSTIC_RECEIPT_ORDER'],
    [{ lastTradeAt: '2026-12-02T06:32:48Z' }, 'DIAGNOSTIC_OTHER_SESSION'],
    [{ lastTradeAt: '2026-12-03T06:32:18.399Z' }, 'DIAGNOSTIC_STALE_PREMIUM'],
  ]) assert.equal(status({ ...proof, ...attrs }).status, expected);
  assert.equal(status(proof, 'DIAGNOSTIC_PARTIAL').status, 'DIAGNOSTIC_PARTIAL');
});
test('5-second skew is unchanged relative to actual batch receipt, with no future replay availability', () => {
  const boundary = '2026-12-03T06:33:20.000Z';
  const e = { ...proof, receivedAt: '2026-12-03T06:33:15.000Z', packetAt: boundary };
  assert.deepEqual(status(e), { status: 'SHADOW_TIMING_ELIGIBLE', usableAt: boundary });
  assert.equal(status({ ...e, packetAt: '2026-12-03T06:33:20.001Z' }).status, 'DIAGNOSTIC_FUTURE_SOURCE_TIME');
});
test('pilot only for NIFTY and the selected date; metadata does not leak into the API object', () => {
  const bad = fixture({ symbol: 'SENSEX' });
  attach(bad); assert.equal(hasH1ReceiptClockPilot(bad), false);
  const m = fixture();
  attach(m, { date: '2026-12-02' }); assert.equal(hasH1ReceiptClockPilot(m), false);
  attach(m); const copy = structuredClone(m);
  assert.equal(buildH1ReceiptClockShadow(copy, m, 'TRUE'), null);
  linkH1ReceiptClockPilot(m, copy);
  assert.equal(JSON.stringify(copy), JSON.stringify(m));
  const f = buildH1ReceiptClockShadow(copy, copy, 'TRUE');
  assert.equal(f.snapshotReadyAt, ready);
  assert.equal(f.minuteBucket, '2026-12-03T06:33:00.000Z');
  assert.equal(f.options.length, 2);
  sealH1ReceiptClockPilot(m, "2026-12-03T06:33:59.999Z");
  assert.equal(buildH1ReceiptClockShadow(copy, copy, 'TRUE').snapshotReadyAt, ready);
});
test('uses exact pair, enforces both real readiness and archive persistence, never a minute label', () => {
  const m = fixture(); attach(m);
  const f = buildH1ReceiptClockShadow(m, m, 'TRUE');
  assert.equal(h1ReceiptClockPairAt(f, persisted, '2026-12-03T06:32:59.999Z', expiry, 25550), null);
  assert.equal(h1ReceiptClockPairAt(f, persisted, '2026-12-03T06:33:18.599Z', expiry, 25550), null);
  assert.equal(h1ReceiptClockPairAt(f, 'bad', persisted, expiry, 25550), null);
  assert.equal(h1ReceiptClockPairAt(f, persisted, persisted, expiry, 25500), null);
  assert.equal(h1ReceiptClockPairAt(f, persisted, persisted, '2026-12-15', 25550), null);
  assert.equal(h1ReceiptClockPairAt(f, persisted, persisted, expiry, 25550)?.ce.bid, 150);
  assert.equal(h1ReceiptClockPairAt(f, persisted, '2026-12-03T06:34:00.000Z', expiry, 25550), null);
});
test('later receipt does not promote crossed books, wrong expiry or duplicate contract rows', () => {
  for (const [attrs, expected] of [[{ bid: 155 }, 'DIAGNOSTIC_INVALID_BOOK'], [{ expiryDate: '2026-12-15' }, 'DIAGNOSTIC_CONTRACT_IDENTITY']]) {
    const m = fixture(); attach(m); Object.assign(m.expiries[0].ceStrikes[0], attrs);
    assert.equal(buildH1ReceiptClockShadow(m, m, 'TRUE').options[0].status, expected);
  }
  const m = fixture(); attach(m); m.expiries[0].ceStrikes.push(makeLeg('CE'));
  assert.equal(buildH1ReceiptClockShadow(m, m, 'TRUE').options[0].status, 'DIAGNOSTIC_DUPLICATE_CONTRACT');
});
test('one-session capture does not write after market close or after midnight', () => {
  for (const end of ['2026-12-03T10:00:00Z', '2026-12-04T03:45:00Z']) {
    const m = fixture(); attach(m, {end});
    assert.equal(buildH1ReceiptClockShadow(m, m, 'TRUE'), null);
  }
});

const source = p => readFileSync(new URL('../' + p, import.meta.url), 'utf8');
const withStrippedTypes = s => stripTypeScriptTypes(s.replace(/^import[\s\S]*?;\n/gm,'').replace(/^export /gm,''));
test('real H1 bridge preserves normalized start-time path and writes separately only when piloted', async () => {
  const live = [], shadow = [];
  const c = vm.createContext({ console, buildH1ReceiptClockShadow,
    dbInsert: async () => {}, recordH1Snapshot: async input => live.push(input),
    dbSaveResearchMemoryOnce: async frame => shadow.push(frame), queueIntradayMemoryCycle: () => {},
    bindH1ForwardCandidateDecisions: () => ({ accepted: [], rejected: [] }),
  });
  vm.runInContext(withStrippedTypes(source('h1-runtime-bridge.ts')), c);
  const m = fixture(); const plain = structuredClone(m);
  await c.recordH1FromRuntimeSnapshot(plain,'TRUE'); assert.equal(shadow.length,0);
  attach(m); await c.recordH1FromRuntimeSnapshot(m,'TRUE'); assert.equal(shadow.length,1);
  assert.equal(live.length,2); assert.equal(live[1].now.toISOString(), start);
  assert.equal(live[0].calculationVersion,live[1].calculationVersion);
  assert.equal(shadow[0].snapshotReadyAt,ready);
});

test('actual Kite quote function stamps the successful response, also after a retry', async () => {
  const server = source('server.ts');
  const a = server.indexOf('async function fetchKiteQuote('), b = server.indexOf('async function fetchKiteQuoteBatched(', a);
  assert.ok(a >= 0 && b > a);
  const data = { test: { last_price: 150 } };
  let attempts = 0, bodyRead = false, receivedCount = 0;
  const c = vm.createContext({ URLSearchParams, console:{ log(){}, warn(){}, error(){} },
    KITE_API_BASE:'https://not-used.invalid', KITE_API_KEY:'fixture', AbortSignal, setTimeout:fn=>fn(),
    isKiteBrokerSessionRejected:()=>false,
    requestKiteQuote:async () => {
      if (++attempts===1) return { status:503, body: { cancel:async()=>{} } };
      return {status:200,ok:true,json:async()=>{bodyRead=true;return {status:'success',data};}};
    }
  });
  vm.runInContext(withStrippedTypes(server.slice(a,b)),c);
  const out = await c.fetchKiteQuote('fixture',['fixture'],2,at=>{
    assert.equal(bodyRead,true); assert.equal(Number.isFinite(Date.parse(at)),true); receivedCount++;
  });
  assert.equal(out,data); assert.equal(attempts,2); assert.equal(receivedCount,1);
});

test('EOD allows the pilot kind and preserves the archived record creation time', async () => {
  const c=vm.createContext({pg:{Pool:class{}},process:{env:{}},console});
  vm.runInContext(withStrippedTypes(source('eod-archive-job.ts')).split('if (import.meta.url')[0],c);
  await c.buildPayload({query:async (q,p)=>{
    assert.match(q,/jsonb_agg\(to_jsonb\(t\).*researchMemories/s);
    assert.ok(p[2].includes('H1_RECEIPT_CLOCK_SHADOW_V1')); return {rows:[]};
  }},tradeDate);
});

test('archive cutoff refuses a missing spot source and an asynchronous spot-option pair', () => {
  const m = fixture(); attach(m);
  const f = buildH1ReceiptClockShadow(m, m, 'TRUE');
  for (const at of [null, 'malformed', '2026-12-03T06:32:32.999Z']) {
    const damaged = structuredClone(f);
    damaged.spot.packetAt = at;
    assert.equal(h1ReceiptClockPairAt(damaged, persisted, persisted, expiry, 25550), null);
  }
});

test('diagnostic failure does not interrupt live recorder or selector evidence', async () => {
  const written = [];
  const c = vm.createContext({
    console: {warn() {}}, buildH1ReceiptClockShadow: () => { throw Error('pilot fault'); },
    dbInsert: async kind => written.push(kind), recordH1Snapshot: async () => written.push('LIVE'),
    dbSaveResearchMemoryOnce: async () => assert.fail('must not write a failed shadow frame'),
    queueIntradayMemoryCycle: () => {},
    bindH1ForwardCandidateDecisions: () => ({accepted:[{symbol:'NIFTY',decision:'SELECT',expiry,strike:25550,side:'CE'}],rejected:[]}),
  });
  vm.runInContext(withStrippedTypes(source('h1-runtime-bridge.ts')), c);
  const result = await c.recordH1FromRuntimeSnapshot(fixture(),'TRUE');
  assert.equal(result.attempted, 1);
  assert.ok(written.includes('LIVE'));
  assert.ok(written.includes('H1_EXECUTION_CANDIDATE_DECISION'));
});
