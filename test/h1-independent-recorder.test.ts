import test from 'node:test';
import assert from 'node:assert/strict';
import { createIndependentRecorder } from '../h1-independent-recorder.js';

const cutoff = Date.parse('2026-12-15T04:31:00Z');
const data = (symbol: string, started = cutoff - 29_000) =>
  ({ symbol, timestamp: new Date(started).toISOString() });

test('NIFTY and SENSEX publish while BANKNIFTY is still pending and publish only once', async () => {
  let resolveBank!: (market: ReturnType<typeof data>) => void;
  const bank = new Promise<ReturnType<typeof data>>(resolve => { resolveBank = resolve; });
  const published: string[] = [];
  const early = createIndependentRecorder(cutoff, async market => {
    published.push(market.symbol);
    return true;
  }, () => cutoff - 2_000);
  const all = Promise.all([
    Promise.resolve(data('NIFTY')),
    bank,
    Promise.resolve(data('SENSEX')),
  ].map(promise => promise.then(market => { early.observe(market); return market; })));
  await Promise.resolve();
  early.observe(data('NIFTY'));
  assert.deepEqual(await early.completed(), new Set(['NIFTY', 'SENSEX']));
  assert.deepEqual(published, ['NIFTY', 'SENSEX']);
  resolveBank(data('BANKNIFTY'));
  await all;
  assert.deepEqual(published, ['NIFTY', 'SENSEX']);
});

test('early path refuses old captures and falls back on failed or unwritten rows', async () => {
  let now = cutoff - 1_000;
  const tries: string[] = [];
  const early = createIndependentRecorder(cutoff, async market => {
    tries.push(market.symbol);
    if (market.symbol === 'NIFTY') throw Error('failed write');
    return false;
  }, () => now);
  early.observe(data('NIFTY', cutoff - 30_001));
  early.observe(data('SENSEX', cutoff));
  assert.deepEqual(await early.completed(), new Set());
  assert.deepEqual(tries, []);
  early.observe(data('NIFTY', cutoff - 30_000));
  early.observe(data('SENSEX'));
  assert.deepEqual(await early.completed(), new Set());
  assert.deepEqual(tries, ['NIFTY', 'SENSEX']);
  const late = createIndependentRecorder(cutoff, async market => {
    tries.push(market.symbol);
    return true;
  }, () => now);
  late.observe(data('SENSEX'));
  now = cutoff;
  assert.deepEqual(await late.completed(), new Set());
  assert.deepEqual(tries, ['NIFTY', 'SENSEX']);
});
