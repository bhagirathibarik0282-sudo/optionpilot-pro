"""PostgreSQL (Railway) + SQLite fallback storage with Crash-Recovery State & 3-Check Hard Stop Audit."""

import json
import math
import sqlite3
from datetime import datetime
from typing import Any
from config import DATABASE_URL, IST, REAL_COST_INR_1L, get_lots
from strategy import quote_is_fresh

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
    cur.execute("""
        CREATE TABLE IF NOT EXISTS master_v3_fill_evidence (
            trade_id INTEGER PRIMARY KEY REFERENCES master_v3_trades(id),
            entry_quote TEXT NOT NULL,
            exit_quote TEXT NOT NULL
        )
    """)
    conn.commit()
    cur.close()
    conn.close()


def save_kv(key: str, value: str) -> None:
    conn = _conn()
    cur = conn.cursor()
    _save_kv(cur, key, value)
    conn.commit()
    cur.close()
    conn.close()


def _save_kv(cur, key: str, value: str) -> None:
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


def save_worker_snapshot(trades: list[dict[str, Any]], state: dict[str, Any]) -> None:
    conn = _conn()
    try:
        with conn:
            cur = conn.cursor()
            try:
                for trade in trades:
                    _insert_trade(cur, trade)
                _save_kv(cur, "engine_state", json.dumps(state, allow_nan=False))
            finally:
                cur.close()
    finally:
        conn.close()


def _insert_trade(cur, tr: dict[str, Any]) -> None:
    if not tr["t_exit_epoch"] > tr["t_entry_epoch"]:
        raise ValueError("3-CHECK FAIL: exit <= entry")
    entry, exit = tr.get("entry_quote"), tr.get("exit_quote")
    for quote, field, qty_field, cutoff in (
        (entry, "ask", "ask_qty", tr["t_entry_epoch"]),
        (exit, "bid", "bid_qty", tr["t_exit_epoch"]),
    ):
        if (
            not quote
            or any(quote.get(k) != tr[k] for k in ("symbol", "expiry", "strike", "side"))
            or not quote.get("instrument_token")
            or quote.get(field) != tr["entry_ask" if field == "ask" else "exit_bid"]
            or quote.get(qty_field, 0) < tr["lot_size"]
            or not quote_is_fresh(quote.get("exchange_epoch"), quote.get("received_epoch"), cutoff)
        ):
            raise ValueError("3-CHECK FAIL: missing or inconsistent raw fill evidence")
    if entry["instrument_token"] != exit["instrument_token"]:
        raise ValueError("3-CHECK FAIL: different entry and exit instrument tokens")
    if not math.isclose(tr["exit_bid"] - tr["entry_ask"], tr["raw_pts"], abs_tol=1e-6, rel_tol=0):
        raise ValueError("3-CHECK FAIL: raw_pts mismatch")
    lots = 1 if tr["execution_mode"] == "SHADOW" else get_lots(tr["symbol"])
    expected_cost = REAL_COST_INR_1L[tr["symbol"]] * lots
    if tr["cost_inr"] != expected_cost or tr["lot_size"] != entry.get("lot_size", 0) * lots:
        raise ValueError("3-CHECK FAIL: costs or quantity inconsistent with the configured lot model")
    expected_pnl = (tr["exit_bid"] - tr["entry_ask"]) * tr["lot_size"] - expected_cost
    if not math.isclose(expected_pnl, tr["pnl_real_1l"], abs_tol=1e-4, rel_tol=0):
        raise ValueError("3-CHECK FAIL: pnl_real_1l mismatch")

    cols = (
        "trade_date", "execution_mode", "symbol", "leg", "side", "expiry", "dte",
        "strike", "signal", "entry_ist", "exit_ist", "t_entry_epoch", "t_exit_epoch",
        "entry_ask", "exit_bid", "exit_reason", "raw_pts", "lot_size", "cost_inr",
        "pnl_real_1l", "broker_order_ids",
    )
    vals = tuple(tr.get(c, "") for c in cols)
    ph = ", ".join(["%s"] * len(cols)) if _is_pg() else ", ".join(["?"] * len(cols))
    cur.execute(f"INSERT INTO master_v3_trades ({', '.join(cols)}) VALUES ({ph}) RETURNING id", vals)
    trade_id = cur.fetchone()[0]
    evidence_ph = "%s, %s, %s" if _is_pg() else "?, ?, ?"
    cur.execute(
        f"INSERT INTO master_v3_fill_evidence (trade_id, entry_quote, exit_quote) VALUES ({evidence_ph})",
        (trade_id, json.dumps(entry, allow_nan=False), json.dumps(exit, allow_nan=False)),
    )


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

