import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { stripTypeScriptTypes } from 'node:module';
import vm from 'node:vm';
import test from 'node:test';
import {
  buildH1ReceiptClockShadow, captureH1OptionReceipt, captureH1SpotReceipt,
  classifyH1ReceiptClock, h1ReceiptClockPairAt, hasH1ReceiptClockPilot,
  linkH1ReceiptClockPilot, masterV3ReceiptLegAt, sealH1ReceiptClockPilot, startH1ReceiptClockPilot,
} from '../h1-receipt-clock-shadow.ts';
import { premiumRecordStatus } from '../h1-premium-record-quality.ts';
import { auditMasterV3Receipts } from '../scripts/master-v3-receipt-audit.mjs';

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

function masterFixture(symbol, { depth = 65, pilotDate = tradeDate, optionExpiry = expiry } = {}) {
  const side = symbol === 'NIFTY' ? 'PE' : 'CE';
  const strike = symbol === 'NIFTY' ? 25550 : 84000;
  const lotSize = symbol === 'NIFTY' ? 65 : 20;
  const book = (bucket, date, bid = 150) => ({
    expiry: bucket, expiryDate: new Date(date),
    ceStrikes: [makeLeg('CE', { strike, expiryDate: date, bid })],
    peStrikes: [makeLeg('PE', { strike, expiryDate: date, bid })],
  });
  const m = fixture({ symbol, atmStrike: strike, spot: strike, expiries: [
    book('Current Expiry', tradeDate), book('Next Expiry', optionExpiry), book('Monthly', optionExpiry, 140),
  ] });
  startH1ReceiptClockPilot(m, symbol, start, undefined, pilotDate);
  captureH1SpotReceipt(m, "2026-12-03T06:32:40.000Z", "2026-12-03T06:32:39.000Z");
  captureH1OptionReceipt(m, optionExpiry, strike, side, { ...proof, lotSize, askQty: depth, bidQty: lotSize }, 'Next Expiry');
  captureH1OptionReceipt(m, optionExpiry, strike, side, { ...proof, lotSize, askQty: 0, bidQty: 0 }, 'Monthly');
  sealH1ReceiptClockPilot(m, ready);
  return { m, side, strike, lotSize };
}

test('Master V3 capture is date-gated per index and uses the exact eligible expiry and book', () => {
  for (const symbol of ['NIFTY', 'SENSEX']) {
    const { m, side, strike, lotSize } = masterFixture(symbol);
    assert.equal(buildH1ReceiptClockShadow(m, m, 'TRUE'), null);
    const f = buildH1ReceiptClockShadow(m, m, 'TRUE', true);
    assert.equal(f.version, 'MASTER_V3_RECEIPT_CLOCK_SHADOW_V1');
    assert.equal(f.memoryKey, symbol + '/2026-12-03T06:33:00.000Z');
    assert.equal(f.selectedExpiry, expiry);
    assert.equal(f.options.length, 1);
    assert.equal(f.options[0].side, side);
    assert.equal(masterV3ReceiptLegAt(f, ready, expiry, strike, side, 'BUY')?.price, 152);
    assert.equal(masterV3ReceiptLegAt(f, ready, expiry, strike, side, 'SELL')?.quantity, lotSize);
    assert.equal(masterV3ReceiptLegAt(f, "2026-12-03T06:33:18.399Z", expiry, strike, side, 'BUY'), null);
    assert.equal(masterV3ReceiptLegAt(f, ready, expiry, strike + 50, side, 'BUY'), null);
    assert.equal(masterV3ReceiptLegAt(f, ready, expiry, strike, side === 'CE' ? 'PE' : 'CE', 'BUY'), null);
  }
  for (const { m } of [masterFixture('BANKNIFTY'), masterFixture('NIFTY', { pilotDate: '2026-12-02' })]) {
    assert.equal(hasH1ReceiptClockPilot(m), false);
    assert.equal(buildH1ReceiptClockShadow(m, m, 'TRUE', true), null);
  }
});

test('Master V3 NIFTY PE accepts 3–7 calendar DTE only', () => {
  for (const [optionExpiry, eligible] of [
    ['2026-12-05', false],
    ['2026-12-06', true],
    ['2026-12-10', true],
    ['2026-12-11', false],
  ]) {
    const { m, side, strike } = masterFixture('NIFTY', { optionExpiry });
    const frame = buildH1ReceiptClockShadow(m, m, 'TRUE', true);
    assert.equal(frame.selectedExpiry, eligible ? optionExpiry : null);
    assert.equal(masterV3ReceiptLegAt(frame, ready, optionExpiry, strike, side, 'BUY')?.price, eligible ? 152 : undefined);
  }
});

test('Master V3 refuses insufficient entry depth, missing eligible expiry and unverified spot-option alignment', () => {
  const { m, side, strike } = masterFixture('SENSEX', { depth: 19 });
  const f = buildH1ReceiptClockShadow(m, m, 'TRUE', true);
  assert.equal(masterV3ReceiptLegAt(f, ready, expiry, strike, side, 'BUY'), null);
  assert.equal(masterV3ReceiptLegAt(f, ready, expiry, strike, side, 'SELL')?.price, 150);
  f.spot.packetAt = "2026-12-03T06:32:32.999Z";
  assert.equal(masterV3ReceiptLegAt(f, ready, expiry, strike, side, 'SELL'), null);
  m.expiries = m.expiries.slice(0, 1);
  assert.equal(buildH1ReceiptClockShadow(m, m, 'TRUE', true).selectedExpiry, null);
});

test('the Master V3 EOD audit uses recorder timing on both indices even when the row timestamp differs', () => {
  const researchMemories = ['NIFTY', 'SENSEX'].map(symbol => {
    const { m } = masterFixture(symbol);
    const payload = buildH1ReceiptClockShadow(m, m, 'TRUE', true);
    return { kind: payload.version, created_at: persisted, payload };
  });
  const archive = { tradingDate: tradeDate, researchMemories };
  assert.equal(auditMasterV3Receipts(archive).quoteEvidenceBothIndices, true);
  assert.equal(auditMasterV3Receipts({ ...archive, researchMemories: researchMemories.slice(0, 1) }).quoteEvidenceBothIndices, false);
  assert.equal(auditMasterV3Receipts({ ...archive, researchMemories: [...researchMemories, researchMemories[1]] }).byIndex.SENSEX.duplicateMinutes, 1);
  researchMemories[1].created_at = "2026-12-03T06:32:32.999Z";
  assert.equal(auditMasterV3Receipts(archive).quoteEvidenceBothIndices, true);
  researchMemories[1].payload.options[0].receivedAt = "2026-12-03T06:32:32.000Z";
  const result = auditMasterV3Receipts(archive);
  assert.equal(result.cutoff, "RECORDER_SNAPSHOT_READY_TIME");
  assert.equal(result.quoteEvidenceBothIndices, false);
  assert.equal(result.byIndex.SENSEX.usableAskMarks, 0);
});

test('Master V3 keeps a valid late-source quote unavailable until the source time', () => {
  const { m, side, strike } = masterFixture('SENSEX');
  const f = buildH1ReceiptClockShadow(m, m, 'TRUE', true);
  const leg = f.options[0];
  leg.packetAt = "2026-12-03T06:33:20.000Z";
  leg.lastTradeAt = "2026-12-03T06:33:19.000Z";
  leg.receivedAt = "2026-12-03T06:33:18.000Z";
  leg.usableAt = leg.packetAt;
  f.spot.packetAt = "2026-12-03T06:33:05.000Z";
  f.spot.receivedAt = "2026-12-03T06:33:06.000Z";
  assert.equal(masterV3ReceiptLegAt(f, ready, expiry, strike, side, 'BUY'), null);
  assert.equal(masterV3ReceiptLegAt(f, leg.packetAt, expiry, strike, side, 'BUY')?.price, 152);
});

test('NIFTY C3 captures its own same-day afternoon CE depth alongside NIFTY PE', () => {
  const from = "2026-12-04T07:30:00.000Z";
  const receivedAt = "2026-12-04T07:30:05.000Z";
  const packetAt = "2026-12-04T07:30:04.000Z";
  const readyAt = "2026-12-04T07:30:08.000Z";
  const session = "2026-12-04";
  const strike = 25550;
  const market = fixture();
  market.expiries[0].expiry = "Current Expiry";
  startH1ReceiptClockPilot(market, market.symbol, from, undefined, session, session);
  captureH1SpotReceipt(market, receivedAt, packetAt);
  for (const side of ["CE", "PE"]) {
    captureH1OptionReceipt(market, expiry, strike, side, {
      receivedAt, packetAt, lastTradeAt: packetAt, bidQty: 65, askQty: 65, lotSize: 65,
    }, "Current Expiry");
  }
  sealH1ReceiptClockPilot(market, readyAt);
  const ce = buildH1ReceiptClockShadow(market, market, "TRUE", "NIFTY_C3");
  const pe = buildH1ReceiptClockShadow(market, market, "TRUE", true);
  assert.equal(ce.variant, "CE_C3_PM_VWAP_CW50");
  assert.equal(ce.side, "CE");
  assert.equal(pe.side, "PE");
  assert.notEqual(ce.memoryKey, pe.memoryKey);
  assert.equal(masterV3ReceiptLegAt(ce, readyAt, expiry, strike, "CE", "BUY")?.quantity, 65);
  const audit = auditMasterV3Receipts({
    tradingDate: session,
    researchMemories: [pe, ce].map(payload => ({kind: payload.version, payload})),
  });
  assert.equal(audit.byIndex.NIFTY.frames, 1);
  assert.equal(audit.niftyC3.frames, 1);
  assert.equal(audit.strict30sNiftyC3Evidence, true);
  for (const [startedAt, date] of [[start, tradeDate], [from, tradeDate]]) {
    const other = fixture();
    startH1ReceiptClockPilot(other, other.symbol, startedAt, undefined, undefined, date);
    sealH1ReceiptClockPilot(other, startedAt);
    assert.equal(buildH1ReceiptClockShadow(other, other, "TRUE", "NIFTY_C3"), null);
  }
});

const source = p => readFileSync(new URL('../' + p, import.meta.url), 'utf8');
const withStrippedTypes = (s, options) => stripTypeScriptTypes(s.replace(/^import[\s\S]*?;\n/gm,'').replace(/^export /gm,''), options);
test('real H1 bridge preserves normalized start-time path and writes separately only when piloted', async () => {
  const live = [], shadow = [];
  const c = vm.createContext({ console, buildH1ReceiptClockShadow, hasH1ReceiptClockPilot,
    readDashboardMasterV3Depth: (symbol, cutoffAt, options) => ({symbol,cutoffAt,count:options.length}),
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
  assert.ok(!Object.hasOwn(shadow[0], 'websocketDepthAtReady'));
  await c.recordH1FromRuntimeSnapshot(['NIFTY','SENSEX'].map(s => masterFixture(s).m),'TRUE');
  assert.deepEqual(shadow.slice(1).map(frame => frame.websocketDepthAtReady?.count), [1,1]);
  assert.deepEqual(shadow.slice(1).map(frame => [frame.symbol, frame.version]), [
    ['NIFTY','MASTER_V3_RECEIPT_CLOCK_SHADOW_V1'], ['SENSEX','MASTER_V3_RECEIPT_CLOCK_SHADOW_V1'],
  ]);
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
    assert.ok(p[2].includes('H1_RECEIPT_CLOCK_SHADOW_V1'));
    assert.ok(p[2].includes('MASTER_V3_RECEIPT_CLOCK_SHADOW_V1')); return {rows:[]};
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
    console: {warn() {}}, hasH1ReceiptClockPilot: () => true,
    buildH1ReceiptClockShadow: () => { throw Error('pilot fault'); },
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


test('cached V3 Shadow book keeps exact identity, depth and actual cutoff', () => {
  const c = vm.createContext({ crypto: globalThis.crypto });
  for (const file of ['kite-immediate-token-registry.ts', 'h1-kite-exact-depth-adapter.ts', 'dashboard-live-feed.ts']) {
    vm.runInContext(withStrippedTypes(source(file), {mode:'transform'}), c);
  }
  const Store = vm.runInContext('DashboardLiveStore', c);
  const entries = [
    { token: 1, label: 'NIFTY 50', role: 'SPOT', symbol: 'NIFTY' },
    { token: 2, label: 'EXACT PE', role: 'OPTION', symbol: 'NIFTY', expiry, strike: 25550, side: 'PE', lotSize: 65 },
  ];
  const store = new Store({ entries, omittedExpiries: [], missing: [], date: tradeDate });
  const at = '2026-12-03T06:33:10.000Z';
  const cached = (qty = 65) => ({
    instrumentToken: 2, mode: 'full', isIndex: false, exchangeTimestamp: at,
    marketDepth: { buy: [{price: 150, quantity: qty}], sell: [{price: 152, quantity: 65}] },
  });
  store.ingest([{instrumentToken: 1, mode: 'full', isIndex: true, lastPrice: 25545, exchangeTimestamp: at}, cached()], at);
  const contract = { expiry, strike: 25550, side: 'PE' };
  const result = store.masterV3DepthAt('NIFTY', ready, [contract]);
  assert.equal(result.cutoffAt, ready);
  assert.equal(result.marks.length, 1);
  assert.equal(result.marks[0].instrumentToken, 2);
  assert.equal(result.marks[0].bidQty, 65);
  assert.equal(result.marks[0].askQty, 65);
  assert.equal(store.masterV3DepthAt('NIFTY', ready, [{...contract, side: 'CE'}]).marks.length, 0);
  assert.equal(store.masterV3DepthAt('NIFTY', '2026-12-03T06:33:40.001Z', [contract]), null);
  store.ingest([cached(64)], at);
  assert.equal(store.masterV3DepthAt('NIFTY', ready, [contract]).marks.length, 0);
  store.ingest([cached()], '2026-12-03T06:33:18.500Z');
  assert.equal(store.masterV3DepthAt('NIFTY', ready, [contract]).marks.length, 0);
});


test('EOD validates the archived exact websocket book independently of the REST marks', t => {
  const frames = ['NIFTY', 'SENSEX'].map(symbol => {
    const { m, side, strike, lotSize } = masterFixture(symbol);
    const frame = buildH1ReceiptClockShadow(m, m, 'TRUE', true);
    const at = '2026-12-03T06:33:12.000Z';
    frame.websocketDepthAtReady = {
      source: 'KITE_WEBSOCKET_FULL', cutoffAt: frame.snapshotReadyAt, requestedContracts: 1,
      spot: {price: strike, observedAt: at, receivedAt: at},
      marks: [{source: 'LIVE_RUNTIME_EXACT', instrumentToken: 2, symbol, expiryDate: expiry,
        strike, side, observedAt: at, receivedAt: at, bid: 150, ask: 152,
        lotQuantity: lotSize, bidQty: lotSize, askQty: lotSize}],
    };
    return frame;
  });
  const archive = {tradingDate: tradeDate, researchMemories: frames.map(payload => ({kind: payload.version, payload}))};
  const result = auditMasterV3Receipts(archive);
  assert.equal(result.websocketDepthEvidenceBothIndices, true);
  assert.equal(result.byIndex.NIFTY.websocketDepth.validMarks, 1);
  for (const tamper of [
    (cache, mark) => { mark.receivedAt = '2026-12-03T06:33:18.401Z'; },
    (cache, mark) => { mark.expiryDate = '2026-12-09'; },
    (cache, mark) => { mark.bidQty--; },
    (cache, mark) => { cache.marks.push({...mark}); },
    (cache, mark) => { cache.cutoffAt = '2026-12-03T06:33:18.399Z'; },
    (cache, mark) => { cache.spot.observedAt = '2026-12-03T06:32:45.000Z'; },
  ]) {
    const damaged = structuredClone(archive);
    const cache = damaged.researchMemories[0].payload.websocketDepthAtReady;
    tamper(cache, cache.marks[0]);
    assert.equal(auditMasterV3Receipts(damaged).websocketDepthEvidenceBothIndices, false);
  }

  const directory = mkdtempSync(join(tmpdir(), 'master-v3-depth-audit-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const archivePath = join(directory, 'eod.json');
  const sensex = archive.researchMemories[1];
  const run = (...options) => spawnSync(process.execPath, [
    ...process.execArgv, 'scripts/master-v3-receipt-audit.mjs', archivePath, ...options,
  ], { encoding: 'utf8' });

  writeFileSync(archivePath, JSON.stringify({ tradingDate: tradeDate, researchMemories: [sensex] }));
  const sensexOnly = run('--websocket-depth', '--index', 'SENSEX');
  assert.equal(sensexOnly.status, 0, sensexOnly.stderr);
  assert.deepEqual(JSON.parse(sensexOnly.stdout).websocketDepthCheck, { index: 'SENSEX', passed: true });
  assert.equal(run('--websocket-depth').status, 1);
  assert.equal(run('--websocket-depth', '--index', 'NIFTY').status, 1);
  assert.match(run('--index', 'SENSEX').stderr, /Usage:/);

  writeFileSync(archivePath, JSON.stringify({ tradingDate: tradeDate, researchMemories: [sensex, sensex] }));
  assert.equal(run('--websocket-depth', '--index', 'SENSEX').status, 1);
});
