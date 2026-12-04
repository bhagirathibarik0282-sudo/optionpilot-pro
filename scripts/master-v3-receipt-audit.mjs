import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { MASTER_V3_RECEIPT_CLOCK_SHADOW, masterV3ReceiptLegAt } from "../h1-receipt-clock-shadow.ts";

export function auditMasterV3Receipts(archive) {
  if (!Array.isArray(archive?.researchMemories) || !/^\d{4}-\d{2}-\d{2}$/.test(archive.tradingDate ?? "")) {
    throw new Error("Expected an OptionPilot EOD archive with tradingDate and researchMemories");
  }
  const byIndex = {};
  for (const symbol of ["NIFTY", "SENSEX"]) {
    const counts = { frames: 0, duplicateMinutes: 0, optionMarks: 0, usableAskMarks: 0, usableBidMarks: 0, statusCounts: {} };
    const minutes = new Set();
    for (const record of archive.researchMemories) {
      const frame = record?.payload;
      if (record?.kind !== MASTER_V3_RECEIPT_CLOCK_SHADOW || frame?.version !== record.kind ||
          frame.symbol !== symbol || frame.tradeDate !== archive.tradingDate ||
          typeof frame.minuteBucket !== "string" || !Array.isArray(frame.options) || !frame.spot) continue;
      if (minutes.has(frame.minuteBucket)) {
        counts.duplicateMinutes++;
        continue;
      }
      minutes.add(frame.minuteBucket);
      counts.frames++;
      for (const leg of frame.options) {
        counts.optionMarks++;
        const status = leg.status || "MISSING_STATUS";
        counts.statusCounts[status] = (counts.statusCounts[status] ?? 0) + 1;
        const available = action => masterV3ReceiptLegAt(
          frame, record.created_at, record.created_at, leg.expiry, leg.strike, leg.side, action,
        );
        if (available("BUY")) counts.usableAskMarks++;
        if (available("SELL")) counts.usableBidMarks++;
      }
    }
    byIndex[symbol] = counts;
  }
  return {
    tradingDate: archive.tradingDate,
    cutoff: "ARCHIVE_PERSISTENCE_TIME",
    quoteEvidenceBothIndices: Object.values(byIndex).every(counts =>
      counts.duplicateMinutes === 0 && counts.usableAskMarks > 0 && counts.usableBidMarks > 0),
    byIndex,
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    if (!process.argv[2]) throw new Error("Usage: node --import tsx scripts/master-v3-receipt-audit.mjs <EOD archive.json>");
    const result = auditMasterV3Receipts(JSON.parse(readFileSync(process.argv[2], "utf8")));
    console.log(JSON.stringify(result, null, 2));
    if (!result.quoteEvidenceBothIndices) process.exitCode = 1;
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
