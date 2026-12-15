"""Read-only inspection of the existing OptionPilot Kite WebSocket cache."""

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import requests

from config import MAX_QUOTE_AGE_SEC, NIFTY_DTE_RANGE, SENSEX_DTE_RANGE

IST = ZoneInfo("Asia/Kolkata")
SOURCE_URL = "https://optionpilot-pro-v2-production.up.railway.app/api/research/dashboard-live"
FEED_SOURCE = "KITE_WEBSOCKET_FULL"
EXPIRY_RANGES = {"NIFTY": NIFTY_DTE_RANGE, "SENSEX": SENSEX_DTE_RANGE}


def is_fresh(value: str | None, now: datetime) -> bool:
    try:
        timestamp = datetime.fromisoformat(value or "")
    except (TypeError, ValueError):
        return False
    return timestamp.tzinfo is not None and abs((now - timestamp).total_seconds()) <= MAX_QUOTE_AGE_SEC


def inspect_feed(payload: dict, now: datetime) -> dict:
    if payload.get("error") == "OUTSIDE_OPERATING_HOURS":
        return {"state": "OUTSIDE_OPERATING_HOURS"}
    if payload.get("source") != FEED_SOURCE or payload.get("connected") is not True:
        return {"state": "FEED_DISCONNECTED"}

    snapshot = payload.get("snapshot") or {}
    trade_date = now.astimezone(IST).date()
    if snapshot.get("tradeDate") != trade_date.isoformat() or not is_fresh(snapshot.get("asOf"), now):
        return {"state": "SNAPSHOT_STALE_OR_MISSING"}

    indices = {index["symbol"]: index for index in snapshot.get("indices", [])}
    report = {}
    for symbol, (min_dte, max_dte) in EXPIRY_RANGES.items():
        index = indices.get(symbol, {})
        spot = index.get("spot") or {}
        eligible_expiries = []
        for expiry in index.get("expiries", []):
            try:
                dte = (date.fromisoformat(expiry) - trade_date).days
            except (TypeError, ValueError):
                continue
            if min_dte <= dte <= max_dte:
                eligible_expiries.append(expiry)
        report[symbol] = {
            "fresh_spot": spot.get("state") == "LIVE" and bool(spot.get("price"))
            and is_fresh(spot.get("observedAt"), now) and is_fresh(spot.get("receivedAt"), now),
            "eligible_expiry": min(eligible_expiries, default=None),
        }
    return {
        "state": "CACHE_REACHABLE",
        "indices": report,
        "missing_for_paper_fills": ["CLOSED_5_MINUTE_INPUTS", "TWO_SIDED_LOT_DEPTH"],
    }


def main() -> int:
    try:
        response = requests.get(SOURCE_URL, timeout=8, allow_redirects=False)
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid feed payload")
    except (requests.RequestException, ValueError) as error:
        print(json.dumps({"state": "FEED_UNAVAILABLE", "error_type": type(error).__name__}))
        return 1

    if response.ok or payload.get("error") == "OUTSIDE_OPERATING_HOURS":
        result = inspect_feed(payload, datetime.now(IST))
    else:
        result = {"state": "HTTP_ERROR", "http_status": response.status_code}
    print(json.dumps(result))
    return 0 if result["state"] in ("CACHE_REACHABLE", "OUTSIDE_OPERATING_HOURS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
