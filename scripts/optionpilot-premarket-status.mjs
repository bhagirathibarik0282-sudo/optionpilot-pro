const MAX_EVIDENCE_AGE_MS = 120_000;
const IST_CLOCK = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Kolkata', hourCycle: 'h23', hour: '2-digit', minute: '2-digit',
});

async function readStatus(port, path, cookie, fetchStatus) {
  try {
    const response = await fetchStatus(`http://127.0.0.1:${port}${path}`, {
      headers: cookie ? { Cookie: cookie } : {},
      redirect: 'error',
      signal: AbortSignal.timeout(2000),
    });
    return response.ok ? await response.json() : null;
  } catch {
    return null;
  }
}

export async function premarketStatus({ runtime, clock, childPort, cookie, fetchStatus = fetch }) {
  const report = {
    status: 'BLOCKED',
    checkedAt: clock.toISOString(),
    timezone: 'Asia/Kolkata',
    strategyStartIst: '09:45',
    strategyWindowStarted: IST_CLOCK.format(clock) >= '09:45' && runtime.scheduled === true,
    checks: { railwayRuntime: 'UNKNOWN', kiteLogin: 'UNKNOWN', paperWorker: 'UNKNOWN' },
    blockers: [],
  };

  if (!runtime.shouldRun || !runtime.running || !runtime.ready || runtime.draining) {
    report.checks.railwayRuntime = 'BLOCKED';
    report.blockers.push(runtime.shouldRun ? 'RUNTIME_NOT_READY' : 'OUTSIDE_OPERATING_HOURS');
    return report;
  }
  report.checks.railwayRuntime = 'PASS';

  const [kite, worker] = await Promise.all([
    cookie ? readStatus(childPort, '/api/kite/status', cookie, fetchStatus) : null,
    readStatus(childPort, '/dashboard-live/bnf-shadow', null, fetchStatus),
  ]);

  if (kite?.connected === true) report.checks.kiteLogin = 'PASS';
  else if (!cookie || kite?.connected === false) {
    report.checks.kiteLogin = 'BLOCKED';
    report.blockers.push('KITE_LOGIN_REQUIRED');
  } else report.blockers.push('KITE_STATUS_UNVERIFIED');

  const workerAge = clock.getTime() - Date.parse(worker?.paper?.reportedAt ?? '');
  if (worker?.mode === 'SHADOW') {
    report.checks.paperWorker = 'BLOCKED';
    report.blockers.push('BANKNIFTY_WORKER_SHADOW_ONLY');
  } else if (worker?.mode !== 'PAPER') {
    report.blockers.push('PAPER_MODE_UNVERIFIED');
  } else if (worker.phase !== 'READY' || worker.workerRunning !== true || worker.feedConnected !== true ||
             !(workerAge >= 0 && workerAge <= MAX_EVIDENCE_AGE_MS)) {
    report.checks.paperWorker = 'BLOCKED';
    report.blockers.push('PAPER_WORKER_NOT_READY_OR_STALE');
  } else if (worker.paper.sessionVerified !== true || worker.lots !== 2 || worker.contractLotSize !== 30) {
    report.checks.paperWorker = 'BLOCKED';
    report.blockers.push('PAPER_SESSION_OR_TWO_LOT_SIZE_UNVERIFIED');
  } else report.checks.paperWorker = 'PASS';

  if (!report.blockers.length) report.status = 'READY';
  return report;
}
