import { createHash } from 'node:crypto';
const archiveLimit = 160 * 1024 * 1024; // Deployed dashboard streaming ceiling
import type { DriveUploadResult } from './eod-drive-upload.js';

// Only today's first run can opt in. Retention stays disabled for the receipt.
export function driveFirst(enabled: string | undefined, day: string, now: string, backfill: boolean) {
  return enabled === 'true' && !backfill &&
    new Date(Date.parse(now)+19800000).toISOString().slice(0,10) === day;
}

export async function verifiedNewCopy(day: string, payload: any, json: string,
    upload: (day:string, json:string)=>Promise<DriveUploadResult>) {
  const bytes = Buffer.byteLength(json);
  if (bytes > archiveLimit || payload.schemaVersion !== 'EOD_ARCHIVE_V2' ||
      payload.tradingDate !== day ||
      ![payload.marketSnapshots,payload.optionSnapshots,payload.chainStates].every(a=>Array.isArray(a)&&a.length))
    return null;
  // Production uploader verifies destination, file metadata and SHA-256 readback.
  const file = await upload(day,json);
  if (!file.fileId || file.size !== bytes || file.checksumSha256 !== createHash('sha256').update(json).digest('hex'))
    throw Error('DRIVE_READBACK_RECEIPT_INVALID');
  return file;
}
