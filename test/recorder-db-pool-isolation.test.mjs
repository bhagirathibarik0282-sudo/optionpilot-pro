import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { transformSync } from 'esbuild';

const source = readFileSync(new URL('../db.ts', import.meta.url), 'utf8');
const adapter = readFileSync(new URL('../h1-recorder-adapter.ts', import.meta.url), 'utf8');

function fixture() {
  const pools = [];
  const logs = [];
  let unblock;
  let recorderError = false;
  class FakePool {
    constructor(options) {
      this.options = options;
      this.queries = [];
      this.waitingCount = 0;
      this.idleCount = 0;
      this.totalCount = options.max;
      pools.push(this);
    }
    on() { return this; }
    async query(sql, args) {
      this.queries.push({ sql, args });
      if (sql === 'SELECT held_research_query') {
        this.waitingCount = 1;
        return new Promise(resolve => { unblock = () => resolve({ rows: [] }); });
      }
      if (this.options.application_name === 'optionpilot-h1-recorder' && recorderError) {
        throw new Error('simulated recorder timeout');
      }
      return { rowCount: 1, rows: [] };
    }
  }
  const exports = {};
  const module = { exports };
  const js = transformSync(source, { loader: 'ts', format: 'cjs', target: 'node22' }).code;
  vm.runInNewContext(js, {
    module, exports,
    require: name => name === 'pg' ? { Pool: FakePool } : {},
    process: { env: { DATABASE_URL: 'postgresql://localhost/test' } },
    console: { error: (...args) => logs.push(args), log() {}, warn() {} }
  });
  return { db: module.exports, pools, logs, releaseResearch: () => unblock?.(),
    failRecorder: () => { recorderError = true; } };
}

const market = { symbol: 'NIFTY', minuteBucket: '2026-12-16T03:45:00Z', calculationVersion: 'H1_RUNTIME_BRIDGE_V1' };
const option = { ...market, expiry: '2026-12-22', strike: 26000, optionType: 'CE' };
const chain = { ...market, expiry: '2026-12-22' };

test('H1 spot, batch and chain writes use a separate bounded pool while research is waiting', async () => {
  const f = fixture();
  const pending = f.db.dbQuerySafe('SELECT held_research_query');
  try {
    assert.equal(f.pools.length, 1);
    assert.equal(f.pools[0].options.max, 5);
    assert.equal(f.pools[0].waitingCount, 1);
    await f.db.dbUpsertMarketSnapshot1m(market, true, true);
    const result = await f.db.dbUpsertOptionSnapshots1m([option], true);
    await f.db.dbUpsertChainState1m(chain, true);
    assert.equal(result.written, 1);
    assert.equal(result.failed, 0);
    assert.equal(f.pools.length, 2);
    assert.equal(f.pools[1].options.max, 2);
    assert.equal(f.pools[1].options.connectionTimeoutMillis, 5000);
    assert.equal(f.pools[1].options.application_name, 'optionpilot-h1-recorder');
    assert.equal(f.pools[0].queries.length, 1);
    assert.equal(f.pools[1].queries.length, 3);
    await f.db.dbUpsertMarketSnapshot1m(market);
    await f.db.dbUpsertOptionSnapshots1m([option]);
    await f.db.dbUpsertChainState1m(chain);
    assert.equal(f.pools[0].queries.length, 4);
    assert.equal(f.pools[1].queries.length, 3);
  } finally { f.releaseResearch(); await pending; }
});

test('recorder failure is reported and never falls back to the shared pool', async () => {
  const f = fixture();
  await f.db.dbQuerySafe('SELECT 1');
  f.failRecorder();
  await assert.rejects(f.db.dbUpsertMarketSnapshot1m(market, true, true), /simulated recorder timeout/);
  const result = await f.db.dbUpsertOptionSnapshots1m([option], true);
  assert.equal(result.written, 0);
  assert.equal(result.failed, 1);
  assert.equal(f.pools.length, 2);
  assert.equal(f.pools[0].queries.length, 1);
  assert.ok(f.logs.some(entry => entry[0] === '[DB] H1 market write diagnostic'));
  assert.ok(f.logs.some(entry => entry[0] === '[DB] option snapshot batch failed' && entry[1].poolRole === 'H1_RECORDER'));
});

test('actual H1 adapter explicitly selects the reserved pool for all three writes', () => {
  assert.ok(adapter.includes('dbUpsertMarketSnapshot1m(marketRow, request.requireWrite, true)'));
  assert.ok(adapter.includes('dbUpsertOptionSnapshots1m(optionRows, true)'));
  assert.ok(adapter.includes('dbUpsertChainState1m(chainRow, true)'));
});
