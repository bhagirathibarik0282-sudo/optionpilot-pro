# NIFTY recorder receipt clock: one-session shadow pilot

The existing recorder uses the start of index collection for validation and its
minute key. A valid option packet can arrive later in that same collection.
The shadow path stamps each successful Kite quote body after parsing and never
changes the V1 writer or its 5-second future and 60-second stale guards.

Set `OPTIONPILOT_H1_RECEIPT_CLOCK_PILOT_DATE=YYYY-MM-DD` **only after approval**
for one observed Indian cash session. Unset or a different day means no pilot
writes. No new broker request, schedule, order, migration, or historical rewrite.
Only NIFTY, regular market hours, nearest two recorded expiries, ATM ±5 strikes
(at the 50-point grid); one immutable write per ready-minute (max 375 frames).
Each frame is stored through the existing research log and appears in
`researchMemories` in the EOD archive for that date. This pilot is not wired to
dashboard, Telegram, live selection, or money. No ongoing enablement is needed.

For each sample, keep collection start, packet source time, last trade time,
batch receipt, full collection ready time, per-leg usable time and the archived
row's `created_at` distinct. Never substitute last-trade time for the depth
packet or shift either timestamp to the old bucket. Only use exact
expiry/strike pairs. `h1ReceiptClockPairAt` rejects pairs unavailable by the
requested instant (including before the archive row's persisted time), and
fails closed on missing/stale spot or quotes or spot and option packets more
than 15 seconds apart. It never claims execution or exchange-synchronous data.

Acceptance before considering promotion: verify the configured one-session
archive contains the pilot kind, count all eligible, stale, missing-clock and
future-clock rows, inspect at least one delayed quote and one minute-boundary
crossing, verify held/failed/quiet fixed-contract joins by actual availability,
and inspect quote/spot alignment. Do not promote or rewrite the 13-session
historical results based on simulated receipt times or this pilot alone.

## Master V3 quote timing

`OPTIONPILOT_MASTER_V3_RECEIPT_PILOT_DATE=YYYY-MM-DD` enables a separate, date-scoped capture for NIFTY PE (3–7 calendar DTE) and SENSEX CE (3–8 calendar DTE). It uses the nearest expiry in each band and up to 11 strikes per index within five strike steps of ATM. The capture uses responses already fetched by the recorder. Its EOD `researchMemories` records have kind `MASTER_V3_RECEIPT_CLOCK_SHADOW_V1` and a per-index, per-ready-minute key.

Run `node --import tsx scripts/master-v3-receipt-audit.mjs optionpilot-eod-YYYY-MM-DD.json` on the pilot archive. This reports eligible one-lot ask and bid marks at recorder snapshot readiness for each index, along with missing or diagnostic records. PostgreSQL `created_at` records the archive row's transaction start. Check future strategy decision timestamps against the fixed contract, quote source time, receipt time and snapshot readiness. The receipt pilot collects these inputs without generating strategy decisions, alerts or orders.

When Kite FULL WebSocket data is available, the Shadow frame may also contain
`websocketDepthAtReady`. It includes only exact contracts with one lot on both
sides. The quote source clock must be within 30 seconds of recorder readiness,
and the packet must have been received by that cutoff. Run the same script
with `--websocket-depth` to require validated cached marks for both core
indices. A passing depth audit verifies quote evidence. A PAPER fill requires
closed signal inputs, the decision timestamp and cost reconciliation.

## NIFTY afternoon C3 quote evidence

`OPTIONPILOT_NIFTY_C3_RECEIPT_PILOT_DATE=YYYY-MM-DD` captures NIFTY CE receipt and depth evidence for the nearest recorded expiry in 3–7 calendar DTE from 13:00 through the 15:15 IST exit minute. It uses the existing quote fetches and archive kind, with its own `NIFTY_C3` keys so it can coexist with the NIFTY PE pilot. Run the existing audit with `--nifty-c3` after the archive path. Signal and paper-execution evidence require the separate C3 worker and ledger.
