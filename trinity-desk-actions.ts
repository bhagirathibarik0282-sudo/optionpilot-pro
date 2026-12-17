import pg from "pg";
let pool: pg.Pool | undefined;
const header = "OPTIONPILOT PRO | TRINITY-v2.3 DESK";
export async function deskAction(symbol: string, data: string, actor: number, messageId: number) {
  if (!process.env.DATABASE_URL) return "Desk storage unavailable.";
  pool ??= new pg.Pool({connectionString:process.env.DATABASE_URL,max:2,statement_timeout:3000,connectionTimeoutMillis:3000});
  const db = pool;
  const today = new Date(Date.now()+19800000).toISOString().slice(0,10);
  if (data==="desk") {
    const state = (await db.query("SELECT state FROM trinity_risk_state WHERE id=1")).rows[0]?.state;
    if(!state?.desk || state.day!==today) return header+"\nNo current desk snapshot.";
    const d=state.desk, h=d.health?.[symbol];
    const age=Math.floor(Date.now()/1000-d.checked);
    const lots=state.day_stop||state.week_stop||state.manual?0:state.daily<=-2500?1:2;
    const status=age>20?"STALE":h?.armed?"ARMED":"STANDBY";
    return [header,symbol+" • "+status+" • snapshot age "+age+"s",
      "VIX "+(d.vix??"UNKNOWN")+" • VWAP distance "+(h?.dist??"UNKNOWN")+"%",
      "Open model P&L ₹"+(d.open_pnl??"UNKNOWN")+" • Armor "+lots+"L (same direction cap 1L)",
      "Feed "+(d.uptime??"UNKNOWN")+" • Blocked "+(d.blocked??0)].join("\n");
  }
  const [,action,id]=data.split(":");
  if(["report","trades","blocked"].includes(action)&&/^\d{4}-\d\d-\d\d$/.test(id)){
    const rows=(await db.query("SELECT day::text AS day,payload FROM trinity_daily_journal WHERE day<=$1 ORDER BY day DESC LIMIT 20",[id])).rows;
    if(action==="report")return header+"\nModel P&L • "+rows.length+" sessions\n"+rows.map(r=>r.day+" ₹"+r.payload.net.toFixed(2)).join("\n");
    return header+"\n"+(rows[0]?.day===id?rows[0].payload[action]:"Journal unavailable");
  }
  if(!/^[a-f0-9]{24}$/.test(id)||!["logic","ZONE","LATE","MISSED"].includes(action))return "Unknown desk action.";
  const row=(await db.query(`SELECT e.payload FROM trinity_events e JOIN trinity_signal_locks l
    ON l.signal_key=e.payload->>'signal_key' AND l.symbol=$2 AND l.tg_message_id=$3
    WHERE e.kind='TG_PAPER' AND e.day=$1 AND e.payload->>'uid'=$4 AND l.status='SENT' LIMIT 1`,
    [today,symbol,messageId,id])).rows[0]?.payload;
  if(!row)return "Card expired or not verified.";
  if(action==="logic")return header+"\n"+row.logic;
  const status=action==="ZONE" && Date.now()/1000>=row.valid_until?"LATE":action;
  const saved=await db.query(`INSERT INTO trinity_manual_feedback(signal_key,day,status,actor)
    VALUES ($1,$2,$3,$4) ON CONFLICT(signal_key) DO NOTHING RETURNING status`,
    [row.signal_key,today,status,actor]);
  return saved.rowCount?"Manual status saved • "+status+" • No order sent":"Status already recorded.";
}
