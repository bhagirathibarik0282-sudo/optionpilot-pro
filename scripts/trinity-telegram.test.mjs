import {deliver,routes} from './trinity-telegram.mjs';
import assert from 'node:assert/strict';
const env={TELEGRAM_BOT_TOKEN:'mock'}, seen=new Set(), received=[];
const db={query:async(sql,[key])=>{
  const duplicate=seen.has(key); seen.add(key); return {rowCount:+!duplicate};
}};
for (const [i,s] of ['NIFTY','BANKNIFTY','SENSEX'].entries()) env['TELEGRAM_CHAT_ID_'+s]=String(i+1);
for (const [symbol,id] of routes(env)){
  const e={symbol,date_ist:'day',event_key:'trinity:day:'+symbol+':test',text:'PAPER • '+symbol+' | TEST',expires:Date.now()/1000+60};
  for(let i=0;i<2;i++) await deliver(db,env,e,async(_,opt)=>{
    received.push(JSON.parse(opt.body).chat_id);
    return {status:200,json:async()=>({ok:true,result:{message_id:1,chat:{id}}})};
  });
  await deliver(db,env,{...e,event_key:e.event_key+'fail'},async()=>{throw Error('timeout')});
}
assert.deepEqual(received,['1','2','3']);
assert.throws(()=>routes({...env,TELEGRAM_CHAT_ID_NIFTY:'2'}));
