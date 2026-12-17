"""Committed PAPER trade alerts only. Keep HTTP outside risk transactions."""

from concurrent.futures import ThreadPoolExecutor
import logging
import os
import time
import requests
from psycopg2 import sql
from psycopg2.extras import Json
from config import TELEGRAM_BOT_TOKEN

_sender = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paper-tg")


def send_telegram_safe(token, body, expires, *, post=requests.post, sleep=time.sleep):
    """Return Telegram id or a sanitized failure code. Never retry expired BUYs."""
    for delay in (1, 2, 4, None):
        if time.time() >= expires:
            return None, "EXPIRED"
        retry = 0
        try:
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


def columns(cur, table):
    cur.execute(
        """SELECT attname FROM pg_attribute WHERE attrelid=%s::regclass
        AND attnum>0 AND NOT attisdropped AND attgenerated=''""",
        (table,),
    )
    return {row[0] for row in cur.fetchall()}


def insert(cur, table, fields, conflict=False):
    stmt = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(table),
        sql.SQL(",").join(map(sql.Identifier, fields)),
        sql.SQL(",").join(sql.Placeholder() for _ in fields),
    )
    if conflict:
        stmt += sql.SQL(" ON CONFLICT (signal_key) DO NOTHING RETURNING signal_key")
    cur.execute(stmt, tuple(fields.values()))
    return not conflict or cur.fetchone() is not None


def deliver(ledger, event):
    symbol = event["symbol"]
    chat = os.getenv(f"TELEGRAM_CHAT_ID_{symbol}") or os.getenv(
        f"TELEGRAM_{symbol}_CHAT_ID"
    )
    key = event["signal_key"]
    body = dict(chat_id=chat, text=event["text"], disable_notification=event["silent"])
    fields = {
        **event["contract"],
        "signal_key": key,
        "symbol": symbol,
        "chat_id": chat,
        "date_ist": event["date_ist"],
        "payload": Json(event),
        "text": body["text"],
        "message_text": body["text"],
        "message": body["text"],
    }
    with ledger.connection() as cur:
        locks = columns(cur, "trinity_signal_locks")
        queue = columns(cur, "telegram_failed_queue")
        if not {
            "signal_key",
            "status",
            "tg_message_id",
        } <= locks or not queue.intersection(
            {"payload", "text", "message", "message_text"}
        ):
            raise RuntimeError("Unsupported Telegram schema")
        claim = {k: v for k, v in fields.items() if k in locks}
        cur.execute(
            """SELECT atthasdef FROM pg_attribute WHERE attrelid='trinity_signal_locks'::regclass
                       AND attname='status'"""
        )
        if not cur.fetchone()[0]:
            claim["status"] = "PENDING"
        if not insert(cur, "trinity_signal_locks", claim, True):
            return
    if chat and TELEGRAM_BOT_TOKEN:
        mid, error = send_telegram_safe(TELEGRAM_BOT_TOKEN, body, event["expires"])
    else:
        mid, error = None, "MISSING_ROUTE"
    with ledger.connection() as cur:
        if error:
            logging.warning("PAPER Telegram failed %s %s", key, error)
            fields.update(
                error=error, last_error=error, error_message=error, reason=error
            )
            insert(
                cur,
                "telegram_failed_queue",
                {k: v for k, v in fields.items() if k in queue},
            )
        cur.execute(
            """UPDATE trinity_signal_locks SET status=%s,tg_message_id=%s
                       WHERE signal_key=%s""",
            ("FAILED" if error else "SENT", mid, key),
        )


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
