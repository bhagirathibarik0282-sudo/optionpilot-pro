import { queueIntradayMemoryCycle } from "./intraday-observation-memory-runtime.js";
import { recordH1Snapshot, type H1IndexInput, type H1TruthVerdict } from "./h1-recorder-adapter.js";
import { dbInsert, dbSaveResearchMemoryOnce } from "./db.js";
import { readDashboardMasterV3Depth } from "./dashboard-live-runtime.js";
import { buildH1ReceiptClockShadow, hasH1ReceiptClockPilot } from "./h1-receipt-clock-shadow.js";
import { bindH1ForwardCandidateDecisions } from "./h1-forward-candidate-decision-binding.js";

export const H1_RUNTIME_BRIDGE_VERSION = "H1_RUNTIME_BRIDGE_V1" as const;

type UnknownRecord = Record<string, unknown>;

function isRecord(value: unknown): value is UnknownRecord {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

/**
 * H1 recorder input still uses numeric fields for compatibility, while the DB
 * adapter already converts non-finite values to NULL. Use NaN strictly as an
 * internal missing-value sentinel across that typed boundary; never replace a
 * missing observed metric with a fabricated numeric zero.
 */
function finiteOrMissing(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : Number.NaN;
}

function nullableFinite(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function validTimestamp(value: unknown): string | null {
  const raw = text(value);
  if (!raw) return null;
  const ms = Date.parse(raw);
  return Number.isFinite(ms) ? new Date(ms).toISOString() : null;
}

function minuteBucketIso(date: Date): string {
  const d = new Date(date);
  d.setUTCSeconds(0, 0);
  return d.toISOString();
}

function truthFromUnknown(value: unknown): H1TruthVerdict | null {
  if (typeof value === "string") {
    const normalized = value.trim().toUpperCase();
    if (normalized === "TRUE" || normalized === "VALID" || normalized === "GOOD") return "TRUE";
    if (normalized === "PARTIAL") return "PARTIAL";
    if (normalized === "STALE") return "STALE";
    if (normalized === "INVALID" || normalized === "FALSE" || normalized === "BAD") return "INVALID";
    return null;
  }
  if (!isRecord(value)) return null;
  for (const key of ["overallVerdict", "truthVerdict", "verdict", "status", "truthStatus", "dataQuality", "quality", "state"]) {
    const verdict = truthFromUnknown(value[key]);
    if (verdict) return verdict;
  }
  return null;
}

function looksLikeIndexMetrics(value: unknown): value is UnknownRecord {
  if (!isRecord(value)) return false;
  const symbol = text(value.symbol);
  const spot = nullableFinite(value.spot ?? value.current);
  return !!symbol && spot !== null && spot > 0;
}

function collectMarkets(snapshot: unknown): UnknownRecord[] {
  if (Array.isArray(snapshot)) return snapshot.filter(looksLikeIndexMetrics);
  if (looksLikeIndexMetrics(snapshot)) return [snapshot];
  if (!isRecord(snapshot)) return [];
  const out: UnknownRecord[] = [];
  for (const value of Object.values(snapshot)) {
    if (looksLikeIndexMetrics(value)) out.push(value);
  }
  return out;
}

function truthForSymbol(truthSource: unknown, symbol: string): H1TruthVerdict | null {
  const direct = truthFromUnknown(truthSource);
  if (direct) return direct;
  if (!isRecord(truthSource)) return null;
  const exact = truthSource[symbol] ?? truthSource[symbol.toUpperCase()] ?? truthSource[symbol.toLowerCase()];
  return truthFromUnknown(exact);
}

function normalizePremium(raw: unknown): any | null {
  if (!isRecord(raw)) return null;
  const optionType = text(raw.optionType)?.toUpperCase();
  const strike = nullableFinite(raw.strike);
  if ((optionType !== "CE" && optionType !== "PE") || strike === null || strike <= 0) return null;
  return {
    strike,
    isAtm: raw.isAtm === true,
    expiryDate: text(raw.expiryDate),
    expiryBucket: text(raw.expiryBucket),
    optionType,
    bid: finiteOrMissing(raw.bid),
    ask: finiteOrMissing(raw.ask),
    lastPrice: finiteOrMissing(raw.lastPrice),
    iv: finiteOrMissing(raw.iv),
    oi: finiteOrMissing(raw.oi),
    volume: nullableFinite(raw.volume),
    quoteTimestamp: validTimestamp(raw.quoteTimestamp),
    dayHigh: finiteOrMissing(raw.dayHigh),
    dayLow: finiteOrMissing(raw.dayLow),
    pdh: finiteOrMissing(raw.pdh),
    pdl: finiteOrMissing(raw.pdl),
    vega: finiteOrMissing(raw.vega),
    theta: finiteOrMissing(raw.theta),
    delta: finiteOrMissing(raw.delta),
    gamma: finiteOrMissing(raw.gamma),
  };
}

function normalizeExpiry(raw: unknown): any | null {
  if (!isRecord(raw)) return null;
  const expiry = text(raw.expiry) ?? text(raw.label) ?? text(raw.expiryBucket);
  const dateRaw = raw.expiryDate;
  if (!expiry || !dateRaw) return null;
  const expiryDate = dateRaw instanceof Date ? dateRaw : new Date(String(dateRaw));
  if (Number.isNaN(expiryDate.getTime())) return null;
  const ce = Array.isArray(raw.ceStrikes) ? raw.ceStrikes.map(normalizePremium).filter(Boolean) : [];
  const pe = Array.isArray(raw.peStrikes) ? raw.peStrikes.map(normalizePremium).filter(Boolean) : [];
  return { expiry, expiryDate, ceStrikes: ce, peStrikes: pe };
}

function normalizeFuture(raw: unknown): any | null {
  if (!isRecord(raw)) return null;
  const label = text(raw.label);
  if (label !== "Near" && label !== "Next" && label !== "Far") return null;
  return {
    label,
    tradingsymbol: text(raw.tradingsymbol),
    expiry: text(raw.expiry) ?? "",
    ltp: finiteOrMissing(raw.ltp),
    oi: nullableFinite(raw.oi),
    volume: nullableFinite(raw.volume),
    basis: nullableFinite(raw.basis),
    quoteTimestamp: validTimestamp(raw.quoteTimestamp),
  };
}

function normalizeIndex(raw: UnknownRecord): H1IndexInput | null {
  const symbol = text(raw.symbol);
  const spot = nullableFinite(raw.spot ?? raw.current);
  const timestamp = validTimestamp(raw.timestamp) ?? validTimestamp(raw.exchangeTimestamp);

  if (!symbol || spot === null || spot <= 0 || !timestamp) return null;

  const atmStrike = finiteOrMissing(raw.atmStrike);
  const normalizedExpiries = Array.isArray(raw.expiries) ? raw.expiries.map(normalizeExpiry).filter(Boolean) : [];
  const expiries = Number.isFinite(atmStrike) && atmStrike > 0 ? normalizedExpiries : [];
  const futuresContracts = Array.isArray(raw.futuresContracts) ? raw.futuresContracts.map(normalizeFuture).filter(Boolean) : [];
  return {
    symbol,
    snapshotId: text(raw.snapshotId) ?? `${symbol}-${timestamp}`,
    exchangeTimestamp: validTimestamp(raw.exchangeTimestamp),
    timestamp,
    spot,
    atmStrike,
    vwap: finiteOrMissing(raw.vwap),
    vwapSource: validTimestamp(raw.timestamp) ? text(raw.vwapSource) : null,
    pdh: finiteOrMissing(raw.pdh),
    pdl: finiteOrMissing(raw.pdl),
    pdcClose: finiteOrMissing(raw.pdcClose),
    dayOpen: finiteOrMissing(raw.dayOpen),
    dayHigh: finiteOrMissing(raw.dayHigh),
    dayLow: finiteOrMissing(raw.dayLow),
    vix: finiteOrMissing(raw.vix),
    vixChange: finiteOrMissing(raw.vixChange),
    maxPain: finiteOrMissing(raw.maxPain),
    pcr: nullableFinite(raw.pcr),
    volumePcr: nullableFinite(raw.volumePcr),
    futuresContracts: futuresContracts as H1IndexInput["futuresContracts"],
    expiries: expiries as H1IndexInput["expiries"],
  };
}

/**
 * Runtime bridge used only by the final server.ts hook.
 * Existing 3-argument callers remain compatible. The fourth argument is
 * optional explicit execution-selector evidence; the bridge never derives or
 * guesses selector decisions from market fields.
 */
export async function recordH1FromRuntimeSnapshot(
  runtimeSnapshot: unknown,
  runtimeTruth: unknown,
  calculationVersion = H1_RUNTIME_BRIDGE_VERSION,
  runtimeCandidateDecisions?: unknown,
  requireWrite = false,
): Promise<{ attempted: number; skipped: number }> {
  const markets = collectMarkets(runtimeSnapshot);
  const binding = bindH1ForwardCandidateDecisions(runtimeCandidateDecisions);
  let attempted = 0;
  let skipped = 0;

  const warnShadow = (err: unknown) => {
    console.warn("[H1_RECEIPT_CLOCK_SHADOW] capture failed:", err instanceof Error ? err.message : err);
  };
  // Sample all pilots before awaiting any recorder writes. Cache packets received
  // after the actual recorder cutoff are rejected by the read-only cache reader.
  const prepared = markets.map(raw => {
    const market = normalizeIndex(raw);
    const truthVerdict = market?.timestamp ? truthForSymbol(runtimeTruth, market.symbol) : null;
    const shadowFrames = market && truthVerdict && hasH1ReceiptClockPilot(raw)
      ? ([false, true, "NIFTY_C3"] as const).flatMap(mode => {
        try {
          const frame = buildH1ReceiptClockShadow(raw, market, truthVerdict, mode);
          if (!frame) return [];
          if (!mode) return [frame];
          let websocketDepthAtReady: ReturnType<typeof readDashboardMasterV3Depth> = null;
          try {
            if (frame.options.length)
              websocketDepthAtReady = readDashboardMasterV3Depth(frame.symbol, frame.snapshotReadyAt, frame.options);
          } catch (err) {
            warnShadow(err);
          }
          return [{ ...frame, websocketDepthAtReady }];
        } catch (err) {
          warnShadow(err);
          return [];
        }
      })
      : [];
    return { raw, market, truthVerdict, shadowFrames };
  });

  for (const { raw, market, truthVerdict, shadowFrames } of prepared) {
    if (!market || !market.timestamp) {
      skipped += 1;
      continue;
    }
    if (!truthVerdict) {
      skipped += 1;
      console.warn(`[H1] skip ${market.symbol}: existing Truth verdict could not be resolved; no fallback truth is invented.`);
      continue;
    }

    attempted += 1;
    const recordNow = new Date(market.timestamp);
    const symbol = market.symbol.toUpperCase();

    // H1_CANONICAL_MARKET_ARCHIVE_V1:
    // Preserve the complete runtime IndexMetrics object exactly as observed so
    // future research/backtests are not limited to today's normalized columns.
    // collectMarkets() only admits market/index metric objects; no Kite token,
    // cookie, browser session id, or broker credential is present in this payload.
    await dbInsert("H1_CANONICAL_MARKET_ARCHIVE", {
      version: "H1_CANONICAL_MARKET_ARCHIVE_V1",
      symbol,
      snapshotId: market.snapshotId,
      minuteBucket: minuteBucketIso(recordNow),
      sourceTimestamp: market.timestamp,
      truthVerdict,
      calculationVersion,
      market: raw,
    });
    const symbolDecisions = binding.accepted.filter((x) => x.symbol === symbol);
    const symbolCandidateKeys = new Set(
      symbolDecisions
        .filter((x) => x.decision === "SELECT")
        .map((x) => `${x.symbol}|${x.expiry}|${x.strike}|${x.side}`),
    );

    await recordH1Snapshot({
      market,
      truthVerdict,
      calculationVersion,
      now: recordNow,
      candidateKeys: symbolCandidateKeys,
      ...(requireWrite ? { requireWrite } : {}),
    });

    await dbInsert("H1_TRUTH_MARKER", {
      symbol: market.symbol,
      snapshotId: market.snapshotId,
      minuteBucket: minuteBucketIso(recordNow),
      truthVerdict,
      calculationVersion,
    });

    for (const decision of symbolDecisions) {
      await dbInsert("H1_EXECUTION_CANDIDATE_DECISION", {
        symbol: decision.symbol,
        snapshotId: market.snapshotId,
        minuteBucket: minuteBucketIso(recordNow),
        expiry: decision.expiry,
        strike: decision.strike,
        side: decision.side,
        decision: decision.decision,
        reasonCodes: decision.reasonCodes,
        gates: decision.gates ?? null,
        selectorVersion: decision.selectorVersion ?? null,
        bindingVersion: binding.version,
        calculationVersion,
      });
    }

    for (const frame of shadowFrames) void dbSaveResearchMemoryOnce(frame).catch(warnShadow);
  }

  if (binding.rejected.length > 0) {
    await dbInsert("H1_EXECUTION_CANDIDATE_BINDING_REJECT", {
      rejected: binding.rejected,
      bindingVersion: binding.version,
      calculationVersion,
    });
  }

  queueIntradayMemoryCycle();
  return { attempted, skipped };
}
