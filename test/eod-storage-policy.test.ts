import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {driveFirst,verifiedNewCopy} from '../eod-storage-policy.js';
const day='2026-12-17', now=day+'T11:30:00Z';
test('opt in only for the current IST date, never backfills',()=>{
 assert.equal(driveFirst(undefined,day,now,false),false);
 assert.equal(driveFirst('true',day,now,true),false);
 assert.equal(driveFirst('true',day,day+'T19:00:00Z',false),false);
 assert.equal(driveFirst('true',day,now,false),true);
});
test('skip duplicate only for exact size and digest on a complete V2 payload',async()=>{
 const payload={schemaVersion:'EOD_ARCHIVE_V2',tradingDate:day,marketSnapshots:[{}],optionSnapshots:[{}],chainStates:[{}]};
 const json=JSON.stringify(payload);
 const file={fileId:'abc',checksumSha256:createHash('sha256').update(json).digest('hex'),size:Buffer.byteLength(json),checksumMd5:'',name:'',reusedExisting:false};
 assert.equal(await verifiedNewCopy(day,payload,json,async()=>file),file);
 assert.equal(await verifiedNewCopy(day,{...payload,marketSnapshots:[]},json,async()=>file),null);
 await assert.rejects(verifiedNewCopy(day,payload,json,async()=>({...file,checksumSha256:'wrong'})));
 await assert.rejects(verifiedNewCopy(day,payload,json,async()=>{throw Error('offline')}));
});
