import { DASHBOARD_WATCH_OI_KIND } from './dashboard-watch-oi.js';
import pg from "pg";
import { withStartupDatabaseClient } from "./db-startup-query.js";
import { ensureFiiDiiSchema } from "./fii-dii-store.js";

const { Pool } = pg;

let pool: InstanceType<typeof Pool> | null = null;
let poolInitAttempted = false;

function getPool(): InstanceType<typeof Pool> | null {
  const url = process.env.DATABASE_URL?.trim();
  if (!url) return null;
  if (pool) return pool;
  if (poolInitAttempted) return null;
  poolInitAttempted = true;
  try {
    const isLocal = /localhost|127\.0\.0\.1/.test(url);
    pool = new Pool({
      connectionString: url,
      max: 5,
      connectionTimeoutMillis: 5000,
      ssl: isLocal ? undefined : { rejectUnauthorized: false },
    });
    pool.on("error", (err: Error) => {
      console.error("[DB] idle client error (pool stays usable):", err.message);
    });
  } catch (err) {
    console.error("[DB] failed to construct connection pool -- persistence disabled for this run:", err instanceof Error ? err.message : err);
    pool = null;
  }
  return pool;
}

// Reserve a small pool only for H1 normalized writes. The dashboard/research
// pool remains unchanged; no fallback to its congested queue is allowed.
let recorderPool: InstanceType<typeof Pool> | null = null;
function getRecorderPool(): InstanceType<typeof Pool> | null {
  const url = process.env.DATABASE_URL?.trim();
  if (!url) return null;
  if (recorderPool) return recorderPool;
  try {
    const isLocal = /localhost|127\.0\.0\.1/.test(url);
    recorderPool = new Pool({
      connectionString: url,
      max: 2,
      connectionTimeoutMillis: 5000,
      application_name: "optionpilot-h1-recorder",
      ssl: isLocal ? undefined : { rejectUnauthorized: false },
    });
    recorderPool.on("error", (err: Error) => {
      console.error("[DB] H1 recorder idle client error:", err.message);
    });
    return recorderPool;
  } catch (err) {
    console.error("[DB] H1 recorder pool construction failed:", err instanceof Error ? err.message : String(err));
    return null;
  }
}

export interface MarketSnapshot1mRow {
  symbol: string;
  minuteBucket: string;
  snapshotId?: string | null;
  exchangeTimestamp?: string | null;
  backendTimestamp?: string | null;
  freshnessStatus?: string | null;
  spotLtp?: number | null;
  spotOpen?: number | null;
  spotHigh?: number | null;
  spotLow?: number | null;
  spotPrevClose?: number | null;
  vwap?: number | null;
  pdh?: number | null;
  pdl?: number | null;
  gapPercent?: number | null;
  futureLtp?: number | null;
  futureVwap?: number | null;
  futureOi?: number | null;
  futureOiChange?: number | null;
  futureVolume?: number | null;
  futureBasis?: number | null;
  indiaVix?: number | null;
  indiaVixChange?: number | null;
  calculationVersion?: string | null;
}

export interface OptionSnapshot1mRow {
  symbol: string;
  minuteBucket: string;
  snapshotId?: string | null;
  expiry: string;
  expiryBucket?: string | null;
  dte?: number | null;
  strike: number;
  optionType: "CE" | "PE";
  atmOffset?: number | null;
  isCandidate?: boolean;
  isWall?: boolean;
  ltp?: number | null;
  bid?: number | null;
  ask?: number | null;
  spread?: number | null;
  volume?: number | null;
  oi?: number | null;
  oiChange?: number | null;
  iv?: number | null;
  delta?: number | null;
  gamma?: number | null;
  vega?: number | null;
  theta?: number | null;
  intrinsic?: number | null;
  extrinsic?: number | null;
  dayHigh?: number | null;
  dayLow?: number | null;
  pdh?: number | null;
  pdl?: number | null;
  quoteTimestamp?: string | null;
  quoteAgeSeconds?: number | null;
  liquidityStatus?: string | null;
  validationStatus?: string | null;
  calculationVersion?: string | null;
}

export interface ChainState1mRow {
  symbol: string;
  minuteBucket: string;
  expiry: string;
  expiryBucket?: string | null;
  atmStrike?: number | null;
  fullChainOiPcr?: number | null;
  band7OiPcr?: number | null;
  volumePcr?: number | null;
  maxPain?: number | null;
  callWallStrike?: number | null;
  callWallOi?: number | null;
  callWallStrength?: number | null;
  callWallDistance?: number | null;
  callWallMigration?: number | null;
  putWallStrike?: number | null;
  putWallOi?: number | null;
  putWallStrength?: number | null;
  putWallDistance?: number | null;
  putWallMigration?: number | null;
  atmIv?: number | null;
  straddleLtp?: number | null;
  straddleChange?: number | null;
  validationStatus?: string | null;
  calculationVersion?: string | null;
}

export async function dbInit(): Promise<void> {
  const p = getPool();
  if (!p) {
    console.log("[DB] DATABASE_URL not set -- persistence disabled, running in-memory only (same behavior as before this file existed)");
    return;
  }
  try {
    await withStartupDatabaseClient(p, client => client.query(`
      CREATE TABLE IF NOT EXISTS app_state_log (
        id BIGSERIAL PRIMARY KEY,
        kind TEXT NOT NULL,
        payload JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
      );
      CREATE INDEX IF NOT EXISTS idx_app_state_log_kind_created ON app_state_log (kind, created_at DESC);

      CREATE TABLE IF NOT EXISTS market_snapshot_1m (
        id BIGSERIAL PRIMARY KEY,
        symbol TEXT NOT NULL,
        minute_bucket TIMESTAMPTZ NOT NULL,
        snapshot_id TEXT,
        exchange_timestamp TIMESTAMPTZ,
        backend_timestamp TIMESTAMPTZ,
        recorded_at TIMESTAMPTZ,
        freshness_status TEXT,
        spot_ltp DOUBLE PRECISION,
        spot_open DOUBLE PRECISION,
        spot_high DOUBLE PRECISION,
        spot_low DOUBLE PRECISION,
        spot_prev_close DOUBLE PRECISION,
        vwap DOUBLE PRECISION,
        pdh DOUBLE PRECISION,
        pdl DOUBLE PRECISION,
        gap_percent DOUBLE PRECISION,
        future_ltp DOUBLE PRECISION,
        future_vwap DOUBLE PRECISION,
        future_oi BIGINT,
        future_oi_change BIGINT,
        future_volume BIGINT,
        future_basis DOUBLE PRECISION,
        india_vix DOUBLE PRECISION,
        india_vix_change DOUBLE PRECISION,
        calculation_version TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE(symbol, minute_bucket)
      );
      ALTER TABLE market_snapshot_1m ADD COLUMN IF NOT EXISTS recorded_at TIMESTAMPTZ;
      CREATE INDEX IF NOT EXISTS idx_market_snapshot_1m_symbol_time ON market_snapshot_1m (symbol, minute_bucket DESC);

      CREATE TABLE IF NOT EXISTS option_snapshot_1m (
        id BIGSERIAL PRIMARY KEY,
        symbol TEXT NOT NULL,
        minute_bucket TIMESTAMPTZ NOT NULL,
        snapshot_id TEXT,
        expiry DATE NOT NULL,
        expiry_bucket TEXT,
        dte SMALLINT,
        strike INTEGER NOT NULL,
        option_type CHAR(2) NOT NULL,
        atm_offset SMALLINT,
        is_candidate BOOLEAN NOT NULL DEFAULT false,
        is_wall BOOLEAN NOT NULL DEFAULT false,
        ltp DOUBLE PRECISION,
        bid DOUBLE PRECISION,
        ask DOUBLE PRECISION,
        spread DOUBLE PRECISION,
        volume BIGINT,
        oi BIGINT,
        oi_change BIGINT,
        derived_oi_change BIGINT,
        derived_oi_change_source TEXT,
        derived_oi_change_gap_seconds INTEGER,
        iv DOUBLE PRECISION,
        delta DOUBLE PRECISION,
        gamma DOUBLE PRECISION,
        vega DOUBLE PRECISION,
        theta DOUBLE PRECISION,
        intrinsic DOUBLE PRECISION,
        extrinsic DOUBLE PRECISION,
        day_high DOUBLE PRECISION,
        day_low DOUBLE PRECISION,
        pdh DOUBLE PRECISION,
        pdl DOUBLE PRECISION,
        quote_timestamp TIMESTAMPTZ,
        quote_age_seconds INTEGER,
        liquidity_status TEXT,
        validation_status TEXT,
        calculation_version TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        recorded_at TIMESTAMPTZ,
        UNIQUE(symbol, minute_bucket, expiry, strike, option_type)
      );
      ALTER TABLE option_snapshot_1m
        ADD COLUMN IF NOT EXISTS recorded_at TIMESTAMPTZ,
        ADD COLUMN IF NOT EXISTS derived_oi_change BIGINT,
        ADD COLUMN IF NOT EXISTS derived_oi_change_source TEXT,
        ADD COLUMN IF NOT EXISTS derived_oi_change_gap_seconds INTEGER;
      CREATE INDEX IF NOT EXISTS idx_option_snapshot_1m_contract_time ON option_snapshot_1m (symbol, expiry, strike, option_type, minute_bucket DESC);
      CREATE INDEX IF NOT EXISTS idx_option_snapshot_1m_symbol_time ON option_snapshot_1m (symbol, minute_bucket DESC);

      CREATE TABLE IF NOT EXISTS chain_state_1m (
        id BIGSERIAL PRIMARY KEY,
        symbol TEXT NOT NULL,
        minute_bucket TIMESTAMPTZ NOT NULL,
        expiry DATE NOT NULL,
        expiry_bucket TEXT,
        atm_strike INTEGER,
        full_chain_oi_pcr DOUBLE PRECISION,
        band7_oi_pcr DOUBLE PRECISION,
        volume_pcr DOUBLE PRECISION,
        max_pain INTEGER,
        call_wall_strike INTEGER,
        call_wall_oi BIGINT,
        call_wall_strength DOUBLE PRECISION,
        call_wall_distance DOUBLE PRECISION,
        call_wall_migration INTEGER,
        put_wall_strike INTEGER,
        put_wall_oi BIGINT,
        put_wall_strength DOUBLE PRECISION,
        put_wall_distance DOUBLE PRECISION,
        put_wall_migration INTEGER,
        atm_iv DOUBLE PRECISION,
        straddle_ltp DOUBLE PRECISION,
        straddle_change DOUBLE PRECISION,
        validation_status TEXT,
        calculation_version TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE(symbol, expiry, minute_bucket)
      );
      CREATE INDEX IF NOT EXISTS idx_chain_state_1m_symbol_expiry_time ON chain_state_1m (symbol, expiry, minute_bucket DESC);

      CREATE TABLE IF NOT EXISTS timeframe_state (
        id BIGSERIAL PRIMARY KEY,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        block_start TIMESTAMPTZ NOT NULL,
        block_end TIMESTAMPTZ NOT NULL,
        direction TEXT,
        strength TEXT,
        transition TEXT,
        regime TEXT,
        data_quality TEXT,
        state_code TEXT,
        evidence_compact JSONB,
        conflict_compact JSONB,
        rule_version TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE(symbol, timeframe, block_end)
      );
      CREATE INDEX IF NOT EXISTS idx_timeframe_state_symbol_tf_time ON timeframe_state (symbol, timeframe, block_end DESC);

      CREATE TABLE IF NOT EXISTS candidate_history (
        id BIGSERIAL PRIMARY KEY,
        candidate_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        side CHAR(2),
        expiry DATE,
        strike INTEGER,
        dte SMALLINT,
        ltp DOUBLE PRECISION,
        iv DOUBLE PRECISION,
        delta DOUBLE PRECISION,
        gamma DOUBLE PRECISION,
        vega DOUBLE PRECISION,
        theta DOUBLE PRECISION,
        intrinsic DOUBLE PRECISION,
        extrinsic DOUBLE PRECISION,
        spread DOUBLE PRECISION,
        volume BIGINT,
        oi BIGINT,
        grade TEXT,
        status TEXT,
        reason_code TEXT,
        selection_version TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
      );
      CREATE INDEX IF NOT EXISTS idx_candidate_history_symbol_time ON candidate_history (symbol, observed_at DESC);

      CREATE TABLE IF NOT EXISTS trade_plan_history (
        id BIGSERIAL PRIMARY KEY,
        plan_id TEXT NOT NULL UNIQUE,
        candidate_id TEXT,
        symbol TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        tm_version TEXT,
        entry DOUBLE PRECISION,
        sl DOUBLE PRECISION,
        t1 DOUBLE PRECISION,
        t2 DOUBLE PRECISION,
        t3 DOUBLE PRECISION,
        estimated_lot_loss DOUBLE PRECISION,
        status TEXT
      );

      CREATE TABLE IF NOT EXISTS trade_event_history (
        id BIGSERIAL PRIMARY KEY,
        plan_id TEXT NOT NULL,
        event_at TIMESTAMPTZ NOT NULL,
        event_type TEXT NOT NULL,
        premium_ltp DOUBLE PRECISION,
        note_code TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
      );
      CREATE INDEX IF NOT EXISTS idx_trade_event_history_plan_time ON trade_event_history (plan_id, event_at DESC);
    `));
    try {
      await withStartupDatabaseClient(p, client => ensureFiiDiiSchema(client));
      console.log("[DB] FII/DII schema ready");
    } catch (err) {
      console.error("[DB] FII/DII schema init failed -- core persistence remains available:", err instanceof Error ? err.message : err);
    }
    console.log("[DB] connected, schema ready");
  } catch (err) {
    console.error("[DB] schema init incomplete -- existing persistence pool retained; reads/writes retain their own failure gates:", err instanceof Error ? err.message : err);
  }
}

export async function dbInsert(kind: string, payload: unknown): Promise<void> {
  const p = getPool();
  if (!p) return;
  try {
    await p.query("INSERT INTO app_state_log (kind, payload) VALUES ($1, $2::jsonb)", [kind, JSON.stringify(payload)]);
  } catch (err) {
    console.error(`[DB] insert failed for kind="${kind}" (in-memory state is unaffected, only this DB write was lost):`, err instanceof Error ? err.message : err);
  }
}

export async function dbLoadRecent<T>(kind: string, limit: number, startupOnly = false): Promise<T[]> {
  const p = getPool();
  if (!p) return [];
  try {
    const sql="SELECT payload FROM app_state_log WHERE kind = $1 ORDER BY created_at DESC LIMIT $2";
    const res = startupOnly
      ? await withStartupDatabaseClient(p, client => client.query(sql, [kind, limit]))
      : await p.query(sql, [kind, limit]);
    return res.rows.map((r: { payload: T }) => r.payload).reverse();
  } catch (err) {
    console.error(`[DB] load failed for kind="${kind}" (falling back to empty -- app starts as if no history existed):`, err instanceof Error ? err.message : err);
    return [];
  }
}

export async function dbUpsertMarketSnapshot1m(row: MarketSnapshot1mRow, requireWrite = false, recorderWrite = false): Promise<void> {
  const p = recorderWrite ? getRecorderPool() : getPool();
  if (!p) {
    if (requireWrite) throw new Error('Market snapshot pool unavailable');
    return;
  }
  try {
    // Prefer the whole H1 market row, which carries its evaluated truth status.
    // Never attach retained truth to a different Storage V3 snapshot. Storage
    // can insert standalone rows and invalidate its own rows; H1 can likewise
    // replace its own row with PARTIAL/null. Identical H1 retries retain their
    // original receipt proof. Changed rows receive a new write time.
    const result = await p.query(`
      INSERT INTO market_snapshot_1m (
        symbol, minute_bucket, snapshot_id, exchange_timestamp, backend_timestamp, freshness_status,
        spot_ltp, spot_open, spot_high, spot_low, spot_prev_close, vwap, pdh, pdl, gap_percent,
        future_ltp, future_vwap, future_oi, future_oi_change, future_volume, future_basis,
        india_vix, india_vix_change, calculation_version, recorded_at
      ) VALUES (
        $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,clock_timestamp()
      ) ON CONFLICT (symbol, minute_bucket) DO UPDATE SET
        snapshot_id=EXCLUDED.snapshot_id, exchange_timestamp=EXCLUDED.exchange_timestamp,
        backend_timestamp=EXCLUDED.backend_timestamp, freshness_status=EXCLUDED.freshness_status,
        spot_ltp=EXCLUDED.spot_ltp, spot_open=EXCLUDED.spot_open, spot_high=EXCLUDED.spot_high,
        spot_low=EXCLUDED.spot_low, spot_prev_close=EXCLUDED.spot_prev_close, vwap=EXCLUDED.vwap,
        pdh=EXCLUDED.pdh, pdl=EXCLUDED.pdl, gap_percent=EXCLUDED.gap_percent,
        future_ltp=EXCLUDED.future_ltp, future_vwap=EXCLUDED.future_vwap, future_oi=EXCLUDED.future_oi,
        future_oi_change=EXCLUDED.future_oi_change, future_volume=EXCLUDED.future_volume,
        future_basis=EXCLUDED.future_basis, india_vix=EXCLUDED.india_vix,
        india_vix_change=EXCLUDED.india_vix_change, calculation_version=EXCLUDED.calculation_version,
        recorded_at=CASE
          WHEN market_snapshot_1m.calculation_version = 'H1_RUNTIME_BRIDGE_V1'
           AND EXCLUDED.calculation_version = 'H1_RUNTIME_BRIDGE_V1'
           AND market_snapshot_1m.snapshot_id = EXCLUDED.snapshot_id
           AND market_snapshot_1m.recorded_at IS NOT NULL
           AND (to_jsonb(market_snapshot_1m) - ARRAY['id', 'created_at', 'recorded_at'])
               = (to_jsonb(EXCLUDED) - ARRAY['id', 'created_at', 'recorded_at'])
          THEN market_snapshot_1m.recorded_at
          ELSE clock_timestamp()
        END
      WHERE market_snapshot_1m.calculation_version IS DISTINCT FROM 'H1_RUNTIME_BRIDGE_V1'
         OR EXCLUDED.calculation_version IS DISTINCT FROM 'STORAGE_V3_PHASE1'
    `, [
      row.symbol,row.minuteBucket,row.snapshotId ?? null,row.exchangeTimestamp ?? null,row.backendTimestamp ?? null,row.freshnessStatus ?? null,
      row.spotLtp ?? null,row.spotOpen ?? null,row.spotHigh ?? null,row.spotLow ?? null,row.spotPrevClose ?? null,row.vwap ?? null,row.pdh ?? null,row.pdl ?? null,row.gapPercent ?? null,
      row.futureLtp ?? null,row.futureVwap ?? null,row.futureOi ?? null,row.futureOiChange ?? null,row.futureVolume ?? null,row.futureBasis ?? null,
      row.indiaVix ?? null,row.indiaVixChange ?? null,row.calculationVersion ?? null,
    ]);
    if (requireWrite && result.rowCount !== 1) throw new Error('Market snapshot not written');
  } catch (err) {
    if (recorderWrite) console.error("[DB] H1 market write diagnostic", { symbol: row.symbol, minute: row.minuteBucket, waiting: p.waitingCount, idle: p.idleCount, total: p.totalCount, reason: err instanceof Error ? err.message : String(err) });
    if (requireWrite) throw err;
    console.error("[DB] market_snapshot_1m upsert failed:", err instanceof Error ? err.message : err);
  }
}

export async function dbUpsertOptionSnapshot1m(row: OptionSnapshot1mRow): Promise<void> {
  const p = getPool();
  if (!p) return;
  try {
    // Match market_snapshot_1m precedence for this exact contract/minute.
    // Retain the whole evaluated H1 option row, not its ID on Storage values.
    // Same-source invalidation and standalone Storage contracts remain allowed;
    // mismatched/missing endpoints still fail the unchanged CAS snapshot guard.
    await p.query(`
      WITH prior AS (
        SELECT oi, minute_bucket
        FROM option_snapshot_1m
        WHERE symbol = $1
          AND expiry = $4::date
          AND strike = $7
          AND option_type = $8
          AND minute_bucket < $2::timestamptz
          AND (minute_bucket AT TIME ZONE 'Asia/Kolkata')::date = ($2::timestamptz AT TIME ZONE 'Asia/Kolkata')::date
          AND oi IS NOT NULL
        ORDER BY minute_bucket DESC
        LIMIT 1
      ), derived AS (
        SELECT
          CASE WHEN p.oi IS NOT NULL AND $17::bigint IS NOT NULL THEN $17::bigint - p.oi ELSE NULL END AS oi_delta,
          CASE WHEN p.oi IS NOT NULL AND $17::bigint IS NOT NULL THEN 'DERIVED_PREVIOUS_PERSISTED_SNAPSHOT'::text ELSE NULL END AS oi_delta_source,
          CASE WHEN p.minute_bucket IS NOT NULL AND $17::bigint IS NOT NULL
            THEN EXTRACT(EPOCH FROM ($2::timestamptz - p.minute_bucket))::integer
            ELSE NULL
          END AS oi_delta_gap_seconds
        FROM (SELECT 1) seed
        LEFT JOIN prior p ON TRUE
      )
      INSERT INTO option_snapshot_1m (
        symbol, minute_bucket, snapshot_id, expiry, expiry_bucket, dte, strike, option_type, atm_offset,
        is_candidate, is_wall, ltp, bid, ask, spread, volume, oi, oi_change,
        derived_oi_change, derived_oi_change_source, derived_oi_change_gap_seconds,
        iv, delta, gamma, vega, theta, intrinsic, extrinsic, day_high, day_low, pdh, pdl,
        quote_timestamp, quote_age_seconds, liquidity_status, validation_status, calculation_version, recorded_at
      )
      SELECT
        $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,
        derived.oi_delta,derived.oi_delta_source,derived.oi_delta_gap_seconds,
        $19,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31,$32,$33,$34,clock_timestamp()
      FROM derived
      ON CONFLICT (symbol, minute_bucket, expiry, strike, option_type) DO UPDATE SET
        recorded_at=CASE
          WHEN option_snapshot_1m.calculation_version = 'H1_RUNTIME_BRIDGE_V1'
           AND EXCLUDED.calculation_version = 'H1_RUNTIME_BRIDGE_V1'
           AND option_snapshot_1m.snapshot_id = EXCLUDED.snapshot_id
           AND option_snapshot_1m.recorded_at IS NOT NULL
           AND (to_jsonb(option_snapshot_1m) - ARRAY['id', 'created_at', 'recorded_at'])
               = (to_jsonb(EXCLUDED) - ARRAY['id', 'created_at', 'recorded_at'])
          THEN option_snapshot_1m.recorded_at
          ELSE clock_timestamp()
        END,
        snapshot_id=EXCLUDED.snapshot_id, expiry_bucket=EXCLUDED.expiry_bucket, dte=EXCLUDED.dte,
        atm_offset=EXCLUDED.atm_offset, is_candidate=EXCLUDED.is_candidate, is_wall=EXCLUDED.is_wall,
        ltp=EXCLUDED.ltp, bid=EXCLUDED.bid, ask=EXCLUDED.ask, spread=EXCLUDED.spread, volume=EXCLUDED.volume,
        oi=EXCLUDED.oi, oi_change=EXCLUDED.oi_change,
        derived_oi_change=EXCLUDED.derived_oi_change,
        derived_oi_change_source=EXCLUDED.derived_oi_change_source,
        derived_oi_change_gap_seconds=EXCLUDED.derived_oi_change_gap_seconds,
        iv=EXCLUDED.iv, delta=EXCLUDED.delta, gamma=EXCLUDED.gamma,
        vega=EXCLUDED.vega, theta=EXCLUDED.theta, intrinsic=EXCLUDED.intrinsic, extrinsic=EXCLUDED.extrinsic,
        day_high=EXCLUDED.day_high, day_low=EXCLUDED.day_low, pdh=EXCLUDED.pdh, pdl=EXCLUDED.pdl,
        quote_timestamp=EXCLUDED.quote_timestamp, quote_age_seconds=EXCLUDED.quote_age_seconds,
        liquidity_status=EXCLUDED.liquidity_status, validation_status=EXCLUDED.validation_status,
        calculation_version=EXCLUDED.calculation_version
      WHERE option_snapshot_1m.calculation_version IS DISTINCT FROM 'H1_RUNTIME_BRIDGE_V1'
         OR EXCLUDED.calculation_version IS DISTINCT FROM 'STORAGE_V3_PHASE1'
    `, [
      row.symbol,row.minuteBucket,row.snapshotId ?? null,row.expiry,row.expiryBucket ?? null,row.dte ?? null,row.strike,row.optionType,row.atmOffset ?? null,
      row.isCandidate ?? false,row.isWall ?? false,row.ltp ?? null,row.bid ?? null,row.ask ?? null,row.spread ?? null,row.volume ?? null,row.oi ?? null,row.oiChange ?? null,
      row.iv ?? null,row.delta ?? null,row.gamma ?? null,row.vega ?? null,row.theta ?? null,row.intrinsic ?? null,row.extrinsic ?? null,row.dayHigh ?? null,row.dayLow ?? null,
      row.pdh ?? null,row.pdl ?? null,row.quoteTimestamp ?? null,row.quoteAgeSeconds ?? null,row.liquidityStatus ?? null,row.validationStatus ?? null,row.calculationVersion ?? null,
    ]);
  } catch (err) {
    console.error("[DB] option_snapshot_1m upsert failed:", err instanceof Error ? err.message : err);
  }
}

/** One short, atomic statement per bounded contract batch on the shared five-client pool. */
export async function dbUpsertOptionSnapshots1m(rows: OptionSnapshot1mRow[], recorderWrite = false): Promise<{ written: number; failed: number }> {
  if (!rows.length) return { written: 0, failed: 0 };
  const pool = recorderWrite ? getRecorderPool() : getPool();
  if (!pool) {
    console.error("[DB] option snapshot pool unavailable", { failed: rows.length });
    return { written: 0, failed: rows.length };
  }
  let processed = 0;
  let written = 0;
  while (processed < rows.length) {
    const keys = new Set<string>();
    const minute = rows[processed].minuteBucket;
    let end = processed;
    while (end < rows.length && end - processed < 32 && rows[end].minuteBucket === minute) {
      const row = rows[end];
      const key = JSON.stringify([row.symbol, row.expiry, row.strike, row.optionType]);
      if (keys.has(key)) break;
      keys.add(key);
      end++;
    }
    const batch = rows.slice(processed, end).map(row => ({
      symbol: row.symbol,
      minute_bucket: row.minuteBucket,
      snapshot_id: row.snapshotId ?? null,
      expiry: row.expiry,
      expiry_bucket: row.expiryBucket ?? null,
      dte: row.dte ?? null,
      strike: row.strike,
      option_type: row.optionType,
      atm_offset: row.atmOffset ?? null,
      is_candidate: row.isCandidate ?? false,
      is_wall: row.isWall ?? false,
      ltp: row.ltp ?? null,
      bid: row.bid ?? null,
      ask: row.ask ?? null,
      spread: row.spread ?? null,
      volume: row.volume ?? null,
      oi: row.oi ?? null,
      oi_change: row.oiChange ?? null,
      iv: row.iv ?? null,
      delta: row.delta ?? null,
      gamma: row.gamma ?? null,
      vega: row.vega ?? null,
      theta: row.theta ?? null,
      intrinsic: row.intrinsic ?? null,
      extrinsic: row.extrinsic ?? null,
      day_high: row.dayHigh ?? null,
      day_low: row.dayLow ?? null,
      pdh: row.pdh ?? null,
      pdl: row.pdl ?? null,
      quote_timestamp: row.quoteTimestamp ?? null,
      quote_age_seconds: row.quoteAgeSeconds ?? null,
      liquidity_status: row.liquidityStatus ?? null,
      validation_status: row.validationStatus ?? null,
      calculation_version: row.calculationVersion ?? null,
    }));
    try {
      const result = await pool.query(`
      INSERT INTO option_snapshot_1m (
        symbol, minute_bucket, snapshot_id, expiry, expiry_bucket, dte, strike, option_type, atm_offset,
        is_candidate, is_wall, ltp, bid, ask, spread, volume, oi, oi_change,
        derived_oi_change, derived_oi_change_source, derived_oi_change_gap_seconds,
        iv, delta, gamma, vega, theta, intrinsic, extrinsic, day_high, day_low, pdh, pdl,
        quote_timestamp, quote_age_seconds, liquidity_status, validation_status, calculation_version, recorded_at
      )
      SELECT
        r.symbol,
        r.minute_bucket,
        r.snapshot_id,
        r.expiry,
        r.expiry_bucket,
        r.dte,
        r.strike,
        r.option_type,
        r.atm_offset,
        r.is_candidate,
        r.is_wall,
        r.ltp,
        r.bid,
        r.ask,
        r.spread,
        r.volume,
        r.oi,
        r.oi_change,
        r.oi - prior.oi,
        CASE WHEN r.oi IS NOT NULL AND prior.oi IS NOT NULL THEN 'DERIVED_PREVIOUS_PERSISTED_SNAPSHOT' END,
        CASE WHEN r.oi IS NOT NULL AND prior.oi IS NOT NULL THEN EXTRACT(EPOCH FROM (r.minute_bucket - prior.minute_bucket))::integer END,
        r.iv,
        r.delta,
        r.gamma,
        r.vega,
        r.theta,
        r.intrinsic,
        r.extrinsic,
        r.day_high,
        r.day_low,
        r.pdh,
        r.pdl,
        r.quote_timestamp,
        r.quote_age_seconds,
        r.liquidity_status,
        r.validation_status,
        r.calculation_version, clock_timestamp()
      FROM jsonb_populate_recordset(NULL::option_snapshot_1m, $1::jsonb) r
      LEFT JOIN LATERAL (
        SELECT history.oi, history.minute_bucket FROM option_snapshot_1m history
        WHERE history.symbol = r.symbol AND history.expiry = r.expiry
          AND history.strike = r.strike AND history.option_type = r.option_type
          AND history.minute_bucket < r.minute_bucket AND history.oi IS NOT NULL
          AND (history.minute_bucket AT TIME ZONE 'Asia/Kolkata')::date =
              (r.minute_bucket AT TIME ZONE 'Asia/Kolkata')::date
        ORDER BY history.minute_bucket DESC LIMIT 1
      ) prior ON TRUE
      ORDER BY r.symbol, r.expiry, r.strike, r.option_type
      ON CONFLICT (symbol, minute_bucket, expiry, strike, option_type) DO UPDATE SET
        recorded_at=CASE
          WHEN option_snapshot_1m.calculation_version = 'H1_RUNTIME_BRIDGE_V1'
           AND EXCLUDED.calculation_version = 'H1_RUNTIME_BRIDGE_V1'
           AND option_snapshot_1m.snapshot_id = EXCLUDED.snapshot_id
           AND option_snapshot_1m.recorded_at IS NOT NULL
           AND (to_jsonb(option_snapshot_1m) - ARRAY['id', 'created_at', 'recorded_at'])
               = (to_jsonb(EXCLUDED) - ARRAY['id', 'created_at', 'recorded_at'])
          THEN option_snapshot_1m.recorded_at
          ELSE clock_timestamp()
        END,
        snapshot_id=EXCLUDED.snapshot_id, expiry_bucket=EXCLUDED.expiry_bucket, dte=EXCLUDED.dte,
        atm_offset=EXCLUDED.atm_offset, is_candidate=EXCLUDED.is_candidate, is_wall=EXCLUDED.is_wall,
        ltp=EXCLUDED.ltp, bid=EXCLUDED.bid, ask=EXCLUDED.ask, spread=EXCLUDED.spread, volume=EXCLUDED.volume,
        oi=EXCLUDED.oi, oi_change=EXCLUDED.oi_change,
        derived_oi_change=EXCLUDED.derived_oi_change,
        derived_oi_change_source=EXCLUDED.derived_oi_change_source,
        derived_oi_change_gap_seconds=EXCLUDED.derived_oi_change_gap_seconds,
        iv=EXCLUDED.iv, delta=EXCLUDED.delta, gamma=EXCLUDED.gamma,
        vega=EXCLUDED.vega, theta=EXCLUDED.theta, intrinsic=EXCLUDED.intrinsic, extrinsic=EXCLUDED.extrinsic,
        day_high=EXCLUDED.day_high, day_low=EXCLUDED.day_low, pdh=EXCLUDED.pdh, pdl=EXCLUDED.pdl,
        quote_timestamp=EXCLUDED.quote_timestamp, quote_age_seconds=EXCLUDED.quote_age_seconds,
        liquidity_status=EXCLUDED.liquidity_status, validation_status=EXCLUDED.validation_status,
        calculation_version=EXCLUDED.calculation_version
      WHERE option_snapshot_1m.calculation_version IS DISTINCT FROM 'H1_RUNTIME_BRIDGE_V1'
         OR EXCLUDED.calculation_version IS DISTINCT FROM 'STORAGE_V3_PHASE1'
      `, [JSON.stringify(batch)]);
      written += result.rowCount ?? 0;
    } catch (error) {
      console.error("[DB] option snapshot batch failed", {
        minute, processed, written, reason: error instanceof Error ? error.message : String(error), failed: batch.length, unattempted: rows.length - end,
        poolRole: recorderWrite ? 'H1_RECORDER' : 'SHARED', symbol: rows[processed].symbol,
        waiting: pool.waitingCount, idle: pool.idleCount, total: pool.totalCount,
      });
      return { written, failed: rows.length - processed };
    }
    processed = end;
  }
  return { written, failed: 0 };
}

/**
 * Inserts exact observational watchlist evidence into the existing option table.
 * On identity/minute collision it fills null gaps only, so the richer canonical
 * recorder row can never be downgraded or lose candidate/wall identity.
 */
export async function dbUpsertOptionSnapshot1mObservationalFill(row: OptionSnapshot1mRow): Promise<void> {
  const p = getPool();
  if (!p) return;
  try {
    await p.query(`
      WITH prior AS (
        SELECT oi, minute_bucket
        FROM option_snapshot_1m
        WHERE symbol = $1 AND expiry = $4::date AND strike = $7 AND option_type = $8
          AND minute_bucket < $2::timestamptz
          AND (minute_bucket AT TIME ZONE 'Asia/Kolkata')::date = ($2::timestamptz AT TIME ZONE 'Asia/Kolkata')::date
          AND oi IS NOT NULL
        ORDER BY minute_bucket DESC LIMIT 1
      ), derived AS (
        SELECT
          CASE WHEN p.oi IS NOT NULL AND $17::bigint IS NOT NULL THEN $17::bigint - p.oi ELSE NULL END AS oi_delta,
          CASE WHEN p.oi IS NOT NULL AND $17::bigint IS NOT NULL THEN 'DERIVED_PREVIOUS_PERSISTED_SNAPSHOT'::text ELSE NULL END AS oi_delta_source,
          CASE WHEN p.minute_bucket IS NOT NULL AND $17::bigint IS NOT NULL
            THEN EXTRACT(EPOCH FROM ($2::timestamptz - p.minute_bucket))::integer ELSE NULL END AS oi_delta_gap_seconds
        FROM (SELECT 1) seed LEFT JOIN prior p ON TRUE
      )
      INSERT INTO option_snapshot_1m (
        symbol, minute_bucket, snapshot_id, expiry, expiry_bucket, dte, strike, option_type, atm_offset,
        is_candidate, is_wall, ltp, bid, ask, spread, volume, oi, oi_change,
        derived_oi_change, derived_oi_change_source, derived_oi_change_gap_seconds,
        iv, delta, gamma, vega, theta, intrinsic, extrinsic, day_high, day_low, pdh, pdl,
        quote_timestamp, quote_age_seconds, liquidity_status, validation_status, calculation_version, recorded_at
      ) SELECT
        $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,
        derived.oi_delta,derived.oi_delta_source,derived.oi_delta_gap_seconds,
        $19,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31,$32,$33,$34,clock_timestamp()
      FROM derived
      ON CONFLICT (symbol, minute_bucket, expiry, strike, option_type) DO UPDATE SET
        recorded_at=clock_timestamp(),
        snapshot_id=COALESCE(option_snapshot_1m.snapshot_id, EXCLUDED.snapshot_id),
        expiry_bucket=COALESCE(option_snapshot_1m.expiry_bucket, EXCLUDED.expiry_bucket),
        dte=COALESCE(option_snapshot_1m.dte, EXCLUDED.dte),
        atm_offset=COALESCE(option_snapshot_1m.atm_offset, EXCLUDED.atm_offset),
        is_candidate=option_snapshot_1m.is_candidate OR EXCLUDED.is_candidate,
        is_wall=option_snapshot_1m.is_wall OR EXCLUDED.is_wall,
        ltp=COALESCE(option_snapshot_1m.ltp, EXCLUDED.ltp), bid=COALESCE(option_snapshot_1m.bid, EXCLUDED.bid),
        ask=COALESCE(option_snapshot_1m.ask, EXCLUDED.ask), spread=COALESCE(option_snapshot_1m.spread, EXCLUDED.spread),
        volume=COALESCE(option_snapshot_1m.volume, EXCLUDED.volume), oi=COALESCE(option_snapshot_1m.oi, EXCLUDED.oi),
        oi_change=COALESCE(option_snapshot_1m.oi_change, EXCLUDED.oi_change),
        derived_oi_change=COALESCE(option_snapshot_1m.derived_oi_change, EXCLUDED.derived_oi_change),
        derived_oi_change_source=COALESCE(option_snapshot_1m.derived_oi_change_source, EXCLUDED.derived_oi_change_source),
        derived_oi_change_gap_seconds=COALESCE(option_snapshot_1m.derived_oi_change_gap_seconds, EXCLUDED.derived_oi_change_gap_seconds),
        iv=COALESCE(option_snapshot_1m.iv, EXCLUDED.iv), delta=COALESCE(option_snapshot_1m.delta, EXCLUDED.delta),
        gamma=COALESCE(option_snapshot_1m.gamma, EXCLUDED.gamma), vega=COALESCE(option_snapshot_1m.vega, EXCLUDED.vega),
        theta=COALESCE(option_snapshot_1m.theta, EXCLUDED.theta), intrinsic=COALESCE(option_snapshot_1m.intrinsic, EXCLUDED.intrinsic),
        extrinsic=COALESCE(option_snapshot_1m.extrinsic, EXCLUDED.extrinsic), day_high=COALESCE(option_snapshot_1m.day_high, EXCLUDED.day_high),
        day_low=COALESCE(option_snapshot_1m.day_low, EXCLUDED.day_low), pdh=COALESCE(option_snapshot_1m.pdh, EXCLUDED.pdh),
        pdl=COALESCE(option_snapshot_1m.pdl, EXCLUDED.pdl), quote_timestamp=COALESCE(option_snapshot_1m.quote_timestamp, EXCLUDED.quote_timestamp),
        quote_age_seconds=COALESCE(option_snapshot_1m.quote_age_seconds, EXCLUDED.quote_age_seconds),
        liquidity_status=COALESCE(option_snapshot_1m.liquidity_status, EXCLUDED.liquidity_status),
        validation_status=COALESCE(option_snapshot_1m.validation_status, EXCLUDED.validation_status),
        calculation_version=CASE
          WHEN option_snapshot_1m.calculation_version IS NULL AND option_snapshot_1m.validation_status IS NULL THEN EXCLUDED.calculation_version
          ELSE option_snapshot_1m.calculation_version END
    `, [
      row.symbol,row.minuteBucket,row.snapshotId ?? null,row.expiry,row.expiryBucket ?? null,row.dte ?? null,row.strike,row.optionType,row.atmOffset ?? null,
      row.isCandidate ?? false,row.isWall ?? false,row.ltp ?? null,row.bid ?? null,row.ask ?? null,row.spread ?? null,row.volume ?? null,row.oi ?? null,row.oiChange ?? null,
      row.iv ?? null,row.delta ?? null,row.gamma ?? null,row.vega ?? null,row.theta ?? null,row.intrinsic ?? null,row.extrinsic ?? null,row.dayHigh ?? null,row.dayLow ?? null,
      row.pdh ?? null,row.pdl ?? null,row.quoteTimestamp ?? null,row.quoteAgeSeconds ?? null,row.liquidityStatus ?? null,row.validationStatus ?? null,row.calculationVersion ?? null,
    ]);
  } catch (err) {
    console.error("[DB] observational option_snapshot_1m fill failed:", err instanceof Error ? err.message : err);
  }
}

export async function dbUpsertChainState1m(row: ChainState1mRow, recorderWrite = false): Promise<void> {
  const p = recorderWrite ? getRecorderPool() : getPool();
  if (!p) return;
  try {
    // Both recorders share this exact symbol/expiry/minute identity. H1 lacks
    // walls and uses an aggregate PCR; it must not replace a normalized Storage
    // V3 row. Choose one whole source row, rather than mixing fields/provenance.
    // Storage V3 may still replace its own row with nulls when data is missing.
    await p.query(`
      INSERT INTO chain_state_1m (
        symbol, minute_bucket, expiry, expiry_bucket, atm_strike, full_chain_oi_pcr, band7_oi_pcr,
        volume_pcr, max_pain, call_wall_strike, call_wall_oi, call_wall_strength, call_wall_distance,
        call_wall_migration, put_wall_strike, put_wall_oi, put_wall_strength, put_wall_distance,
        put_wall_migration, atm_iv, straddle_ltp, straddle_change, validation_status, calculation_version
      ) VALUES (
        $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24
      ) ON CONFLICT (symbol, expiry, minute_bucket) DO UPDATE SET
        expiry_bucket=EXCLUDED.expiry_bucket, atm_strike=EXCLUDED.atm_strike,
        full_chain_oi_pcr=EXCLUDED.full_chain_oi_pcr, band7_oi_pcr=EXCLUDED.band7_oi_pcr,
        volume_pcr=EXCLUDED.volume_pcr, max_pain=EXCLUDED.max_pain,
        call_wall_strike=EXCLUDED.call_wall_strike, call_wall_oi=EXCLUDED.call_wall_oi,
        call_wall_strength=EXCLUDED.call_wall_strength, call_wall_distance=EXCLUDED.call_wall_distance,
        call_wall_migration=EXCLUDED.call_wall_migration, put_wall_strike=EXCLUDED.put_wall_strike,
        put_wall_oi=EXCLUDED.put_wall_oi, put_wall_strength=EXCLUDED.put_wall_strength,
        put_wall_distance=EXCLUDED.put_wall_distance, put_wall_migration=EXCLUDED.put_wall_migration,
        atm_iv=EXCLUDED.atm_iv, straddle_ltp=EXCLUDED.straddle_ltp, straddle_change=EXCLUDED.straddle_change,
        validation_status=EXCLUDED.validation_status, calculation_version=EXCLUDED.calculation_version
      WHERE EXCLUDED.calculation_version IS DISTINCT FROM 'H1_RUNTIME_BRIDGE_V1'
         OR chain_state_1m.calculation_version IS DISTINCT FROM 'STORAGE_V3_PHASE1'
    `, [
      row.symbol,row.minuteBucket,row.expiry,row.expiryBucket ?? null,row.atmStrike ?? null,row.fullChainOiPcr ?? null,row.band7OiPcr ?? null,
      row.volumePcr ?? null,row.maxPain ?? null,row.callWallStrike ?? null,row.callWallOi ?? null,row.callWallStrength ?? null,row.callWallDistance ?? null,
      row.callWallMigration ?? null,row.putWallStrike ?? null,row.putWallOi ?? null,row.putWallStrength ?? null,row.putWallDistance ?? null,row.putWallMigration ?? null,
      row.atmIv ?? null,row.straddleLtp ?? null,row.straddleChange ?? null,row.validationStatus ?? null,row.calculationVersion ?? null,
    ]);
  } catch (err) {
    console.error("[DB] chain_state_1m upsert failed:", err instanceof Error ? err.message : err);
  }
}

export async function dbQuerySafe<T = Record<string, unknown>>(
  sql: string,
  params: unknown[] = [],
): Promise<{ rows: T[] } | null> {
  const p = getPool();
  if (!p) return null;
  try {
    const res = await p.query(sql, params);
    return { rows: res.rows as T[] };
  } catch (err) {
    console.error("[DB] normalized research query failed (caller must degrade safely):", err instanceof Error ? err.message : err);
    return null;
  }
}

export function dbIsConfigured(): boolean {
  return !!process.env.DATABASE_URL?.trim();
}

/** Reuse the existing pool for the authenticated ladder acceptance outbox. */
export function dbSharedPoolForLadder() { return getPool(); }

/** One compact immutable CAS summary per index/day/version in the existing log.
 * Separate statements after the advisory lock ensure a concurrent writer's
 * committed row is visible under READ COMMITTED. Errors never claim persistence.
 */
export async function dbSaveResearchMemoryOnce(payload: { memoryKey: string; version: string }): Promise<boolean> {
  if (!['CAS_CLOSING_FIXED_CONTRACT_MEMORY_V1','INTRADAY_NOTABLE_EVENT_V1','INTRADAY_PREMIUM_RESPONSE_V1','INTRADAY_MEMORY_SESSION_RECEIPT_V1','H1_RECEIPT_CLOCK_SHADOW_V1','MASTER_V3_RECEIPT_CLOCK_SHADOW_V1',DASHBOARD_WATCH_OI_KIND].includes(payload.version)) throw new Error('RESEARCH_MEMORY_VERSION_INVALID');
  const p = getPool();
  if (!p) throw new Error('CAS_MEMORY_DATABASE_UNAVAILABLE');
  const client = await p.connect();
  try {
    await client.query('BEGIN');
    await client.query("SET LOCAL statement_timeout = '15s'");
    await client.query('SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))', [payload.version, payload.memoryKey]);
    const prior = payload.version===DASHBOARD_WATCH_OI_KIND
      ? await client.query("SELECT id FROM app_state_log WHERE kind=$1 AND created_at >= ($2::text)::timestamptz - interval '1 hour' AND created_at < ($2::text)::timestamptz + interval '1 hour' AND payload->>'memoryKey'=$2::text LIMIT 1", [payload.version, payload.memoryKey])
      : await client.query("SELECT id FROM app_state_log WHERE kind=$1 AND payload->>'memoryKey'=$2 LIMIT 1", [payload.version, payload.memoryKey]);
    if (prior.rows.length) { await client.query('COMMIT'); return false; }
    await client.query('INSERT INTO app_state_log (kind,payload) VALUES ($1,$2::jsonb)', [payload.version, JSON.stringify(payload)]);
    await client.query('COMMIT');
    return true;
  } catch (error) {
    await client.query('ROLLBACK').catch(() => {});
    throw error;
  } finally { client.release(); }
}

export async function dbSaveCasMemoryOnce(payload: { memoryKey: string; version: string }): Promise<boolean> {
  if (payload.version !== 'CAS_CLOSING_FIXED_CONTRACT_MEMORY_V1') throw new Error('CAS_MEMORY_VERSION_INVALID');
  return dbSaveResearchMemoryOnce(payload);
}

/** One shared all-index participation frame per minute, including across restarts.
 * Separate post-lock SELECT sees a concurrent writer's commit under READ COMMITTED.
 * Unlike dbInsert, failure throws so the minute recorder can retry honestly.
 */
export async function dbSaveParticipationMinuteOnce(payload: {
  version: string; memoryKey: string; tradeDate: string; minuteBucket: string;
}): Promise<boolean> {
  if (payload.version !== 'DASHBOARD_PARTICIPATION_MINUTE_V1'
    || payload.memoryKey !== payload.minuteBucket) throw new Error('PARTICIPATION_IDENTITY_INVALID');
  const p = getPool();
  if (!p) throw new Error('PARTICIPATION_DATABASE_UNAVAILABLE');
  const client = await p.connect();
  try {
    await client.query('BEGIN');
    await client.query("SET LOCAL statement_timeout = '5s'");
    await client.query('SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))', [payload.version, payload.memoryKey]);
    const prior = await client.query("SELECT id FROM app_state_log WHERE kind=$1 AND payload->>'memoryKey'=$2 LIMIT 1", [payload.version, payload.memoryKey]);
    if (prior.rows.length) { await client.query('COMMIT'); return false; }
    await client.query('INSERT INTO app_state_log (kind,payload) VALUES ($1,$2::jsonb)', [payload.version, JSON.stringify(payload)]);
    await client.query('COMMIT');
    return true;
  } catch (error) {
    await client.query('ROLLBACK').catch(() => {});
    throw error;
  } finally { client.release(); }
}
