"""KiteTicker returns datetime.fromtimestamp(epoch) for a full-depth option packet."""
import os
import time
import unittest
from datetime import datetime
from unittest.mock import patch

from trinity import quote_ok
from trinity_runtime import Trinity


class KiteClockTest(unittest.TestCase):
    def test_full_depth_option_in_both_host_timezones(self):
        now = 1797226200
        meta = dict(symbol="SENSEX", expiry="2026-12-17", strike=85000, side="CE")
        key = ("SENSEX", "2026-12-17", 85000, "CE")
        try:
            for zone in ("UTC", "Asia/Kolkata"):
                with self.subTest(zone=zone), patch.dict(os.environ, TZ=zone):
                    time.tzset()
                    for age in (-31, -30, -22, -16, 0, 30, 31):
                        worker = Trinity()
                        tick = dict(exchange_timestamp=datetime.fromtimestamp(now-age),
                                    last_price=100, depth={"buy": [{"price": 99}], "sell": [{"price": 101}]})
                        worker.quote(meta, tick, now)
                        self.assertEqual(worker.quotes[key]["ts"], now-age)
                        self.assertEqual(quote_ok(worker.quotes[key], now), abs(age) <= 30)
        finally:
            time.tzset()
