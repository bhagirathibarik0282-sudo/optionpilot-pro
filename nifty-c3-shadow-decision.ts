import { masterV3ReceiptLegAt } from "./h1-receipt-clock-shadow.js";
import type { buildH1ReceiptClockShadow } from "./h1-receipt-clock-shadow.js";

const IST_OFFSET_MS = 19_800_000;
const DAY_MS = 86_400_000;

type FiveMinuteEvidence = {
  closedAt: string;
  coveredWeight: number;
  returnVsPreviousClosePct: number;
  slope15mPct: number;
  aboveSessionLowPct: number;
  sectorCount: number;
  bullishSectorFraction: number | null;
};

type C3Input = {
  symbol: string;
  snapshotId: string;
  observedAt: string;
  readyAt: string;
  expiry: string;
  spot: number;
  vwap: number;
  calls: ReadonlyArray<{ strike: number; openInterest: number }>;
  hasPutBook: boolean;
  fiveMinute: FiveMinuteEvidence | null;
};

function timestamp(value: string): number {
  return /(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN;
}

function positive(value: number): boolean {
  return Number.isFinite(value) && value > 0;
}

const skip = (reason: string) => ({ decision: "SKIP" as const, reason });

/** Classify a normalized recorder snapshot. A signal carries an identity for
 * subsequent quote resolution and has no authority to open a position.
 */
export function evaluateNiftyC3Signal(input: C3Input) {
  const observed = timestamp(input.observedAt);
  const ready = timestamp(input.readyAt);
  if (input.symbol !== "NIFTY" || !input.snapshotId || !Number.isFinite(observed) ||
      !Number.isFinite(ready) || ready < observed) return skip("INVALID_SNAPSHOT");

  const ist = new Date(observed + IST_OFFSET_MS).toISOString();
  const time = ist.slice(11, 16);
  if (time < "13:00" || time > "15:00") return skip("OUTSIDE_SIGNAL_WINDOW");
  const tradeDate = ist.slice(0, 10);
  if (new Date(ready + IST_OFFSET_MS).toISOString().slice(0, 10) !== tradeDate) {
    return skip("INVALID_SNAPSHOT");
  }

  const expiryMs = Date.parse(input.expiry + "T00:00:00Z");
  const dte = (expiryMs - Date.parse(tradeDate)) / DAY_MS;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(input.expiry) || !Number.isFinite(expiryMs) ||
      new Date(expiryMs).toISOString().slice(0, 10) !== input.expiry ||
      !(dte >= 3 && dte <= 7)) return skip("EXPIRY_OUTSIDE_3_TO_7_DTE");

  if (!positive(input.spot) || !positive(input.vwap)) return skip("SPOT_OR_VWAP_MISSING");
  if (input.spot <= input.vwap) return skip("SPOT_NOT_ABOVE_VWAP");

  const strikes = new Set<number>();
  let callWall: C3Input["calls"][number] | undefined;
  let atmStrike: number | undefined;
  let nearestDistance = Infinity;
  for (const call of input.calls) {
    if (!positive(call.strike) || !Number.isFinite(call.openInterest) || call.openInterest < 0 ||
        strikes.has(call.strike)) return skip("INVALID_CALL_BOOK");
    strikes.add(call.strike);
    if (!callWall || call.openInterest > callWall.openInterest) callWall = call;
    const distance = Math.abs(call.strike - input.spot);
    if (distance < nearestDistance) {
      nearestDistance = distance;
      atmStrike = call.strike;
    }
  }
  if (!input.hasPutBook || !callWall || callWall.openInterest <= 0) {
    return skip("OPTION_BOOK_EVIDENCE_MISSING");
  }
  if (callWall.strike - input.spot < 50) return skip("CALL_WALL_GAP_UNDER_50");

  const feature = input.fiveMinute;
  if (!feature) return skip("CAUSAL_BAR_MISSING");
  const closed = timestamp(feature.closedAt);
  if (!Number.isFinite(closed) || closed > observed ||
      new Date(closed + IST_OFFSET_MS).toISOString().slice(0, 10) !== tradeDate) {
    return skip("CAUSAL_BAR_UNAVAILABLE_AT_SIGNAL");
  }
  if (!Number.isFinite(feature.coveredWeight) || feature.coveredWeight <= 0.25 ||
      !Number.isFinite(feature.returnVsPreviousClosePct) || !Number.isFinite(feature.slope15mPct) ||
      !Number.isFinite(feature.aboveSessionLowPct) || !Number.isInteger(feature.sectorCount) ||
      feature.sectorCount < 0 || (feature.sectorCount >= 2 &&
        (feature.bullishSectorFraction === null || !Number.isFinite(feature.bullishSectorFraction) ||
          feature.bullishSectorFraction < 0 || feature.bullishSectorFraction > 1))) {
    return skip("CAUSAL_INPUT_COVERAGE_INVALID");
  }

  const rise = feature.returnVsPreviousClosePct > 0.15 && feature.slope15mPct > 0.05 &&
    (feature.sectorCount < 2 || feature.bullishSectorFraction! >= 0.60);
  const recovery = feature.aboveSessionLowPct >= 0.15 && feature.slope15mPct > 0.08;
  if (!rise && !recovery) return skip("CAUSAL_RULE_NOT_MET");
  if (atmStrike === undefined || nearestDistance > 75) return skip("ATM_DISTANCE_OVER_75");

  return {
    decision: "SIGNAL" as const,
    reason: rise ? "CAUSAL_RISE" : "CAUSAL_RECOVERY",
    snapshotId: input.snapshotId,
    observedAt: input.observedAt,
    readyAt: input.readyAt,
    expiry: input.expiry,
    strike: atmStrike,
    side: "CE" as const,
  };
}

type C3Signal = Extract<ReturnType<typeof evaluateNiftyC3Signal>, { decision: "SIGNAL" }>;
type ReceiptFrame = NonNullable<ReturnType<typeof buildH1ReceiptClockShadow>>;

/** Evaluate only the immediately following recorder frame. A skip consumes the
 * signal; callers must not search later frames for a more favorable quote.
 */
export function evaluateNiftyC3PaperEntry(signal: C3Signal, frame: ReceiptFrame) {
  const observed = timestamp(signal.observedAt);
  const signalReady = timestamp(signal.readyAt);
  const started = timestamp(frame.collectionStartedAt);
  const ready = timestamp(frame.snapshotReadyAt);
  if (![observed, signalReady, started, ready].every(Number.isFinite) || signalReady < observed ||
      frame.snapshotId === signal.snapshotId || started < signalReady || started <= observed ||
      ready < started || started - observed > 180_000) return skip("ENTRY_SNAPSHOT_UNAVAILABLE");

  const entryClock = new Date(ready + IST_OFFSET_MS).toISOString();
  if (entryClock.slice(0, 10) !== frame.tradeDate || entryClock.slice(11, 16) >= "15:10") {
    return skip("ENTRY_AFTER_CUTOFF");
  }
  if (frame.variant !== "CE_C3_PM_VWAP_CW50" || frame.symbol !== "NIFTY" ||
      frame.selectedExpiry !== signal.expiry || frame.side !== signal.side) {
    return skip("ENTRY_CONTRACT_MISMATCH");
  }

  const matches = frame.options.filter(leg => leg.expiry === signal.expiry &&
    leg.strike === signal.strike && leg.side === signal.side);
  if (matches.length !== 1) return skip("ENTRY_CONTRACT_MISMATCH");
  const [leg] = matches;
  const quoteTimes = [frame.spot.packetAt, leg.packetAt, leg.lastTradeAt];
  if (!quoteTimes.every(at => {
    const age = at === null ? NaN : ready - timestamp(at ?? "");
    return age >= 0 && age <= 30_000;
  })) return skip("ENTRY_QUOTE_NOT_FRESH");

  const ask = masterV3ReceiptLegAt(frame, frame.snapshotReadyAt, signal.expiry, signal.strike, signal.side, "BUY");
  if (!ask || leg.bid === null || leg.ltp === null || !positive(leg.ltp)) {
    return skip("ENTRY_ONE_LOT_ASK_UNAVAILABLE");
  }
  if ((ask.price - leg.bid) / leg.ltp * 100 > 0.40) return skip("ENTRY_SPREAD_OVER_LIMIT");

  return {
    decision: "PAPER_ENTRY_ELIGIBLE" as const,
    signalSnapshotId: signal.snapshotId,
    entrySnapshotId: frame.snapshotId,
    expiry: signal.expiry,
    strike: signal.strike,
    side: signal.side,
    observedAt: frame.snapshotReadyAt,
    sourceAt: ask.packetAt,
    receivedAt: ask.receivedAt,
    entryAsk: ask.price,
    displayedAskQuantity: ask.quantity,
    paperQuantity: ask.lotSize,
  };
}
