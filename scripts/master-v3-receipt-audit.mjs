import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { MASTER_V3_RECEIPT_CLOCK_SHADOW, masterV3ReceiptLegAt } from "../h1-receipt-clock-shadow.ts";

const MASTER_V3_MAX_QUOTE_AGE_MS = 30_000;

function isFreshAt(timestamp, cutoff) {
  const age = cutoff - Date.parse(timestamp ?? "");
  return age >= 0 && age <= MASTER_V3_MAX_QUOTE_AGE_MS;
}

function timingSummary(samples) {
  if (!samples.length) return null;
  const sorted = samples.toSorted((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  const medianMs = sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
  return { minMs: sorted[0], medianMs, maxMs: sorted.at(-1) };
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
    const quoteToNiftyCompletion = [];
    const niftyCompletionToReady = [];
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
      const cutoff = Date.parse(frame.snapshotReadyAt);
      if (isC3 && frame.indexFetchCompletedAt) {
        const start = Date.parse(frame.collectionStartedAt);
        const completed = Date.parse(frame.indexFetchCompletedAt.NIFTY);
        const slowestIndex = Math.max(completed, Date.parse(frame.indexFetchCompletedAt.BANKNIFTY),
          Date.parse(frame.indexFetchCompletedAt.SENSEX));
        if (completed >= start && slowestIndex <= cutoff) {
          niftyCompletionToReady.push(cutoff - completed);
          const receipts = frame.options.map(leg => Date.parse(leg.receivedAt)).filter(at => at >= start && at <= completed);
          if (receipts.length) quoteToNiftyCompletion.push(completed - Math.max(...receipts));
        }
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
        if (ask && bid && [frame.spot.packetAt, leg.packetAt, leg.lastTradeAt]
          .every(timestamp => isFreshAt(timestamp, cutoff))) counts.freshTwoSidedMarks++;
      }
    }
    if (isC3) {
      niftyC3 = {
        ...counts,
        indexTiming: {
          framesWithIndexTiming: niftyCompletionToReady.length,
          framesWithQuoteTiming: quoteToNiftyCompletion.length,
          lastQuoteReceiptToNiftyCompletion: timingSummary(quoteToNiftyCompletion),
          niftyCompletionToSnapshotReady: timingSummary(niftyCompletionToReady),
        },
      };
    } else byIndex[symbol] = counts;
  }
  return {
    tradingDate: archive.tradingDate,
    cutoff: "RECORDER_SNAPSHOT_READY_TIME",
    quoteEvidenceBothIndices: Object.values(byIndex).every(counts =>
      counts.duplicateMinutes === 0 && counts.usableAskMarks > 0 && counts.usableBidMarks > 0),
    strict30sEvidenceBothIndices: Object.values(byIndex).every(counts =>
      counts.duplicateMinutes === 0 && counts.freshTwoSidedMarks > 0),
    niftyC3,
    strict30sNiftyC3Evidence: niftyC3.duplicateMinutes === 0 && niftyC3.freshTwoSidedMarks > 0,
    byIndex,
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    if (!process.argv[2]) throw new Error("Usage: node --import tsx scripts/master-v3-receipt-audit.mjs <EOD archive.json>");
    const result = auditMasterV3Receipts(JSON.parse(readFileSync(process.argv[2], "utf8")));
    console.log(JSON.stringify(result, null, 2));
    const passed = process.argv[3] === "--nifty-c3" ? result.strict30sNiftyC3Evidence : result.strict30sEvidenceBothIndices;
    if (!passed) process.exitCode = 1;
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
