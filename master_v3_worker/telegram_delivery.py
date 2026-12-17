"""Committed PAPER trade alerts only. Keep HTTP outside risk transactions."""

from concurrent.futures import ThreadPoolExecutor
import logging
import os
import time
import requests
from psycopg2.extras import Json
from config import TELEGRAM_BOT_TOKEN

_sender = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paper-tg")


def send_telegram_safe(token, body, expires, *, post=requests.post, sleep=time.sleep, attempts=None):
    """Return Telegram id or a sanitized failure code. Never retry expired BUYs."""
    for delay in (1, 2, 4, None):
        if time.time() >= expires:
            return None, "EXPIRED"
        retry = 0
        try:
            if attempts is not None:
                attempts.append(time.time())
            response = post(
                f"https://api.telegram.org/bot{token}/sendMessage", json=body, timeout=5
            )
            error = f"HTTP_{response.status_code}"
            data = response.json()
            if response.ok and data.get("ok"):
                return int(data["result"]["message_id"]), None
            if response.status_code == 429 or data.get("error_code") == 429:
                retry = int(
                    (data.get("parameters") or {}).get("retry_after")
                    or response.headers.get("Retry-After", 0)
                )
        except (
            requests.RequestException,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
        ) as exc:
            error = type(exc).__name__
        if delay is None:
            return None, error
        wait = max(delay, retry)
        if time.time() + wait >= expires:
            return None, "EXPIRED"
        sleep(wait)


def deliver(ledger, event):
    symbol = event["symbol"]
    chat = os.getenv(f"TELEGRAM_CHAT_ID_{symbol}") or os.getenv(f"TELEGRAM_{symbol}_CHAT_ID")
    key = event["signal_key"]
    body = dict(chat_id=chat, text=event["text"], disable_notification=event["silent"])
    with ledger.connection() as cur:
        cur.execute("""
            INSERT INTO trinity_signal_locks(signal_key, engine, symbol, status, created_at)
            VALUES (%s, %s, %s, 'PENDING', now())
            ON CONFLICT (signal_key) DO NOTHING RETURNING signal_key
        """, (key, event["contract"]["engine"], symbol))
        if cur.fetchone() is None:
            return

    attempts = []
    if chat and TELEGRAM_BOT_TOKEN:
        mid, error = send_telegram_safe(TELEGRAM_BOT_TOKEN, body, event["expires"], attempts=attempts)
    else:
        mid, error = None, "MISSING_ROUTE"
    with ledger.connection() as cur:
        if error:
            logging.warning("PAPER Telegram failed %s %s", key, error)
            # Expired alerts and missing routes require manual review. Never
            # automatically replay a BUY beyond its tick validity window.
            cur.execute("""
                INSERT INTO telegram_failed_queue
                    (chat_id, payload_json, attempt_count, last_error, next_retry_at, created_at)
                VALUES (%s, %s, %s, %s, 'infinity'::timestamptz, now())
            """, (chat or "", Json(event), len(attempts), error))
        cur.execute("""
            UPDATE trinity_signal_locks SET status=%s, tg_message_id=%s
            WHERE signal_key=%s
        """, ("FAILED" if error else "SENT", mid, key))


def submit(ledger, event):
    def run():
        try:
            deliver(ledger, event)
        except Exception as exc:
            logging.error(
                "PAPER Telegram delivery blocked %s %s",
                event["signal_key"],
                type(exc).__name__,
            )

    _sender.submit(run)
