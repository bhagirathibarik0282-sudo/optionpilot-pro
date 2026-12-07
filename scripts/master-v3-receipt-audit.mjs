import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { parseArgs } from "node:util";
import { MASTER_V3_RECEIPT_CLOCK_SHADOW, masterV3ReceiptLegAt } from "../h1-receipt-clock-shadow.ts";

const MASTER_V3_MAX_QUOTE_AGE_MS = 30_000;

function isFreshAt(timestamp, cutoff) {
  const age = cutoff - Date.parse(timestamp ?? "");
  return age >= 0 && age <= MASTER_V3_MAX_QUOTE_AGE_MS;
}

function countArchivedCacheMarks(frame) {
  const cache = frame.websocketDepthAtReady;
  if (cache?.source !== "KITE_WEBSOCKET_FULL" || cache.cutoffAt !== frame.snapshotReadyAt ||
      cache.requestedContracts !== frame.options.length || !Array.isArray(cache.marks)) return 0;
  const cutoff = Date.parse(frame.snapshotReadyAt);
  const fresh = quote => {
    const age = cutoff - Date.parse(quote?.observedAt ?? "");
    const receiptAge = cutoff - Date.parse(quote?.receivedAt ?? "");
    return Math.abs(age) <= MASTER_V3_MAX_QUOTE_AGE_MS &&
      receiptAge >= 0 && receiptAge <= MASTER_V3_MAX_QUOTE_AGE_MS;
  };
  if (!Number.isFinite(cache.spot?.price) || cache.spot.price <= 0 || !fresh(cache.spot)) return 0;
  const identity = (expiry, strike, side) => JSON.stringify([expiry, strike, side]);
  const requested = new Set(frame.options.map(leg => identity(leg.expiry, leg.strike, leg.side)));
  const counts = new Map();
  for (const mark of cache.marks) {
    if (!mark) continue;
    const key = identity(mark.expiryDate, mark.strike, mark.side);
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  return cache.marks.filter(mark => mark &&
    mark.source === "LIVE_RUNTIME_EXACT" && mark.symbol === frame.symbol &&
    mark.expiryDate === frame.selectedExpiry && mark.side === frame.side &&
    requested.has(identity(mark.expiryDate, mark.strike, mark.side)) &&
    counts.get(identity(mark.expiryDate, mark.strike, mark.side)) === 1 &&
    Number.isSafeInteger(mark.instrumentToken) && mark.instrumentToken > 0 &&
    Number.isFinite(mark.bid) && mark.bid > 0 && Number.isFinite(mark.ask) && mark.ask > mark.bid &&
    [mark.lotQuantity, mark.bidQty, mark.askQty].every(Number.isSafeInteger) &&
    mark.lotQuantity > 0 && mark.bidQty >= mark.lotQuantity && mark.askQty >= mark.lotQuantity &&
    fresh(mark) && Date.parse(mark.observedAt) <= Date.parse(mark.receivedAt) &&
    Math.abs(Date.parse(mark.observedAt) - Date.parse(cache.spot.observedAt)) <= 15_000
  ).length;
}

export function auditMasterV3Receipts(archive) {
  if (!Array.isArray(archive?.researchMemories) || !/^\d{4}-\d{2}-\d{2}$/.test(archive.tradingDate ?? "")) {
    throw new Error("Expected an OptionPilot EOD archive with tradingDate and researchMemories");
  }
  const byIndex = {};
  let niftyC3;
  for (const lane of ["NIFTY", "SENSEX", "NIFTY_C3"]) {
    const isC3 = lane === "NIFTY_C3";
    const symbol = isC3 ? "NIFTY" : lane;
    const counts = { frames: 0, duplicateMinutes: 0, optionMarks: 0, usableAskMarks: 0, usableBidMarks: 0, freshTwoSidedMarks: 0, statusCounts: {} };
    const websocketDepth = { sampledFrames: 0, framesWithValidMarks: 0, validMarks: 0 };
    const minutes = new Set();
    for (const record of archive.researchMemories) {
      const frame = record?.payload;
      if (record?.kind !== MASTER_V3_RECEIPT_CLOCK_SHADOW || frame?.version !== record.kind ||
          frame.symbol !== symbol || isC3 !== (frame.variant === "CE_C3_PM_VWAP_CW50") ||
          frame.tradeDate !== archive.tradingDate ||
          typeof frame.minuteBucket !== "string" || !Array.isArray(frame.options) || !frame.spot) continue;
      if (minutes.has(frame.minuteBucket)) {
        counts.duplicateMinutes++;
        continue;
      }
      minutes.add(frame.minuteBucket);
      counts.frames++;
      if (frame.websocketDepthAtReady != null) {
        websocketDepth.sampledFrames++;
        const marks = countArchivedCacheMarks(frame);
        if (marks > 0) websocketDepth.framesWithValidMarks++;
        websocketDepth.validMarks += marks;
      }
      for (const leg of frame.options) {
        counts.optionMarks++;
        const status = leg.status || "MISSING_STATUS";
        counts.statusCounts[status] = (counts.statusCounts[status] ?? 0) + 1;
        const available = action => masterV3ReceiptLegAt(
          frame, frame.snapshotReadyAt, leg.expiry, leg.strike, leg.side, action,
        );
        const ask = available("BUY");
        const bid = available("SELL");
        if (ask) counts.usableAskMarks++;
        if (bid) counts.usableBidMarks++;
        const cutoff = Date.parse(frame.snapshotReadyAt);
        if (ask && bid && [frame.spot.packetAt, leg.packetAt, leg.lastTradeAt]
          .every(timestamp => isFreshAt(timestamp, cutoff))) counts.freshTwoSidedMarks++;
      }
    }
    const laneResult = { ...counts, websocketDepth };
    if (isC3) niftyC3 = laneResult;
    else byIndex[symbol] = laneResult;
  }
  return {
    tradingDate: archive.tradingDate,
    cutoff: "RECORDER_SNAPSHOT_READY_TIME",
    quoteEvidenceBothIndices: Object.values(byIndex).every(counts =>
      counts.duplicateMinutes === 0 && counts.usableAskMarks > 0 && counts.usableBidMarks > 0),
    strict30sEvidenceBothIndices: Object.values(byIndex).every(counts =>
      counts.duplicateMinutes === 0 && counts.freshTwoSidedMarks > 0),
    websocketDepthEvidenceBothIndices: Object.values(byIndex).every(counts =>
      counts.duplicateMinutes === 0 && counts.websocketDepth.validMarks > 0),
    niftyC3,
    strict30sNiftyC3Evidence: niftyC3.duplicateMinutes === 0 && niftyC3.freshTwoSidedMarks > 0,
    byIndex,
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const { values, positionals } = parseArgs({
      args: process.argv.slice(2),
      options: {
        "nifty-c3": { type: "boolean" },
        "websocket-depth": { type: "boolean" },
        index: { type: "string" },
      },
      allowPositionals: true,
    });
    const checkDepth = values["websocket-depth"];
    const checkC3 = values["nifty-c3"];
    const index = values.index;
    if (positionals.length !== 1 || (checkDepth && checkC3) ||
        (index !== undefined && (!checkDepth || !["NIFTY", "SENSEX"].includes(index)))) {
      throw new Error("Usage: node --import tsx scripts/master-v3-receipt-audit.mjs <EOD archive.json> [--nifty-c3 | --websocket-depth [--index NIFTY|SENSEX]]");
    }
    const result = auditMasterV3Receipts(JSON.parse(readFileSync(positionals[0], "utf8")));
    let passed = result.strict30sEvidenceBothIndices;
    if (checkDepth && index) {
      const counts = result.byIndex[index];
      passed = counts.duplicateMinutes === 0 && counts.websocketDepth.validMarks > 0;
      result.websocketDepthCheck = { index, passed };
    } else if (checkDepth) {
      passed = result.websocketDepthEvidenceBothIndices;
    } else if (checkC3) {
      passed = result.strict30sNiftyC3Evidence;
    }
    console.log(JSON.stringify(result, null, 2));
    if (!passed) process.exitCode = 1;
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
