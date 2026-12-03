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
