import http from 'node:http';
import { createSchemaContractDebugApp } from '../schema-contract-debug-http.ts';
import { spawn } from 'node:child_process';
import { timingSafeEqual } from 'node:crypto';
import { createRuntimeControlPanel } from './runtime-control-panel.mjs';
import { premarketStatus } from './optionpilot-premarket-status.mjs';
import { readFileSync, writeFileSync, renameSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { operatingStatus, maintenanceExpiry } from '../runtime-operating-window.ts';

export function createSupervisor({
  now = () => new Date(),
  env = process.env,
  port = Number(env.PORT || 8080),
  childPort = Number(env.OPTIONPILOT_CHILD_PORT || (port === 8081 ? 8082 : 8081)),
  stateDir = env.RAILWAY_VOLUME_MOUNT_PATH || '/app/data',
  runtimeEntry = 'scripts/optionpilot-runtime-child.mjs',
  cadenceMs = 5_000,
  probeMs = 2_000,
  recordedHandler,
} = {}) {
if (port === childPort) throw new Error('SUPERVISOR_PORT_COLLISION');
const statePath = join(stateDir, 'runtime-maintenance-window.json');
const schemaDebugApp = createSchemaContractDebugApp(env);
let overrideUntil = 0;
try { overrideUntil = maintenanceExpiry(JSON.parse(readFileSync(statePath, 'utf8')).until, now()); } catch {}
let child = null, draining = false, ready = false, retryAt = 0, stopping = false, requests = 0;
const peers = new Set();
const streams = new Set();
// Import the SELECT-only archive viewer on demand. The market runtime remains stopped.
let archiveHandler = recordedHandler;
let replayArchiver;
function archiveReplaySidecars(){
  if(env.BNF_SHADOW_REPLAY_CAPTURE_ENABLED!=='true')return;
  replayArchiver ||= import('../bnf-replay-archive.ts').then(module=>module.createBnfReplayArchiver({root:join(stateDir,'bnf-shadow-replay')}));
  void replayArchiver.then(run=>run()).then(result=>{
    if(result.status==='DRIVE_VERIFIED'||result.status==='REPLAY_ARCHIVE_FAILED')console.log('[BNF_REPLAY_ARCHIVE] '+JSON.stringify(result));
  }).catch(()=>console.warn('[BNF_REPLAY_ARCHIVE] UNAVAILABLE'));
}
async function recorded(request, response) {
  const path = new URL(request.url || '/', 'http://localhost').pathname;
  if (!(path === '/banknifty-shadow' || path === '/recorded-dashboard' || path.startsWith('/api/research/recorded-dashboard/') ||
      (!status().shouldRun && (path === '/' || path === '/api/research/business-dashboard/view' ||
        ['/api/research/rag-event-evidence','/api/research/rag-event-evidence/view','/api/research/rag-same-dte-history','/api/research/h1-theory-dates','/api/research/h1-replay','/api/research/dashboard-watch/oi-history','/api/research/background-quotes/history','/api/research/intraday-memory','/api/research/fii-dii/production-readiness'].includes(path))))) return false;
  archiveHandler ||= import('../recorded-dashboard-http.ts').then(module => module.createRecordedDashboardHandler());
  try { return await (await archiveHandler)(request, response, status()); }
  catch { reply(response, 503, { error: 'RECORDED_VIEW_UNAVAILABLE' }); return true; }
}
function status() {
  return { ...operatingStatus(now(), overrideUntil), running: Boolean(child), ready, draining,
    hoursIST: '08:45–16:15', timezone: 'Asia/Kolkata', supervisor: true,
    maintenanceUntil: overrideUntil > now().getTime() ? new Date(overrideUntil).toISOString() : null };
}
function reply(response, code, body) {
  response.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
  response.end(JSON.stringify(body));
}
function authorized(request) {
  const secret = env.RESEARCH_ADMIN_TOKEN;
  const input = request.headers.authorization || '';
  if (!secret) return false;
  const expected = Buffer.from(`Bearer ${secret}`), actual = Buffer.from(input);
  return expected.length === actual.length && timingSafeEqual(expected, actual);
}
async function reconcile() {
  if (stopping) return;
  archiveReplaySidecars();
  const wanted = status().shouldRun;
  if (!wanted) {
    for (const response of streams) response.end();
    for (const socket of peers) socket.destroy();
  }
  if (wanted && !child && now().getTime() >= retryAt) {
    ready = false; draining = false;
    child = spawn(process.execPath, ['--import', 'tsx', runtimeEntry], {
      env: { ...env, PORT: String(childPort) }, stdio: ['ignore', 'inherit', 'inherit', 'ipc'],
    });
    const started = child;
    child.on('error', error => console.error('[RUNTIME_SPAWN]', error.message));
    child.on('exit', code => {
      if (child !== started) return;
      child = null; ready = false; draining = false; retryAt = now().getTime() + 15_000;
      console.log(`[RUNTIME_EXIT] code=${code}`);
    });
    console.log('[RUNTIME_START] scheduled or authorized maintenance window');
  }
  if (!wanted && child && !draining && requests === 0) {
    draining = true; ready = false;
    for (const socket of peers) socket.destroy();
    child.send({ type: 'DRAIN' });
    console.log('[RUNTIME_STOP] graceful drain requested');
  }
}
async function setManualWindow(minutes) {
  const until = minutes ? new Date(now().getTime() + minutes * 60_000).toISOString() : null;
  try {
    mkdirSync(stateDir, { recursive: true });
    writeFileSync(`${statePath}.tmp`, JSON.stringify({ until }), { mode: 0o600 });
    renameSync(`${statePath}.tmp`, statePath);
  } catch {
    return { ok: false, error: 'RUNTIME_WINDOW_SAVE_FAILED', ...status() };
  }
  overrideUntil = until ? Date.parse(until) : 0;
  await reconcile();
  return { ok: true, until, ...status() };
}
const controlPanel = createRuntimeControlPanel({
  env, now, status, start: minutes => setManualWindow(minutes), stop: () => setManualWindow(0),
});
// Public OAuth information is static and independent of the market runtime.
const journalPages = new Map([
  ['/journal', ['A market journal for private research', [
    ['What the journal does', 'OptionPilot Pro Journal helps its operator review Indian index market observations and simulated trades after the session. It keeps a dated record for replay and comparison.'],
    ['Why connect Google Drive?', 'The operator can connect a Google account to save journals, end-of-day archives and encrypted weekly database backups. The app reads back files to check uploads. The connected email helps the operator identify the account.'],
    ['Who can use it?', 'The journal is for the operator’s own research. This public site provides information only. It does not provide access to the journal, trading records or backups.']
  ]]],
  ['/journal/privacy', ['Privacy policy', [
    ['Google account data', 'With your consent, OptionPilot Pro Journal reads your Google account email to show which account is connected. The drive.file permission covers files the app creates or that you explicitly make available to it. The app uses file IDs, names, folder references, sizes, checksums and file contents to save, locate and check journals and backups.'],
    ['Storage and access', 'The app runs on Railway and uses PostgreSQL. It stores connection details including the account email and encrypted refresh credentials so scheduled jobs can run while you are away. Google Drive holds the exported files. The operator and hosting providers process data for these functions. Drive sharing settings determine who else can access exported files.'],
    ['Limits on use', 'Google user data is used for account identification, archiving and recovery. It is not sold, used for advertising or used to train general AI models. Use and transfer of Google API data follow the <a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services User Data Policy</a>, including Limited Use requirements.'],
    ['Retention and deletion', 'Connection records and archives can persist until removed. To stop future access, revoke OptionPilot in <a href="https://myaccount.google.com/connections">Google Account connections</a>. Revocation does not delete stored copies. Remove unwanted exports in Drive and empty the bin when ready. For server-side deletion, contact the operator using the support email shown on the Google consent screen. Backup copies may remain until replaced or deleted.']
  ]]],
  ['/journal/terms', ['Terms of use', [
    ['Access', 'Use the journal only with accounts and files you are authorised to manage. Keep credentials private and review sharing permissions for your backup folder.'],
    ['Research use', 'Journal entries and paper trades are for personal research. Simulated results can differ from real executions. The journal provides no investment advice or guarantee of returns.'],
    ['Availability and backups', 'Market feeds, hosting and Drive access can be interrupted. Verify exports and maintain an independent backup before removing original records.'],
    ['Ending access', 'You can stop using the journal and revoke its Google access at any time. See the privacy policy for file removal and support.']
  ]]]
]);
function serveJournalInfo(req, res) {
  const path = req.url?.split('?', 1)[0];
  const page = journalPages.get(path);
  if (!page) return false;
  if (!['GET', 'HEAD'].includes(req.method)) {
    res.writeHead(405, { Allow: 'GET, HEAD' });
    res.end();
    return true;
  }
  const [title, sections] = page;
  const html = `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${title} | OptionPilot Pro Journal</title>
<style>body{margin:auto;max-width:44rem;padding:5vw 6vw 3rem;background:#f7f9f6;color:#152c36;font:1.05rem/1.65 system-ui}header{font-weight:750}nav{display:flex;gap:1.2rem;flex-wrap:wrap;border-bottom:1px solid #b9cec9;padding:1rem 0}a{color:#006459;text-underline-offset:.22em}h1{font:600 clamp(2.1rem,6vw,3.4rem)/1.09 Georgia;letter-spacing:-.03em}h2{font-size:1.15rem;margin:1.8rem 0 .25rem}p{margin:0}footer{margin-top:3rem;color:#50646a;font-size:.9rem}</style>
<header>OptionPilot Pro Journal</header><nav><a href="/journal">Home</a><a href="/journal/privacy">Privacy policy</a><a href="/journal/terms">Terms of use</a></nav>
<main><h1>${title}</h1>${sections.map(([heading, body]) => `<section><h2>${heading}</h2><p>${body}</p></section>`).join('')}</main><footer>Updated 20 December 2026</footer></html>`;
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'", 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff' });
  res.end(req.method === 'HEAD' ? undefined : html);
  return true;
}

const server = http.createServer(async (request, response) => {
  if (serveJournalInfo(request, response)) return;
  // Always available, even when market runtime is stopped; strictly read-only and admin-protected.
  if (new URL(request.url || '/', 'http://localhost').pathname === '/api/debug/schema-contract') {
    if (request.method !== 'GET') return reply(response, 405, { error: 'METHOD_NOT_ALLOWED' });
    try {
      const headers = new Headers();
      if (request.headers.authorization) headers.set('Authorization', request.headers.authorization);
      const url = new URL(request.url || '/', 'http://localhost');
      const result = await schemaDebugApp.request(url.toString(), { method: 'GET', headers });
      response.writeHead(result.status, Object.fromEntries(result.headers.entries()));
      response.end(await result.text());
    } catch {
      reply(response, 503, { error: 'SCHEMA_DEBUG_UNAVAILABLE' });
    }
    return;
  }
  if (await controlPanel(request, response)) return;
  const path = new URL(request.url || '/', 'http://localhost').pathname;
  if (path === '/research/p20-dispersion' || path === '/research/p20-dispersion/') {
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      response.setHeader('Allow', 'GET, HEAD');
      return reply(response, 405, { error: 'METHOD_NOT_ALLOWED' });
    }
    try {
      const html = readFileSync(new URL('../p20-dispersion-audit.html', import.meta.url), 'utf8');
      response.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
      });
      response.end(request.method === 'HEAD' ? undefined : html);
    } catch { reply(response, 503, { error: 'P20_AUDIT_UNAVAILABLE' }); }
    return;
  }
  // Isolated v5 display-only page. No archive data embedded, no runtime activation.
  if (path === '/quant-v5' || path === '/quant-v5/') {
    if (request.method !== 'GET' && request.method !== 'HEAD') return reply(response, 405, { error: 'METHOD_NOT_ALLOWED' });
    try {
      const html = readFileSync(new URL('../dashboard-v5-preview.html', import.meta.url), 'utf8');
      response.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
      });
      response.end(request.method === 'HEAD' ? undefined : html);
    } catch { reply(response, 503, { error: 'V5_PREVIEW_UNAVAILABLE' }); }
    return;
  }
  if (path === '/ops/runtime-status') return reply(response, 200, status());
  if (path === '/ops/premarket-status') {
    if (request.method !== 'GET') {
      response.setHeader('Allow', 'GET');
      return reply(response, 405, { error: 'METHOD_NOT_ALLOWED' });
    }
    const runtime = status();
    const report = await premarketStatus({ runtime, clock: now(), childPort, cookie: request.headers.cookie });
    return reply(response, 200, report);
  }
  if (path === '/ops/runtime-window') {
    if (request.method !== 'POST') return reply(response, 405, { error: 'POST_REQUIRED' });
    if (!authorized(request)) return reply(response, 401, { error: 'UNAUTHORIZED' });
    try {
      let raw = '';
      for await (const chunk of request) { raw += chunk; if (raw.length > 1024) throw new Error('BODY_TOO_LARGE'); }
      const { minutes } = JSON.parse(raw);
      if (!Number.isInteger(minutes) || minutes < 1 || minutes > 60) return reply(response, 400, { error: 'MINUTES_MUST_BE_1_TO_60' });
      const result = await setManualWindow(minutes);
      return reply(response, result.ok ? 200 : 503, result);
    } catch { return reply(response, 400, { error: 'INVALID_REQUEST_OR_STATE_WRITE_FAILED' }); }
  }
  if (path === '/health' && (!status().shouldRun || !ready)) {
    return reply(response, status().shouldRun ? 503 : 200, { ok: !status().shouldRun, mode: 'SUPERVISOR', ...status() });
  }
  if (await recorded(request, response)) return;
  if (!status().shouldRun || !child || !ready || draining) {
    response.setHeader('Retry-After', '15');
    return reply(response, 503, { error: status().shouldRun ? 'RUNTIME_STARTING' : 'OUTSIDE_OPERATING_HOURS', ...status() });
  }
  requests++;
  let finished = false;
  const finish = () => { if (!finished) { finished = true; requests--; } };
  response.once('close', finish);
  response.once('finish', finish);
  const upstream = http.request({ hostname: '127.0.0.1', port: childPort, path: request.url,
    method: request.method, headers: request.headers }, result => {
    if (String(result.headers['content-type']).startsWith('text/event-stream')) {
      streams.add(response); response.once('close', () => streams.delete(response));
    }
    response.writeHead(result.statusCode || 502, result.headers);
    result.pipe(response);
  });
  upstream.on('error', () => { if (!response.headersSent) reply(response, 502, { error: 'RUNTIME_UNAVAILABLE' }); else response.destroy(); });
  request.once('aborted', () => upstream.destroy());
  response.once('close', () => upstream.destroy());
  request.pipe(upstream);
});
server.on('upgrade', (request, socket, head) => {
  if (!ready || draining || !status().shouldRun) { socket.end('HTTP/1.1 503 Service Unavailable\r\n\r\n'); return; }
  const upstream = http.request({ hostname: '127.0.0.1', port: childPort, path: request.url, headers: request.headers });
  upstream.on('upgrade', (response, target, data) => {
    peers.add(socket); socket.once('close', () => { peers.delete(socket); target.destroy(); });
    target.once('close', () => socket.destroy());
    socket.write(`HTTP/1.1 101 Switching Protocols\r\n${Object.entries(response.headers).map(([key, value]) => `${key}: ${value}`).join('\r\n')}\r\n\r\n`);
    if (head.length) target.write(head); if (data.length) socket.write(data);
    socket.pipe(target).pipe(socket); target.on('error', () => socket.destroy());
  });
  upstream.on('response', response => { response.resume(); socket.end('HTTP/1.1 502 Bad Gateway\r\n\r\n'); });
  upstream.on('error', () => socket.destroy()); upstream.end();
});
server.listen(port, () => { console.log(`[SUPERVISOR] listening port=${port}`); void reconcile(); });
const clockTimer = setInterval(() => { void reconcile(); }, cadenceMs);
const probeTimer = setInterval(() => {
  if (!child || draining) return;
  const request = http.get({ hostname: '127.0.0.1', port: childPort, path: '/health', timeout: 2_000 }, response => {
    ready = response.statusCode === 200; response.resume();
  });
  request.on('timeout', () => request.destroy()); request.on('error', () => { ready = false; });
}, probeMs);
async function close() {
  stopping = true; ready = false;
  clearInterval(clockTimer); clearInterval(probeTimer);
  for (const response of streams) response.end();
  for (const socket of peers) socket.destroy();
  const closed = new Promise(resolve => server.close(resolve));
  if (child) {
    const ended = new Promise(resolve => child.once('exit', resolve));
    if (child.connected) child.send({ type: 'DRAIN' });
    await ended;
  }
  await closed;
}
return { server, status, reconcile, close };
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const supervisor = createSupervisor();
  if (process.env.DATABASE_URL) void import("./trinity-telegram.mjs")
    .then(m => m.start(process.env)).catch(() => console.warn("[TRINITY_TG] relay unavailable"));
  // One-shot, read-only schema inspection; dashboard startup never awaits it.
  console.log('[SCHEMA_DUMP] STARTUP_HOOK_ACTIVE');
  if (process.env.DATABASE_URL?.trim()) {
    const schemaDump = spawn(process.execPath, ['--import', 'tsx', 'scripts/dump_schema.ts'], {
      env: { DATABASE_URL: process.env.DATABASE_URL, PATH: process.env.PATH },
      stdio: ['ignore', 'inherit', 'inherit'],
    });
    schemaDump.on('error', () => console.error('[SCHEMA_DUMP] LAUNCH_FAILED'));
    schemaDump.on('exit', code => {
      if (code !== 0) console.warn('[SCHEMA_DUMP] EXIT_CODE_' + String(code));
    });
  } else {
    console.warn('[SCHEMA_DUMP] DATABASE_URL_MISSING');
  }
  process.on('SIGTERM', () => { void supervisor.close().then(() => process.exit(0)); });
}
