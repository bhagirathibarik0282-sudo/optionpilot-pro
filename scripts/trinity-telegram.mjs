// Only the supervisor has the existing per-index credentials.
const symbols = ['NIFTY', 'BANKNIFTY', 'SENSEX'];
export function routes(env) {
  const ids = symbols.map(s => env['TELEGRAM_CHAT_ID_' + s]?.trim());
  if (!env.TELEGRAM_BOT_TOKEN?.trim() || ids.some(id => !id) || new Set(ids).size !== 3)
    throw Error('Invalid Telegram routes');
  return new Map(symbols.map((s,i) => [s, ids[i]]));
}

export async function deliver(db, env, event, send = fetch) {
  const {event_key:key, symbol, text, silent, expires} = event;
  const chat = routes(env).get(symbol);
  if (!chat || !key.startsWith('trinity:'+event.date_ist+':'+symbol+':') ||
      !text.startsWith('PAPER • '+symbol+' | ') || !(expires >= Date.now()/1000)) return;
  // Reserve first. Unknown network outcomes stay reserved across restarts.
  const result = await db.query('INSERT INTO tg_sent_events(event_key,symbol) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING event_key',[key,symbol]);
  if (!result.rowCount) return;
  try {
    if (expires < Date.now()/1000) return;
    const response = await send('https://api.telegram.org/bot'+env.TELEGRAM_BOT_TOKEN.trim()+'/sendMessage',{
      method:'POST', redirect:'error', signal:AbortSignal.timeout(4000),
      headers:{'content-type':'application/json'},
      body:JSON.stringify({chat_id:chat,text,disable_notification:silent===true})
    });
    const body = await response.json();
    const dest = body.result?.chat;
    if (response.status!==200 || !body.ok || !dest || !body.result.message_id ||
        !(String(dest.id)===chat || (dest.username && '@'+dest.username===chat)))
      throw Error('Delivery unconfirmed');
    await db.query('UPDATE tg_sent_events SET sent_at=now() WHERE event_key=$1',[key]);
    console.info('[TRINITY_TG] confirmed',symbol,key.split(':')[3],response.status,body.result.message_id);
  } catch {
    console.warn('[TRINITY_TG] unconfirmed',symbol,key.split(':')[3]);
  }
}

export async function start(env) {
  routes(env);
  const {default:pg} = await import('pg');
  const db = new pg.Pool({connectionString:env.DATABASE_URL,max:2,connectionTimeoutMillis:3000,statement_timeout:3000});
  db.on('error',()=>console.warn('[TRINITY_TG] idle connection lost'));
  let ready=false, cursor='0', day='';
  async function poll() {
    let delay=2000;
    try {
      if (!ready) {
        await db.query('CREATE TABLE IF NOT EXISTS tg_sent_events(event_key TEXT PRIMARY KEY, symbol TEXT, sent_at TIMESTAMPTZ)');
        ready=true;
        console.info('[TRINITY_TG] relay ready');
      }
      const ist = new Date(Date.now()+19800000).toISOString();
      if (day!==ist.slice(0,10)) {day=ist.slice(0,10); cursor='0';}
      if (ist.slice(11,16)<'09:14' || ist.slice(11,16)>'15:31') delay=30000;
      const result=await db.query("SELECT id,payload FROM trinity_events WHERE day=$1 AND id>$2 AND kind='TG_PAPER' ORDER BY id LIMIT 100",[day,cursor]);
      for (const row of result.rows) {
        await deliver(db,env,row.payload);
        cursor=row.id;
      }
    } catch {
      delay=10000;
      console.warn('[TRINITY_TG] poll unavailable');
    } finally {
      setTimeout(poll,delay).unref();
    }
  }
  await poll();
}
