/**
 * One-session research capture. This module has no authority to modify
 * normalized rows, candidate decisions, or live/replay views.
 */
import { premiumRecordStatus } from "./h1-premium-record-quality.js";

export const H1_RECEIPT_CLOCK_SHADOW = "H1_RECEIPT_CLOCK_SHADOW_V1";
export const MASTER_V3_RECEIPT_CLOCK_SHADOW = "MASTER_V3_RECEIPT_CLOCK_SHADOW_V1";
export const H1_RECEIPT_CLOCK_MAX_LAG_MS = 60_000;
export const H1_RECEIPT_CLOCK_MAX_SKEW_MS = 5_000;
const IST_OFFSET_MS = 19_800_000;
const MINUTE_MS = 60_000;
const MAX_STRIKE_DISTANCE = 250;
const MAX_SPOT_OPTION_PACKET_GAP_MS = 15_000;
const NIFTY_C3_LEG = { minDte: 3, maxDte: 7, side: "CE", strikeStep: 50 } as const;
const MASTER_V3_LEGS = {
  NIFTY: { minDte: 4, maxDte: 7, side: "PE", strikeStep: 50 },
  SENSEX: { minDte: 3, maxDte: 8, side: "CE", strikeStep: 100 },
} as const;

type Side = "CE" | "PE";
type NullableTimestamp = string | null;
type IndexFetchCompletedAt = Readonly<Record<"NIFTY" | "BANKNIFTY" | "SENSEX", string>>;
type Evidence = {
  receivedAt: NullableTimestamp; packetAt: NullableTimestamp; lastTradeAt: NullableTimestamp;
  bidQty?: number | null; askQty?: number | null; lotSize?: number | null;
};
type Capture = {
  symbol: string;
  legacy: boolean;
  masterV3: boolean;
  niftyC3: boolean;
  startedAt: string;
  readyAt: string | null;
  indexFetchCompletedAt?: IndexFetchCompletedAt;
  spot: { receivedAt: NullableTimestamp; packetAt: NullableTimestamp } | null;
  legs: Map<string, Evidence>;
  masterV3Legs: Map<string, Evidence>;
};
type Leg = { strike: number; expiryDate: string | null; optionType: Side | null; lastPrice: number; bid: number; ask: number; iv: number };
type ShadowMarket = {
  symbol: string; snapshotId: string; atmStrike: number; spot: number; pdh: number; pdl: number; vix: number;
  expiries: { expiry?: string; expiryDate: Date; ceStrikes: Leg[]; peStrikes: Leg[] }[];
};

const clockEvidence = new WeakMap<object, Capture>();

function stamp(value: NullableTimestamp): number {
  return typeof value === "string" && /(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN;
}
const iso = (ms: number) => new Date(ms).toISOString();
const day = (ms: number) => iso(ms + IST_OFFSET_MS).slice(0, 10);
const positive = (v: number) => Number.isFinite(v) && v > 0 ? v : null;
const key = (expiry: string, strike: number, side: Side) => `${expiry}/${strike}/${side}`;

/** A date, not a persistent on/off switch. Nothing is captured on other sessions. */
export function startH1ReceiptClockPilot(
  target: object, symbol: string, startedAt: string, configuredDate: string | undefined, masterV3Date?: string, niftyC3Date = process.env.OPTIONPILOT_NIFTY_C3_RECEIPT_PILOT_DATE,
) {
  const ms = stamp(startedAt);
  if (!Number.isFinite(ms)) return;
  const tradeDate = day(ms);
  const legacy = symbol === "NIFTY" && configuredDate?.trim() === tradeDate;
  const masterV3 = (symbol === "NIFTY" || symbol === "SENSEX") && masterV3Date?.trim() === tradeDate;
  const niftyC3 = symbol === "NIFTY" && niftyC3Date?.trim() === tradeDate;
  if (!legacy && !masterV3 && !niftyC3) return;
  clockEvidence.set(target, { symbol, legacy, masterV3, niftyC3, startedAt, readyAt: null, spot: null, legs: new Map(), masterV3Legs: new Map() });
}
export function hasH1ReceiptClockPilot(target: object): boolean {
  return clockEvidence.has(target);
}
export function captureH1SpotReceipt(target: object, receivedAt: NullableTimestamp, packetAt: NullableTimestamp) {
  const capture = clockEvidence.get(target);
  if (capture && !capture.readyAt) capture.spot = { receivedAt, packetAt };
}
export function captureH1OptionReceipt(
  target: object, expiry: string, strike: number, side: Side, evidence: Evidence, expiryBucket?: string,
) {
  const capture = clockEvidence.get(target);
  if (!capture || capture.readyAt) return;
  const contract = key(expiry, strike, side);
  if (capture.legacy) capture.legs.set(contract, evidence);
  if ((capture.masterV3 || capture.niftyC3) && expiryBucket) capture.masterV3Legs.set(`${expiryBucket}/${contract}`, evidence);
}
export function sealH1ReceiptClockPilot(target: object, readyAt: string, indexFetchCompletedAt?: IndexFetchCompletedAt) {
  const capture = clockEvidence.get(target);
  if (!capture || capture.readyAt) return;
  capture.readyAt = readyAt;
  if (capture.niftyC3 && indexFetchCompletedAt) {
    capture.indexFetchCompletedAt = { ...indexFetchCompletedAt };
  }
}
/** structuredClone deliberately does not copy the private sidecar. */
export function linkH1ReceiptClockPilot(from: object, to: object) {
  const capture = clockEvidence.get(from);
  if (capture?.readyAt) clockEvidence.set(to, capture);
}

export function classifyH1ReceiptClock(
  startedAt: string, readyAt: string, evidence: Evidence | undefined, legacyStatus: string,
): { status: string; usableAt: string | null } {
  const start = stamp(startedAt), ready = stamp(readyAt);
  if (![start, ready].every(Number.isFinite) || ready < start || day(start) !== day(ready))
    return { status: "DIAGNOSTIC_CAPTURE_CLOCK", usableAt: null };
  if (!["RESEARCH_ELIGIBLE", "DIAGNOSTIC_FUTURE_SOURCE_TIME", "DIAGNOSTIC_STALE_PREMIUM"].includes(legacyStatus))
    return { status: legacyStatus, usableAt: null };
  const receipt = stamp(evidence?.receivedAt ?? null);
  const packet = stamp(evidence?.packetAt ?? null);
  const trade = stamp(evidence?.lastTradeAt ?? null);
  if (![receipt, packet, trade].every(Number.isFinite)) return { status: "DIAGNOSTIC_RECEIPT_EVIDENCE_MISSING", usableAt: null };
  if (receipt < start || receipt > ready) return { status: "DIAGNOSTIC_RECEIPT_ORDER", usableAt: null };
  if (day(receipt) !== day(start) || day(packet) !== day(start) || day(trade) !== day(start))
    return { status: "DIAGNOSTIC_OTHER_SESSION", usableAt: null };
  const latest = Math.max(packet, trade);
  if (latest > receipt + H1_RECEIPT_CLOCK_MAX_SKEW_MS) return { status: "DIAGNOSTIC_FUTURE_SOURCE_TIME", usableAt: null };
  const usable = Math.max(ready, latest);
  if (usable - Math.min(packet, trade) > H1_RECEIPT_CLOCK_MAX_LAG_MS)
    return { status: "DIAGNOSTIC_STALE_PREMIUM", usableAt: null };
  return { status: "SHADOW_TIMING_ELIGIBLE", usableAt: iso(usable) };
}

export function buildH1ReceiptClockShadow(
  target: object, market: ShadowMarket, truthVerdict: string, mode: boolean | "NIFTY_C3" = false,
) {
  const niftyC3 = mode === "NIFTY_C3";
  const capture = clockEvidence.get(target);
  if (!capture?.readyAt || capture.symbol !== market.symbol ||
      !(niftyC3 ? capture.niftyC3 : mode ? capture.masterV3 : capture.legacy) || !positive(market.spot) || !positive(market.atmStrike)) return null;
  const start = stamp(capture.startedAt), ready = stamp(capture.readyAt);
  if (![start, ready].every(Number.isFinite) || ready < start || day(start) !== day(ready)) return null;
  const tradeDate = day(ready);
  const istClock = iso(ready + IST_OFFSET_MS).slice(11, 19);
  if (istClock < "09:15:00" || istClock >= "15:30:00") return null;
  if (niftyC3 && (istClock < "13:00:00" || istClock >= "15:16:00")) return null;
  const minuteBucket = iso(Math.floor(ready / MINUTE_MS) * MINUTE_MS);
  const expiryByDay = new Map<string, typeof market.expiries>();
  for (const expiry of market.expiries) {
    const ms = expiry.expiryDate.getTime();
    if (!Number.isFinite(ms) || day(ms) < tradeDate) continue;
    const expiryDay = day(ms);
    expiryByDay.set(expiryDay, [...(expiryByDay.get(expiryDay) ?? []), expiry]);
  }
  const expiryDays = [...expiryByDay].sort(([a], [b]) => a.localeCompare(b));
  const config = niftyC3 ? NIFTY_C3_LEG : mode ? MASTER_V3_LEGS[market.symbol as keyof typeof MASTER_V3_LEGS] : null;
  const selected = config ? expiryDays.find(([expiry]) => {
    const dte = (Date.parse(expiry) - Date.parse(tradeDate)) / (24 * 60 * MINUTE_MS);
    return dte >= config.minDte && dte <= config.maxDte;
  }) : undefined;
  const regular = selected?.[1].filter(expiry => expiry.expiry && expiry.expiry !== "Monthly") ?? [];
  const selectedBooks = regular.length ? regular : (selected?.[1] ?? []).filter(expiry => expiry.expiry === "Monthly");
  const exp = config ? (selectedBooks.length === 1 ? selectedBooks : [])
    : expiryDays.slice(0, 2).flatMap(([, candidates]) => candidates.length === 1 ? candidates : []);
  const spotPacket = stamp(capture.spot?.packetAt ?? null);
  const spotReceipt = stamp(capture.spot?.receivedAt ?? null);
  const spotClockVerified = [spotPacket, spotReceipt].every(Number.isFinite) &&
    spotReceipt >= start && spotReceipt <= ready && day(spotPacket) === tradeDate &&
    spotPacket <= spotReceipt + H1_RECEIPT_CLOCK_MAX_SKEW_MS && spotPacket <= ready &&
    ready - spotPacket <= H1_RECEIPT_CLOCK_MAX_LAG_MS;
  const options = exp.flatMap(e => {
    const expiry = day(e.expiryDate.getTime());
    // Match H1's identity and fail closed on duplicate rows. Bound by contract
    // count in addition to distance so even a malformed chain cannot grow writes.
    return [e.ceStrikes, e.peStrikes].flatMap((legs, ix) => {
      const expectedSide = ix === 0 ? "CE" : "PE";
      if (config && expectedSide !== config.side) return [];
      const counts = new Map<string, number>();
      for (const leg of legs) {
        const id = `${leg.optionType}/${leg.strike}`;
        counts.set(id, (counts.get(id) ?? 0) + 1);
      }
      const maxDistance = config ? config.strikeStep * 5 : MAX_STRIKE_DISTANCE;
      return legs.filter(leg => Number.isFinite(leg.strike) && leg.strike > 0 && Math.abs(leg.strike - market.atmStrike) <= maxDistance)
        .sort((a, b) => a.strike - b.strike).slice(0, 11).flatMap(leg => {
          const side = leg.optionType;
          if (side !== expectedSide) return [];
          const contract = key(expiry, leg.strike, side);
          const evidence = config ? capture.masterV3Legs.get(`${e.expiry}/${contract}`) : capture.legs.get(contract);
          const lastTradeAt = evidence?.lastTradeAt ?? null;
          const legacy = premiumRecordStatus({ verdict: truthVerdict, quoteTimestamp: lastTradeAt, now: new Date(start),
            expiry, legExpiry: leg.expiryDate, strike: leg.strike, ltp: leg.lastPrice });
          // The legacy validator checks time before contract/price. Recheck
          // identity and price separately so an early-time reject cannot mask either.
          const identity = premiumRecordStatus({ verdict: truthVerdict,
            quoteTimestamp: Number.isFinite(stamp(lastTradeAt)) ? iso(ready) : null,
            now: new Date(ready), expiry, legExpiry: leg.expiryDate, strike: leg.strike, ltp: leg.lastPrice });
          const bid = positive(leg.bid), ask = positive(leg.ask), ltp = positive(leg.lastPrice);
          const reject = counts.get(`${side}/${leg.strike}`)! > 1 ? "DIAGNOSTIC_DUPLICATE_CONTRACT"
            : identity !== "RESEARCH_ELIGIBLE" ? identity
            : bid === null || ask === null || ask < bid ? "DIAGNOSTIC_INVALID_BOOK" : null;
          const result = reject ? { status: reject, usableAt: null }
            : classifyH1ReceiptClock(capture.startedAt, capture.readyAt!, evidence, legacy);
          const packet = stamp(evidence?.packetAt ?? null);
          return [{ expiry, strike: leg.strike, side, bid, ask, ltp, iv: positive(leg.iv),
            packetAt: evidence?.packetAt ?? null, lastTradeAt, receivedAt: evidence?.receivedAt ?? null,
            ...(config ? { bidQty: evidence?.bidQty ?? null, askQty: evidence?.askQty ?? null, lotSize: evidence?.lotSize ?? null } : {}),
            legacy, ...result, spotToOptionPacketGapMs: spotClockVerified && Number.isFinite(packet) ? Math.abs(packet - spotPacket) : null }];
        });
    });
  });
  return {
    version: config ? MASTER_V3_RECEIPT_CLOCK_SHADOW : H1_RECEIPT_CLOCK_SHADOW,
    memoryKey: `${niftyC3 ? "NIFTY_C3" : market.symbol}/${minuteBucket}`, tradeDate, minuteBucket,
    ...(niftyC3 ? { variant: "CE_C3_PM_VWAP_CW50" as const } : {}),
    ...(niftyC3 && capture.indexFetchCompletedAt ? { indexFetchCompletedAt: capture.indexFetchCompletedAt } : {}),
    ...(config ? { selectedExpiry: exp.length ? selected?.[0] : null, side: config.side } : {}),
    symbol: market.symbol, snapshotId: market.snapshotId, truthVerdict,
    collectionStartedAt: capture.startedAt, snapshotReadyAt: capture.readyAt,
    spot: { price: market.spot, pdh: positive(market.pdh), pdl: positive(market.pdl), vix: positive(market.vix), ...capture.spot, clockVerified: spotClockVerified },
    options,
  };
}

/** One exact paper-fill mark available to the recorder by the supplied cutoff. */
export function masterV3ReceiptLegAt(
  frame: NonNullable<ReturnType<typeof buildH1ReceiptClockShadow>>,
  cutoffAt: string, expiry: string, strike: number, side: Side, action: "BUY" | "SELL",
) {
  const cutoff = stamp(cutoffAt), start = stamp(frame.collectionStartedAt), ready = stamp(frame.snapshotReadyAt);
  const spot = stamp(frame.spot.packetAt ?? null);
  const spotReceipt = stamp(frame.spot.receivedAt ?? null);
  if (frame.version !== MASTER_V3_RECEIPT_CLOCK_SHADOW || frame.truthVerdict !== "TRUE" ||
      frame.side !== side || frame.selectedExpiry !== expiry ||
      ![cutoff, start, ready, spot, spotReceipt].every(Number.isFinite) ||
      !frame.spot.clockVerified || cutoff < ready || spotReceipt < start || spotReceipt > ready ||
      day(cutoff) !== frame.tradeDate || day(spot) !== frame.tradeDate ||
      spot > ready || spot > spotReceipt + H1_RECEIPT_CLOCK_MAX_SKEW_MS ||
      cutoff - spot > H1_RECEIPT_CLOCK_MAX_LAG_MS) return null;
  const legs = frame.options.filter(leg => leg.expiry === expiry && leg.strike === strike && leg.side === side);
  if (legs.length !== 1) return null;
  const [leg] = legs;
  const verified = classifyH1ReceiptClock(frame.collectionStartedAt, frame.snapshotReadyAt, leg, leg.legacy);
  const packet = stamp(leg.packetAt), trade = stamp(leg.lastTradeAt);
  const price = action === "BUY" ? leg.ask : leg.bid;
  const quantity = action === "BUY" ? leg.askQty : leg.bidQty;
  const lotSize = leg.lotSize;
  if (leg.status !== "SHADOW_TIMING_ELIGIBLE" || verified.status !== leg.status ||
      verified.usableAt !== leg.usableAt || stamp(verified.usableAt) > cutoff ||
      Math.abs(packet - spot) > MAX_SPOT_OPTION_PACKET_GAP_MS ||
      cutoff - Math.min(packet, trade) > H1_RECEIPT_CLOCK_MAX_LAG_MS ||
      leg.bid == null || leg.ask == null || !positive(leg.bid) || !positive(leg.ask) || leg.ask < leg.bid ||
      price == null || !positive(price) || quantity == null || lotSize == null ||
      !Number.isSafeInteger(quantity) || !Number.isSafeInteger(lotSize) || lotSize <= 0 || quantity < lotSize) return null;
  return { price, quantity, lotSize, packetAt: leg.packetAt, receivedAt: leg.receivedAt, cutoffAt };
}

/**
 * Archived records are replay evidence only at or after both the persisted
 * record's availability and the full frame's availability. The minute is
 * an index, never an execution cutoff. Do not replace a missing strike.
 */
export function h1ReceiptClockPairAt(
  frame: NonNullable<ReturnType<typeof buildH1ReceiptClockShadow>>,
  persistedAt: string, asOf: string, expiry: string, strike: number,
) {
  const persisted = stamp(persistedAt), cutoff = stamp(asOf), ready = stamp(frame.snapshotReadyAt);
  const spotPacket = stamp(frame.spot.packetAt ?? null);
  if (frame.version !== H1_RECEIPT_CLOCK_SHADOW || frame.truthVerdict !== "TRUE" ||
      ![persisted, cutoff, ready, spotPacket].every(Number.isFinite) ||
      persisted < ready || cutoff < persisted || !frame.spot.clockVerified ||
      day(cutoff) !== frame.tradeDate || spotPacket > cutoff || cutoff - spotPacket > H1_RECEIPT_CLOCK_MAX_LAG_MS) return null;
  const legs = frame.options.filter(leg => leg.expiry === expiry && leg.strike === strike);
  const ce = legs.find(leg => leg.side === "CE"), pe = legs.find(leg => leg.side === "PE");
  if (legs.length !== 2 || !ce || !pe ||
      [ce, pe].some(leg => leg.status !== "SHADOW_TIMING_ELIGIBLE" ||
        !Number.isFinite(stamp(leg.usableAt)) || stamp(leg.usableAt) > cutoff ||
        !Number.isFinite(stamp(leg.packetAt)) || !Number.isFinite(stamp(leg.lastTradeAt)) ||
        Math.abs(stamp(leg.packetAt) - spotPacket) > MAX_SPOT_OPTION_PACKET_GAP_MS ||
        cutoff - Math.min(stamp(leg.packetAt), stamp(leg.lastTradeAt)) > H1_RECEIPT_CLOCK_MAX_LAG_MS)) return null;
  return { ce, pe, asOf, persistedAt, snapshotReadyAt: frame.snapshotReadyAt };
}
