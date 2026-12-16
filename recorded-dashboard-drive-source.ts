import { VerifiedReplay } from './eod-replay-stream.js';
import { dbQuerySafe } from "./db.js";
import { downloadVerifiedEodArchive } from "./eod-drive-upload.js";
import type { H1ReplayArchiveRows, H1ReplayRequest } from "./h1-replay-http.js";

type ArchiveReceipt = { drive_file_id: string; checksum_sha256: string };
type ArchiveRecord = Record<string, unknown>;
const cacheMs = 120_000;

export function createRecordedDashboardDriveSource(
  query = dbQuerySafe,
  download = downloadVerifiedEodArchive,
) {
  // The recorded handler reads a day in short windows. Keep at most one verified
  // archive in memory so sequential windows do not redownload the same Drive file.
  let cache: { key: string; expires: number; rows: Promise<H1ReplayArchiveRows | VerifiedReplay> } | undefined;

  return async (request: H1ReplayRequest): Promise<H1ReplayArchiveRows> => {
    const result = await query<ArchiveReceipt>(`
      SELECT drive_file_id, checksum_sha256
      FROM public.eod_archive_runs
      WHERE trading_date = $1::date AND archive_key = $2
        AND status = 'DRIVE_VERIFIED'
    `, [request.tradeDate, `EOD:${request.tradeDate}`]);
    const receipt = result?.rows[0];
    if (!receipt || !receipt.drive_file_id || !receipt.checksum_sha256) {
      throw new Error("DRIVE_EOD_RECEIPT_UNAVAILABLE");
    }
    const key = `${request.tradeDate}|${receipt.drive_file_id}|${receipt.checksum_sha256}`;
    if (!cache || cache.key !== key || cache.expires <= Date.now()) {
      const rows = download(receipt.drive_file_id, receipt.checksum_sha256).then(raw => {
        if (raw instanceof VerifiedReplay) return raw;
        const payload = raw as ArchiveRecord | null;
        if (!payload || payload.schemaVersion !== "EOD_ARCHIVE_V2" || payload.tradingDate !== request.tradeDate) {
          throw new Error("DRIVE_EOD_SCHEMA_OR_DATE_MISMATCH");
        }
        function readRows(values: unknown): ArchiveRecord[] {
          if (!Array.isArray(values) || values.some(row => !row || typeof row !== "object" || Array.isArray(row))) {
            throw new Error("DRIVE_EOD_ROWS_INVALID");
          }
          return values;
        }
        return {
          market: readRows(payload.marketSnapshots),
          options: readRows(payload.optionSnapshots),
          chain: readRows(payload.chainStates),
        };
      });
      cache = { key, expires: Date.now() + cacheMs, rows };
    }

    const entry = cache;
    const rows = await entry.rows.catch((error: unknown) => {
      if (cache === entry) cache = undefined;
      throw error;
    });
    if (rows instanceof VerifiedReplay) return rows.read(request);
    const from = Date.parse(`${request.tradeDate}T${request.fromTime}:00+05:30`);
    const to = Date.parse(`${request.tradeDate}T${request.toTime}:00+05:30`);
    const inWindow = (row: ArchiveRecord) => {
      const minute = typeof row.minute_bucket === "string" ? Date.parse(row.minute_bucket) : NaN;
      return row.symbol === request.symbol && minute >= from && minute <= to;
    };
    return {
      market: rows.market.filter(inWindow),
      options: rows.options.filter(inWindow),
      chain: rows.chain.filter(inWindow),
    };
  };
}
