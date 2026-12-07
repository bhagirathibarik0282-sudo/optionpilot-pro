import sqlite3
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import db
from config import IST, SECTOR_INDICES, SENSEX_HW_WEIGHTS
from strategy import Causal5mEngine, CleanMasterV3Engine, quote_is_fresh


def make_quote(symbol, expiry, strike, side, token, lot, cutoff, **changes):
    return {
        "symbol": symbol, "expiry": expiry, "strike": strike, "side": side,
        "instrument_token": token, "lot_size": lot,
        "received_epoch": cutoff - 1, "exchange_epoch": cutoff - 2,
        "bid": 199.5, "ask": 200.0, "ltp": 200.0, "oi": 10,
        "bid_qty": lot, "ask_qty": lot,
    } | changes


class PaperSafetyTest(unittest.TestCase):
    def setUp(self):
        self.t = datetime(2026, 12, 7, 9, 35, tzinfo=IST).timestamp()
        self.expiry = "2026-12-10"
        self.signal = {"sensex_bull": "CAUSAL_RISE", "last_bar_close_ep": self.t}

    def quotes(self, cutoff):
        return {
            (81900, "CE"): make_quote("SENSEX", self.expiry, 81900, "CE", 1, 20, cutoff, oi=100),
            (82000, "CE"): make_quote("SENSEX", self.expiry, 82000, "CE", 2, 20, cutoff),
            (82000, "PE"): make_quote("SENSEX", self.expiry, 82000, "PE", 3, 20, cutoff),
        }

    def snapshot(self, engine, quotes, cutoff=None, signals=None, spot=82005):
        return engine.on_minute_snapshot(
            "SENSEX", cutoff or self.t, spot, None, self.expiry, 3, quotes,
            signals if signals is not None else self.signal,
        )

    def test_timestamp_boundaries_and_skew(self):
        self.assertTrue(quote_is_fresh(self.t + 30, self.t - 1, self.t))
        self.assertTrue(quote_is_fresh(self.t - 30, self.t - 1, self.t))
        self.assertFalse(quote_is_fresh(self.t + 31, self.t - 1, self.t))
        self.assertFalse(quote_is_fresh(self.t - 31, self.t - 1, self.t))
        self.assertFalse(quote_is_fresh(self.t, self.t + 1, self.t))

    def test_exact_atm_is_blocked_without_enough_depth(self):
        for change in ({"ask_qty": 19}, {"bid_qty": 19}, {"lot_size": 25}):
            with self.subTest(change=change):
                quotes = self.quotes(self.t)
                quotes[(82000, "CE")].update(change)
                self.assertEqual(self.snapshot(CleanMasterV3Engine("2026-12-07"), quotes), [])

    def test_missing_or_stale_evidence_blocks_entry(self):
        for change in ({"exchange_epoch": None}, {"exchange_epoch": self.t - 31}, {"received_epoch": self.t + 1}):
            with self.subTest(change=change):
                quotes = self.quotes(self.t)
                for q in quotes.values():
                    q.update(change)
                self.assertEqual(self.snapshot(CleanMasterV3Engine("2026-12-07"), quotes), [])
        for signal in ({}, self.signal | {"last_bar_close_ep": self.t - 300}):
            self.assertEqual(self.snapshot(CleanMasterV3Engine("2026-12-07"), self.quotes(self.t), signals=signal), [])

    def test_closed_signal_rejects_missing_heavyweight(self):
        symbols = list(SENSEX_HW_WEIGHTS) + SECTOR_INDICES[:2]
        engine = Causal5mEngine(dict.fromkeys(symbols, 100.0))
        start = self.t - 1200
        for i in range(4):
            tick = start + i * 300 + 10
            for symbol in symbols:
                engine.on_tick(symbol, 100.2 + i * 0.05, tick, tick)
        engine.on_tick(symbols[0], 101.0, self.t, self.t)
        self.assertEqual(engine.latest_signals["sensex_bull"], "CAUSAL_RISE")
        self.assertEqual(engine.latest_signals["last_bar_close_ep"], self.t)
        engine.on_tick(symbols[0], 101.0, self.t + 300, self.t + 300)
        self.assertEqual(engine.latest_signals["sensex_bull"], "OTHER")

    def test_sensex_entry_exit_and_persisted_fill_evidence(self):
        engine = CleanMasterV3Engine("2026-12-07")
        entry = self.snapshot(engine, self.quotes(self.t))
        self.assertEqual(entry[0]["action"], "ENTRY")
        self.assertEqual(entry[0]["mode"], "PAPER")
        self.assertEqual(entry[0]["pos"]["instrument_token"], 2)
        cutoff = self.t + 60
        exit_quotes = self.quotes(cutoff)
        exit_quotes[(82000, "CE")].update(bid=160, ask=160.5, ltp=160.5, instrument_token=44)
        self.assertEqual(self.snapshot(engine, exit_quotes, cutoff, spot=None), [])
        self.assertIsNotNone(engine.core_pos)
        exit_quotes[(82000, "CE")].update(instrument_token=2)
        exits = self.snapshot(engine, exit_quotes, cutoff, spot=None)
        self.assertEqual(exits[0]["action"], "EXIT")
        trade = exits[0]["trade"]
        self.assertEqual(trade["exit_reason"], "SL")
        self.assertEqual(trade["pnl_real_1l"], -935)
        with TemporaryDirectory() as tmp:
            location = Path(tmp) / "worker.db"
            with patch.object(db, "_conn", side_effect=lambda: sqlite3.connect(location)):
                db.init_db()
                for bad in (
                    trade | {"entry_ask": 201},
                    trade | {"pnl_real_1l": -900},
                    trade | {"t_exit_epoch": self.t},
                ):
                    with self.assertRaises(ValueError):
                        db.save_worker_snapshot([trade, bad], engine.export_state())
                    self.assertEqual(db.get_trades_by_date("2026-12-07"), [])
                    self.assertIsNone(db.load_json_state("engine_state"))
                db.save_worker_snapshot([trade], engine.export_state())
                self.assertEqual(db.load_json_state("engine_state")["daily_core_pnl"], -935)
                with sqlite3.connect(location) as conn:
                    event = conn.execute("SELECT count(*) FROM master_v3_fill_evidence").fetchone()
                self.assertEqual(event, (1,))


if __name__ == "__main__":
    unittest.main()
