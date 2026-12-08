import assert from 'node:assert/strict';
import { test } from 'node:test';
import { premarketStatus } from '../scripts/optionpilot-premarket-status.mjs';

const clock = new Date('2026-12-08T09:44:00+05:30');
const runtime = { shouldRun: true, scheduled: true, running: true, ready: true, draining: false };
const worker = {
  mode: 'PAPER', phase: 'READY', workerRunning: true, feedConnected: true, lots: 2, contractLotSize: 30,
  paper: { reportedAt: clock.toISOString(), sessionVerified: true },
};
function fixture({ kite = { connected: true, user: { email: 'private' } }, bnf = worker, ...extra } = {}) {
  const calls = [];
  const args = {
    clock, runtime, childPort: 8081, cookie: 'session=private',
    fetchStatus: async (url, options) => {
      calls.push([url, options.headers]);
      return Response.json(url.endsWith('/api/kite/status') ? kite : bnf);
    }, ...extra,
  };
  return { calls, run: () => premarketStatus(args) };
}

test('one pass reports PAPER readiness and keeps 09:45 separate', async () => {
  const { calls, run } = fixture();
  const result = await run();
  assert.equal(result.status, 'READY');
  assert.equal(result.strategyWindowStarted, false);
  assert.deepEqual(calls, [
    ['http://127.0.0.1:8081/api/kite/status', { Cookie: 'session=private' }],
    ['http://127.0.0.1:8081/dashboard-live/bnf-shadow', {}],
  ]);
  assert.doesNotMatch(JSON.stringify(result), /private/);
  const opened = fixture({ clock: new Date('2026-12-08T09:45:00+05:30') });
  assert.equal((await opened.run()).strategyWindowStarted, true);
});

test('existing Shadow telemetry cannot make PAPER ready', async () => {
  const { run } = fixture({ bnf: { ...worker, mode: 'SHADOW' } });
  assert.deepEqual((await run()).blockers, ['BANKNIFTY_WORKER_SHADOW_ONLY']);
});

test('missing login cookie skips the Kite call and reports the login step', async () => {
  const { run, calls } = fixture({ cookie: undefined });
  assert.deepEqual((await run()).blockers, ['KITE_LOGIN_REQUIRED']);
  assert.equal(calls.length, 1);
});

test('off-hours never probe child services', async () => {
  const { run, calls } = fixture({ runtime: { ...runtime, shouldRun: false } });
  assert.deepEqual((await run()).blockers, ['OUTSIDE_OPERATING_HOURS']);
  assert.deepEqual(calls, []);
});

test('failed upstream status and incomplete worker proof stay blocked', async () => {
  const unavailable = fixture({ fetchStatus: async () => { throw Error('private'); } });
  assert.deepEqual((await unavailable.run()).blockers, ['KITE_STATUS_UNVERIFIED', 'PAPER_MODE_UNVERIFIED']);
  for (const paper of [
    { ...worker.paper, reportedAt: '2026-12-08T09:00:00+05:30' },
    { ...worker.paper, reportedAt: '2026-12-08T09:45:00+05:30' },
  ]) {
    const { run } = fixture({ bnf: { ...worker, paper } });
    assert.deepEqual((await run()).blockers, ['PAPER_WORKER_NOT_READY_OR_STALE']);
  }
  const wrongQty = fixture({ bnf: { ...worker, contractLotSize: 15 } });
  assert.deepEqual((await wrongQty.run()).blockers, ['PAPER_SESSION_OR_TWO_LOT_SIZE_UNVERIFIED']);
});
