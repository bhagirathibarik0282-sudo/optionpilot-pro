import { standardIndexObservationClose } from "./index-observation-session.js";
import { indianEquityMarketPhaseAt, isClosedCalendarPhase } from "./market-session-calendar.js";
import { dbIsConfigured, dbQuerySafe } from "./db.js";
import { analyzeH1TheoryReplay, type H1TheoryAnalysisResult } from "./h1-theory-analysis.js";
import { runH1ReplayHttp, type H1ReplayRequest, type H1ReplaySymbol } from "./h1-replay-http.js";

export interface H1TheoryRecordedDate {
  tradeDate: string;
  symbol: H1ReplaySymbol;
  markerCount: number;
  firstMinute: string | null;
  lastMinute: string | null;
  markerCoverage: {
    state: "CLOSED_WINDOW" | "IN_PROGRESS" | "CALENDAR_UNVERIFIED";
    expectedMinutes: number;
    recordedMinutes: number;
    missingRangesIst: Array<{ from: string; to: string }>;
  } | null;
}

export interface H1TheoryDateIndexResult {
  ok: boolean;
  mode: "READ_ONLY_H1_RECORDED_DATE_INDEX_V1";
  productionImpact: "NONE";
  dates: H1TheoryRecordedDate[];
  affectsVerdict: false;
  affectsTelegram: false;
  affectsExecution: false;
  reason?: string;
}

type DateRow = { trade_date: string | Date; symbol: H1ReplaySymbol; marker_count: string | number; first_minute: string | Date | null; last_minute: string | Date | null; minute_offsets?: number[] };

function dateOnly(value: string | Date): string {
  return new Date(value).toISOString().slice(0, 10);
}

function iso(value: string | Date | null): string | null {
  if (value == null) return null;
  const parsed = new Date(value);
  return Number.isFinite(parsed.getTime()) ? parsed.toISOString() : null;
}

function markerCoverage(date: string, offsets: number[] | undefined, now: Date): H1TheoryRecordedDate["markerCoverage"] {
  if (!Array.isArray(offsets)) return null;
  const open = 9 * 60 + 15;
  const sessionOpen = Date.parse(date + "T09:15:00+05:30");
  if (!date.startsWith("2026-") || isClosedCalendarPhase(indianEquityMarketPhaseAt(new Date(sessionOpen)))) {
    return { state: "CALENDAR_UNVERIFIED", expectedMinutes: 0, recordedMinutes: 0, missingRangesIst: [] };
  }

  const [closeHour, closeMinute] = standardIndexObservationClose(date).split(":").map(Number);
  const close = closeHour * 60 + closeMinute;
  // Exclude the minute currently in progress, including the closing minute.
  const stop = Math.min(close, open + Math.floor((now.getTime() - sessionOpen) / 60_000) - 1);
  const expectedMinutes = Math.max(0, stop - open + 1);
  const seen = new Set(offsets);
  const missingRangesIst: Array<{ from: string; to: string }> = [];
  const time = (minute: number) => String(Math.floor(minute / 60)).padStart(2, "0") + ":" + String(minute % 60).padStart(2, "0");
  let recordedMinutes = 0;
  let missingStart: number | null = null;
  for (let minute = open; minute <= stop; minute++) {
    if (!seen.has(minute)) {
      missingStart ??= minute;
      continue;
    }
    recordedMinutes++;
    if (missingStart !== null) {
      missingRangesIst.push({ from: time(missingStart), to: time(minute - 1) });
      missingStart = null;
    }
  }
  if (missingStart !== null) missingRangesIst.push({ from: time(missingStart), to: time(stop) });
  return { state: stop === close ? "CLOSED_WINDOW" : "IN_PROGRESS", expectedMinutes, recordedMinutes, missingRangesIst };
}

export async function listH1TheoryRecordedDates(read:typeof dbQuerySafe=dbQuerySafe, now = new Date()): Promise<H1TheoryDateIndexResult> {
  const base = { mode: "READ_ONLY_H1_RECORDED_DATE_INDEX_V1" as const, productionImpact: "NONE" as const, affectsVerdict: false as const, affectsTelegram: false as const, affectsExecution: false as const };
  if (read===dbQuerySafe&&!dbIsConfigured()) return { ...base, ok: false, dates: [], reason: "DATABASE_URL_NOT_CONFIGURED" };
  const result = await read<DateRow>(`
    WITH markers AS (
      SELECT payload->>'symbol' AS symbol,
        date_trunc('minute', (payload->>'minuteBucket')::timestamptz) AS minute_at
      FROM app_state_log
      WHERE kind = 'H1_TRUTH_MARKER'
        AND payload->>'symbol' IN ('NIFTY', 'SENSEX', 'BANKNIFTY')
        AND payload->>'minuteBucket' IS NOT NULL
    ), local_minutes AS (
      SELECT symbol, minute_at, minute_at AT TIME ZONE 'Asia/Kolkata' AS minute_ist
      FROM markers
    )
    SELECT minute_ist::date AS trade_date, symbol,
      COUNT(DISTINCT minute_at) AS marker_count,
      MIN(minute_at) AS first_minute,
      MAX(minute_at) AS last_minute,
      ARRAY_AGG(DISTINCT (EXTRACT(HOUR FROM minute_ist)::integer * 60
        + EXTRACT(MINUTE FROM minute_ist)::integer)) AS minute_offsets
    FROM local_minutes
    GROUP BY minute_ist::date, symbol
    ORDER BY trade_date DESC,
      CASE symbol WHEN 'NIFTY' THEN 1 WHEN 'SENSEX' THEN 2 ELSE 3 END
  `);
  if (!result) return { ...base, ok: false, dates: [], reason: "H1_RECORDED_DATE_QUERY_FAILED" };
  return {
    ...base,
    ok: true,
    dates: result.rows.map((row) => ({
      tradeDate: dateOnly(row.trade_date),
      symbol: row.symbol,
      markerCount: Number(row.marker_count),
      firstMinute: iso(row.first_minute),
      lastMinute: iso(row.last_minute),
      markerCoverage: markerCoverage(dateOnly(row.trade_date), row.minute_offsets, now),
    })),
  };
}

export async function runH1TheoryDateAnalysis(request: H1ReplayRequest): Promise<H1TheoryAnalysisResult> {
  const replay = await runH1ReplayHttp(request);
  return analyzeH1TheoryReplay(request, replay);
}

