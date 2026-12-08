"""USDT-M 合约 24 小时成交量（币安公开 fapi/v1/ticker/24hr）。不使用 API Key，不下单。"""

from __future__ import annotations

import threading
import time
from typing import Any

import requests

FUT_TICKER_24H = "https://fapi.binance.com/fapi/v1/ticker/24hr"
_SESSION_HEADERS = {
    "User-Agent": "channel-signal/1.3 (public ticker24h; no trading)",
    "Accept": "application/json",
}

_lock = threading.Lock()
_cache: dict[str, Any] = {"ts": 0.0, "payload": None, "error": None}
_TTL_SEC = 60.0
_session: requests.Session | None = None


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        s.headers.update(_SESSION_HEADERS)
        _session = s
    return _session


def _row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "symbol": item.get("symbol") or "",
        "quoteVolume": item.get("quoteVolume"),
        "volume": item.get("volume"),
        "count": item.get("count"),
    }


def futures_ticker_24h(ttl: float = _TTL_SEC, force: bool = False) -> dict[str, Any]:
    now = time.time()
    with _lock:
        payload = _cache["payload"]
        if payload and not force and now - float(_cache["ts"] or 0) < ttl:
            out = dict(payload)
            out["cached"] = True
            out["age_sec"] = round(now - float(_cache["ts"] or 0), 3)
            return out
    try:
        resp = _get_session().get(FUT_TICKER_24H, timeout=12)
        resp.raise_for_status()
        raw = resp.json()
        if not isinstance(raw, list):
            raise RuntimeError("ticker/24hr 返回格式不是列表")
        items: dict[str, dict[str, Any]] = {}
        for rec in raw:
            if not isinstance(rec, dict):
                continue
            sym = str(rec.get("symbol") or "").upper()
            if not sym:
                continue
            items[sym] = _row(rec)
        payload = {
            "ok": True,
            "market": "futures_um",
            "source": "binance_fapi_v1_ticker_24hr",
            "count": len(items),
            "items": items,
            "updated_ts": now,
            "cached": False,
            "error": None,
        }
        with _lock:
            _cache["ts"] = now
            _cache["payload"] = payload
            _cache["error"] = None
        return payload
    except Exception as exc:
        err = str(exc)
        with _lock:
            _cache["error"] = err
            payload = _cache["payload"]
        if payload:
            out = dict(payload)
            out["cached"] = True
            out["stale"] = True
            out["error"] = err
            out["age_sec"] = round(now - float(_cache["ts"] or 0), 3)
            return out
        return {
            "ok": False,
            "market": "futures_um",
            "source": "binance_fapi_v1_ticker_24hr",
            "count": 0,
            "items": {},
            "updated_ts": 0,
            "cached": False,
            "error": err,
        }
