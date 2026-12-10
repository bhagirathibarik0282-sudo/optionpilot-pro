"""PostgreSQL (Railway) + SQLite fallback storage with Crash-Recovery State & 3-Check Hard Stop Audit."""

import json
import sqlite3
from datetime import datetime
from typing import Any
from config import DATABASE_URL, IST

try:
    import psycopg2
except ImportError:
    psycopg2 = None


def _is_pg() -> bool:
    return bool(DATABASE_URL and psycopg2 is not None)


def _conn():
    if _is_pg():
        return psycopg2.connect(DATABASE_URL)
    return sqlite3.connect("master_v3_local.db")


def init_db() -> None:
    conn = _conn()
    cur = conn.cursor()
    if _is_pg():
        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_v3_trades (
                id SERIAL PRIMARY KEY,
                trade_date TEXT NOT NULL,
                execution_mode TEXT NOT NULL,
                symbol TEXT NOT NULL,
                leg TEXT NOT NULL,
                side TEXT NOT NULL,
                expiry TEXT NOT NULL,
                dte INTEGER NOT NULL,
                strike DOUBLE PRECISION NOT NULL,
                signal TEXT NOT NULL,
                entry_ist TEXT NOT NULL,
                exit_ist TEXT NOT NULL,
                t_entry_epoch DOUBLE PRECISION NOT NULL,
                t_exit_epoch DOUBLE PRECISION NOT NULL,
                entry_ask DOUBLE PRECISION NOT NULL,
                exit_bid DOUBLE PRECISION NOT NULL,
                exit_reason TEXT NOT NULL,
                raw_pts DOUBLE PRECISION NOT NULL,
                lot_size INTEGER NOT NULL,
                cost_inr DOUBLE PRECISION NOT NULL,
                pnl_real_1l DOUBLE PRECISION NOT NULL,
                broker_order_ids TEXT DEFAULT '',
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS master_v3_state (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
    else:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_v3_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                execution_mode TEXT NOT NULL,
                symbol TEXT NOT NULL,
                leg TEXT NOT NULL,
                side TEXT NOT NULL,
                expiry TEXT NOT NULL,
                dte INTEGER NOT NULL,
                strike REAL NOT NULL,
                signal TEXT NOT NULL,
                entry_ist TEXT NOT NULL,
                exit_ist TEXT NOT NULL,
                t_entry_epoch REAL NOT NULL,
                t_exit_epoch REAL NOT NULL,
                entry_ask REAL NOT NULL,
                exit_bid REAL NOT NULL,
                exit_reason TEXT NOT NULL,
                raw_pts REAL NOT NULL,
                lot_size INTEGER NOT NULL,
                cost_inr REAL NOT NULL,
                pnl_real_1l REAL NOT NULL,
                broker_order_ids TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_v3_state (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
    conn.commit()
    cur.close()
    conn.close()


def save_kv(key: str, value: str) -> None:
    conn = _conn()
    cur = conn.cursor()
    if _is_pg():
        cur.execute(
            "INSERT INTO master_v3_state (k, v, updated_at) VALUES (%s, %s, NOW()) "
            "ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v, updated_at = NOW()",
            (key, value),
        )
    else:
        cur.execute(
            "INSERT OR REPLACE INTO master_v3_state (k, v, updated_at) VALUES (?, ?, ?)",
            (key, value, datetime.now(IST).isoformat()),
        )
    conn.commit()
    cur.close()
    conn.close()


def load_kv(key: str) -> str | None:
    conn = _conn()
    cur = conn.cursor()
    q = "SELECT v FROM master_v3_state WHERE k = %s" if _is_pg() else "SELECT v FROM master_v3_state WHERE k = ?"
    cur.execute(q, (key,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    return row[0] if row else None


def save_json_state(key: str, obj: Any) -> None:
    save_kv(key, json.dumps(obj))


def load_json_state(key: str) -> Any:
    raw = load_kv(key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def save_trade(tr: dict[str, Any]) -> None:
    # 3-Check Hard Stop Audit BEFORE persisting any trade
    assert tr["t_exit_epoch"] > tr["t_entry_epoch"], "3-CHECK FAIL: exit <= entry"
    assert abs((tr["exit_bid"] - tr["entry_ask"]) - tr["raw_pts"]) < 1e-6, "3-CHECK FAIL: raw_pts mismatch"
    expected_pnl = tr["raw_pts"] * tr["lot_size"] - tr["cost_inr"]
    assert abs(expected_pnl - tr["pnl_real_1l"]) < 1e-4, "3-CHECK FAIL: pnl_real_1l mismatch"

    cols = (
        "trade_date", "execution_mode", "symbol", "leg", "side", "expiry", "dte",
        "strike", "signal", "entry_ist", "exit_ist", "t_entry_epoch", "t_exit_epoch",
        "entry_ask", "exit_bid", "exit_reason", "raw_pts", "lot_size", "cost_inr",
        "pnl_real_1l", "broker_order_ids",
    )
    vals = tuple(tr.get(c, "") for c in cols)
    ph = ", ".join(["%s"] * len(cols)) if _is_pg() else ", ".join(["?"] * len(cols))
    conn = _conn()
    cur = conn.cursor()
    cur.execute(f"INSERT INTO master_v3_trades ({', '.join(cols)}) VALUES ({ph})", vals)
    conn.commit()
    cur.close()
    conn.close()


def get_trades_by_date(trade_date: str) -> list[dict[str, Any]]:
    conn = _conn()
    cur = conn.cursor()
    q = (
        "SELECT trade_date, execution_mode, symbol, leg, side, expiry, dte, strike, signal, "
        "entry_ist, exit_ist, entry_ask, exit_bid, exit_reason, raw_pts, lot_size, cost_inr, pnl_real_1l "
        "FROM master_v3_trades WHERE trade_date = " + ("%s" if _is_pg() else "?") + " ORDER BY t_entry_epoch ASC"
    )
    cur.execute(q, (trade_date,))
    rows = cur.fetchall()
    keys = [
        "trade_date", "execution_mode", "symbol", "leg", "side", "expiry", "dte", "strike", "signal",
        "entry_ist", "exit_ist", "entry_ask", "exit_bid", "exit_reason", "raw_pts", "lot_size", "cost_inr", "pnl_real_1l",
    ]
    cur.close()
    conn.close()
    return [dict(zip(keys, r)) for r in rows]


def load_causal_state(day):
    state = load_json_state("causal5m_current")
    return state if state and state["trade_date"] == day else None


def save_causal_snapshot(state, archive=False):
    day = state["trade_date"]
    if day == datetime.now(IST).date().isoformat():
        save_json_state("causal5m_current", state)
    if archive:
        symbols = {}
        for symbol, rows in state["bars"].items():
            bars = [
                dict(bar, bar_close_ist=datetime.fromtimestamp(int(end), IST).isoformat())
                for end, bar in sorted(rows.items(), key=lambda item: int(item[0]))
            ]
            symbols[symbol] = {"pdc": state["pdc"].get(symbol), "bars": bars}
        complete = all(v["pdc"] and len(v["bars"]) == 75 and
                       all(b["source"] != "KiteTicker-partial" for b in v["bars"])
                       for v in symbols.values())
        payload = {"trade_date": day, "complete": bool(complete), "causal5mBars": symbols}
        save_kv("causal5m_eod:" + day, json.dumps(payload, separators=(",", ":")))
