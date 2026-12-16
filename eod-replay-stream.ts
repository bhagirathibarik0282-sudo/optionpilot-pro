import { createHash } from 'node:crypto';
import { deflateRawSync, inflateRawSync } from 'node:zlib';
import type { H1ReplayArchiveRows, H1ReplayRequest } from './h1-replay-http.js';

const MiB = 1024 * 1024;
export const archiveLimit = 160 * MiB;
const names = new Map<string, keyof H1ReplayArchiveRows>([
  ['marketSnapshots','market'], ['optionSnapshots','options'], ['chainStates','chain']
]);
type Block = { kind: keyof H1ReplayArchiveRows; data: Buffer; start: number; end: number; size: number };
function invalid(): never { throw new Error('DRIVE_EOD_ROWS_INVALID'); }
function tooLarge(): never { throw new Error('DRIVE_EOD_ARCHIVE_TOO_LARGE'); }

// Keep compressed blocks in original row order. Only expand overlapping blocks.
export class VerifiedReplay {
  constructor(readonly tradingDate: string, private blocks: Block[]) {}
  read(request: H1ReplayRequest): H1ReplayArchiveRows {
    if (request.tradeDate !== this.tradingDate) throw new Error('DRIVE_EOD_SCHEMA_OR_DATE_MISMATCH');
    const from = Date.parse(request.tradeDate+'T'+request.fromTime+':00+05:30');
    const to = Date.parse(request.tradeDate+'T'+request.toTime+':00+05:30');
    const result: H1ReplayArchiveRows = { market: [], options: [], chain: [] };
    let selected = 0;
    for (const b of this.blocks) {
      if (b.end < from || b.start > to) continue;
      const rows = inflateRawSync(b.data,{maxOutputLength:b.size}).toString('utf8');
      for (const line of rows.split('\n')) {
        const row = JSON.parse(line);
        if (row.symbol !== request.symbol) continue;
        const time = Date.parse(row.minute_bucket);
        if (time >= from && time <= to) {
          selected += Buffer.byteLength(line);
          if (selected > 16*MiB) tooLarge();
          result[b.kind].push(row);
        }
      }
    }
    return result;
  }
}

// Split only direct top-level arrays. JSON.parse validates each value and the
// remaining envelope. Preserve UTF-8, quoting and nesting across network chunks.
export async function streamReplay(chunks: AsyncIterable<Uint8Array>, checksum: string) {
  const hash = createHash('sha256'), decoder = new TextDecoder('utf-8',{fatal:true});
  const blocks: Block[] = [], seen = new Set<string>();
  let total = 0, stored = 0, depth = 0, quoted = false, escape = false;
  let envelope = '', item = '', inArray = false, afterComma = false;
  let kind: keyof H1ReplayArchiveRows | undefined;
  let lines: string[] = [], size = 0, start = Infinity, end = -Infinity;
  function flush() {
    if (!kind || !lines.length) return;
    const raw = lines.join('\n');
    const data = deflateRawSync(raw,{level:1});
    stored += data.length;
    if (stored > 48*MiB || blocks.length >= 4096) tooLarge();
    blocks.push({kind,data,start,end,size:Buffer.byteLength(raw)});
    lines = []; size = 0; start = Infinity; end = -Infinity;
  }
  function accept(value: string) {
    const row = JSON.parse(value);
    if (!kind) return;
    if (!row || typeof row !== 'object' || Array.isArray(row) ||
        typeof row.symbol !== 'string' || typeof row.minute_bucket !== 'string') invalid();
    const time = Date.parse(row.minute_bucket);
    if (!Number.isFinite(time)) invalid();
    start = Math.min(start,time); end = Math.max(end,time);
    // Store original tokens without literal formatting newlines.
    lines.push(value.replace(/[\r\n]/g,' '));
    size += value.length;
    if (size >= 256*1024) flush();
  }
  function consume(text: string) {
    let mark = 0;
    for (let i=0;i<text.length;i++) {
      const c = text[i];
      if (quoted) {
        if (escape) escape = false;
        else if (c === '\\') escape = true;
        else if (c === '"') quoted = false;
        continue;
      }
      if (c === '"') { quoted = true; continue; }
      if (!inArray && depth===1 && c==='[') {
        envelope += text.slice(mark,i);
        const match = /"([^"\\]*)"\s*:\s*$/.exec(envelope);
        if (!match || seen.has(match[1])) invalid();
        seen.add(match[1]);
        kind = names.get(match[1]);
        envelope += '[]';
        mark = i+1; inArray = true; afterComma = false; depth++;
      } else if (inArray && depth===2 && (c===',' || c===']')) {
        item += text.slice(mark,i);
        if (item.length > 2*MiB) tooLarge();
        if (item.trim()) accept(item);
        else if (afterComma || c===',') invalid();
        item = ''; mark = i+1; afterComma = true;
        if (c===']') { flush(); inArray = false; depth--; }
      } else if (c==='[' || c==='{') depth++;
      else if (c===']' || c==='}') depth--;
      if (depth < 0 || depth > 128) invalid();
    }
    if (inArray) item += text.slice(mark);
    else envelope += text.slice(mark);
    if (item.length > 2*MiB || envelope.length > MiB) tooLarge();
  }
  for await (const chunk of chunks) {
    total += chunk.byteLength;
    if (total > archiveLimit) tooLarge();
    hash.update(chunk);
    for (let i=0;i<chunk.length;i+=65536)
      consume(decoder.decode(chunk.subarray(i,i+65536),{stream:true}));
  }
  consume(decoder.decode());
  if (hash.digest('hex') !== checksum) throw new Error('DRIVE_EOD_CHECKSUM_MISMATCH');
  if (depth || quoted || inArray) invalid();
  const meta = JSON.parse(envelope);
  if (meta?.schemaVersion !== 'EOD_ARCHIVE_V2' || typeof meta.tradingDate !== 'string')
    throw new Error('DRIVE_EOD_SCHEMA_OR_DATE_MISMATCH');
  for (const key of names.keys()) if (!seen.has(key) || !Array.isArray(meta[key])) invalid();
  return new VerifiedReplay(meta.tradingDate,blocks);
}
