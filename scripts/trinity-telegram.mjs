// Only the supervisor has the existing per-index credentials.
const symbols = ['NIFTY', 'BANKNIFTY', 'SENSEX'];
export function routes(env) {
  const ids = symbols.map(s => env['TELEGRAM_CHAT_ID_' + s]?.trim());
  if (!env.TELEGRAM_BOT_TOKEN?.trim() || ids.some(id => !id) || new Set(ids).size !== 3)
    throw Error('Invalid Telegram routes');
  return new Map(symbols.map((s,i) => [s, ids[i]]));
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

export async function send_telegram_safe(env, event, chat, send=fetch, wait=sleep, message_id=null) {
  let attempts=0, error='EXPIRED';
  const remaining = () => event.expires*1000-Date.now();
  for (const backoff of [1000,2000,4000,null]) {
    if (remaining() <= 0) return {attempts,error:'EXPIRED'};
    attempts++;
    let retry=0;
    try {
      const response = await send('https://api.telegram.org/bot'+env.TELEGRAM_BOT_TOKEN.trim()+(message_id?'/editMessageText':'/sendMessage'),{
        method:'POST', redirect:'error', signal:AbortSignal.timeout(4000),
        headers:{'content-type':'application/json'},
        body:JSON.stringify({chat_id:chat,message_id,text:event.text,reply_markup:event.reply_markup,disable_notification:event.silent===true})
      });
      error='HTTP_'+response.status;
      if (response.status===429) retry=Number(response.headers?.get('retry-after')) || 0;
      const body=await response.json();
      if (response.status===429 || body.error_code===429)
        retry=Math.max(retry, Number(body.parameters?.retry_after)||0);
      if (message_id && response.status===400 && /message is not modified/i.test(body.description ?? ''))
        return {attempts,id:message_id};
      if (response.status===200 && body.ok && body.result?.message_id) {
        const dest=body.result.chat;
        if (!dest || !(String(dest.id)===chat || (dest.username && '@'+dest.username===chat)))
          return {attempts,error:'DESTINATION_MISMATCH'};
        return {attempts,id:body.result.message_id};
      }
    } catch {
      error='UNCONFIRMED';
    }
    if (!backoff) break;
    const delay=Math.max(backoff,1000*retry);
    if (delay>=remaining()) return {attempts,error:'EXPIRED'};
    await wait(delay);
  }
  return {attempts,error};
}

async function trade(db,env,event,chat,send,wait) {
  const key=event.signal_key;
  // The existing supervisor may overlap during rollout. Reserve its key too.
  const claim=await db.query(`
    WITH reserved AS (
      INSERT INTO tg_sent_events(event_key,symbol) VALUES($1,$2)
      ON CONFLICT DO NOTHING RETURNING event_key
    )
    INSERT INTO trinity_signal_locks(signal_key,symbol,engine,status,created_at)
      SELECT $3,$2,$4,'PENDING',now() FROM reserved
      ON CONFLICT (signal_key) DO NOTHING RETURNING signal_key`,
    [event.event_key,event.symbol,key,event.contract.engine]);
  if (!claim.rowCount) return;
  const result=await send_telegram_safe(env,event,chat,send,wait);
  if (result.id) {
    await db.query(`WITH sent AS (
      UPDATE trinity_signal_locks SET status='SENT',tg_message_id=$2,last_rendered_text=$4
      WHERE signal_key=$1 RETURNING signal_key
    ) UPDATE tg_sent_events SET sent_at=now() WHERE event_key=$3 AND EXISTS (SELECT FROM sent)`,
      [key,result.id,event.event_key,event.text]);
  } else {
    await db.query(`WITH failed AS (
      UPDATE trinity_signal_locks SET status='FAILED' WHERE signal_key=$1 RETURNING signal_key
    ) INSERT INTO telegram_failed_queue(chat_id,payload_json,attempt_count,last_error,next_retry_at,created_at)
      SELECT $2,$3::jsonb,$4,$5,'infinity'::timestamptz,now() FROM failed`,
      [key,chat,JSON.stringify(event),result.attempts,result.error]);
    console.warn('[TRINITY_TG] trade failed',event.symbol,result.error);
  }
}

export async function deliver(db, env, event, send = fetch, wait = sleep) {
  const {event_key:key, symbol, text, silent, expires} = event;
  const chat = routes(env).get(symbol);
  if (!chat || !key.startsWith('trinity:'+event.date_ist+':'+symbol+':') ||
      !text.startsWith('OPTIONPILOT PRO | TRINITY-v2.3 DESK\n'+symbol+' • ') || /paper|demo|simulated/i.test(text) || !(expires >= Date.now()/1000)) return;
  if (event.edit_key) {
    const target=await db.query("SELECT tg_message_id,last_rendered_text FROM trinity_signal_locks WHERE signal_key=$1 AND symbol=$2 AND status='SENT'",[event.edit_key,symbol]);
    const message_id=target.rows[0]?.tg_message_id;
    if (message_id) {
      if (target.rows[0].last_rendered_text === text) return;
      const result=await send_telegram_safe(env,event,chat,send,wait,message_id);
      if(result.id) {
        // Record only a confirmed edit or Telegram's already-identical reply.
        await db.query(`UPDATE trinity_signal_locks SET last_rendered_text=$1
          WHERE signal_key=$2 AND tg_message_id=$3 AND status='SENT'`,[text,event.edit_key,message_id]);
        return;
      }
      console.warn('[TRINITY_TG] edit failed',symbol,result.error);
    }
    if (!event.final) return;
    // Missing original or uneditable card: still deliver the closing alert once.
  }
  if (event.signal_key && event.contract?.engine) return trade(db,env,event,chat,send,wait);
  // Reserve first. Unknown network outcomes stay reserved across restarts.
  const result = await db.query('INSERT INTO tg_sent_events(event_key,symbol) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING event_key',[key,symbol]);
  if (!result.rowCount) return;
  try {
    if (expires < Date.now()/1000) return;
    const response = await send('https://api.telegram.org/bot'+env.TELEGRAM_BOT_TOKEN.trim()+'/sendMessage',{
      method:'POST', redirect:'error', signal:AbortSignal.timeout(4000),
      headers:{'content-type':'application/json'},
      body:JSON.stringify({chat_id:chat,text,reply_markup:event.reply_markup,disable_notification:silent===true})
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
      if (ist.slice(11,16)<'08:48' || ist.slice(11,16)>'16:02') delay=30000;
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

