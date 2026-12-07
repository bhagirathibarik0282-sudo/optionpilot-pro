"""OptionPilot Pro — Clean Master V3 FINAL Configuration (v2: 1A Lock + 2A Shadow + Full Safety Guards)."""

import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# MANDATORY SAFETY DEFAULT: Always boots in PAPER mode unless explicitly set in Railway Variables.
EXECUTION_MODE = os.environ.get("EXECUTION_MODE", "PAPER").strip().upper()
if EXECUTION_MODE not in ("PAPER", "LIVE"):
    EXECUTION_MODE = "PAPER"

# Approved Architecture Flags (2026-12-04)
CROSS_INDEX_CORE_LOCK = True          # 1A: Max 1 open Core trade across SENSEX CE + NIFTY PE
ENABLE_NIFTY_PM_CE_SHADOW = True      # 2A: CE_C3_PM_VWAP_CW50 runs in independent SHADOW mode only

# Secrets & Infrastructure (set in Railway Variables — NEVER hardcode in GitHub)
KITE_API_KEY = os.environ.get("KITE_API_KEY", "").strip()
KITE_API_SECRET = os.environ.get("KITE_API_SECRET", "").strip()
KITE_ACCESS_TOKEN = os.environ.get("KITE_ACCESS_TOKEN", "").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))

# Lot Multipliers & Optional Manual Lot-Size Overrides (auto-read from Kite instruments takes precedence unless env override set)
NIFTY_LOTS = max(1, int(os.environ.get("NIFTY_LOTS", "1")))
SENSEX_LOTS = max(1, int(os.environ.get("SENSEX_LOTS", "1")))
NIFTY_LOT_SIZE_OVERRIDE = int(os.environ.get("NIFTY_LOT_SIZE", "0"))
SENSEX_LOT_SIZE_OVERRIDE = int(os.environ.get("SENSEX_LOT_SIZE", "0"))
MAX_DAILY_LOSS_INR = 3500
if float(os.environ.get("MAX_DAILY_LOSS_INR", "3500")) != MAX_DAILY_LOSS_INR:
    raise ValueError("MAX_DAILY_LOSS_INR must be 3500 for Master V3")

def get_default_lot_size(symbol: str, today: date | None = None) -> int:
    d = today or datetime.now(IST).date()
    if symbol == "NIFTY":
        return NIFTY_LOT_SIZE_OVERRIDE or 65
    if symbol == "SENSEX":
        return SENSEX_LOT_SIZE_OVERRIDE or (25 if d >= date(2027, 1, 1) else 20)
    raise ValueError(f"Unsupported symbol: {symbol}")

def get_lots(symbol: str) -> int:
    return SENSEX_LOTS if symbol == "SENSEX" else NIFTY_LOTS

# Locked Real Cost Estimates per 1-Lot round trip (Brokerage + STT + Slippage)
REAL_COST_INR_1L = {"NIFTY": 140.0, "SENSEX": 135.0}

# Locked Risk & Microstructure Guards
MAX_QUOTE_AGE_SEC = 30.0   # Checked via abs(quote_age_seconds) <= 30 for NTP skew safety
MAX_SPREAD_PCT = 0.40
FEED_GAP_LOCK_SEC = 180.0
COOLDOWN_SEC = 900.0
EOD_NO_NEW_ENTRY_HM = 1510
EOD_SQUAREOFF_HM = 1515
EOD_SUMMARY_HM = 1520
MORNING_LOGIN_REMINDER_HM = 850
MAX_TRADES_PER_LEG_DAY = 2
MAX_SL_PER_LEG_DAY = 1
BFO_LIMIT_BUFFER_PCT = 0.015  # 1.5% marketable LIMIT protection for BFO SENSEX orders in LIVE mode

# Locked NIFTY V3 Parameters
NIFTY_DTE_RANGE = (3, 7)
NIFTY_MAX_ATM_DIST = 75.0
NIFTY_WALL_BUFFER = 50.0
NIFTY_SL_PTS = 18.0
NIFTY_TARGET_PTS = 32.0
NIFTY_TRAIL_TRIG_PTS = 15.0
NIFTY_BE_LOCK_PTS = 2.0
NIFTY_RUNNER_TRAIL_PTS = 12.0
NIFTY_PE_MAX_HOLD_SEC = 1800
NIFTY_CE_MAX_HOLD_SEC = 2700

# Locked SENSEX Dynamic V2 Parameters (SX_CE_RUN_SL10)
SENSEX_DTE_RANGE = (3, 8)
SENSEX_MAX_ATM_PCT = 0.0030
SENSEX_SL_PCT = 0.10
SENSEX_SL_BOUNDS = (35.0, 85.0)
SENSEX_TRAIL_TRIG_PCT = 0.10
SENSEX_TRAIL_TRIG_BOUNDS = (30.0, 75.0)
SENSEX_BE_LOCK_PCT = 0.015
SENSEX_BE_LOCK_MIN = 5.0
SENSEX_RUNNER_TRAIL_PCT = 0.08
SENSEX_RUNNER_TRAIL_BOUNDS = (25.0, 65.0)
SENSEX_CE_MAX_HOLD_SEC = 2700

# Heavyweights & Sector Indices (NSE tradingsymbols for KiteTicker)
NIFTY_HW_WEIGHTS = {
    "HDFCBANK": 0.130, "ICICIBANK": 0.085, "RELIANCE": 0.085,
    "INFY": 0.060, "BHARTIARTL": 0.045, "LT": 0.040,
    "ITC": 0.040, "TCS": 0.038, "SBIN": 0.032, "AXISBANK": 0.030,
}
SENSEX_HW_WEIGHTS = {
    "HDFCBANK": 0.145, "ICICIBANK": 0.095, "RELIANCE": 0.095,
    "INFY": 0.070, "BHARTIARTL": 0.050, "LT": 0.048,
    "ITC": 0.045, "TCS": 0.045, "SBIN": 0.038, "AXISBANK": 0.035,
}
SECTOR_INDICES = [
    "NIFTY BANK", "NIFTY IT", "NIFTY FIN SERVICE",
    "NIFTY ENERGY", "NIFTY AUTO", "NIFTY FMCG",
]

