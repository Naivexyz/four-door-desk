"""纸面下单过滤器：公开拉取币安 exchangeInfo（无需 API Key），按 stepSize/minQty/MIN_NOTIONAL 取整。"""

from __future__ import annotations

import threading
import time
from typing import Any

import requests

_lock = threading.Lock()
_cache: dict[tuple[str, str], dict[str, Any]] = {}
_cache_ts: dict[tuple[str, str], float] = {}
_CACHE_TTL = 3600.0

_FUT_INFO_URLS = (
    "https://fapi.binance.com/fapi/v1/exchangeInfo",
    "https://fapi1.binance.com/fapi/v1/exchangeInfo",
    "https://fapi2.binance.com/fapi/v1/exchangeInfo",
)
_SPOT_INFO_URLS = (
    "https://api.binance.com/api/v3/exchangeInfo",
    "https://api1.binance.com/api/v3/exchangeInfo",
)

_DEFAULT = {
    "qty_step": 0.001,
    "qty_min": 0.001,
    "qty_prec": 3,
    "min_notional": 5.0,
    "source": "default",
}


def _round_step(qty: float, step: float) -> float:
    if step <= 0:
        return qty
    n = int(qty / step + 1e-12)
    return n * step


def _parse_symbol_meta(meta: dict[str, Any]) -> dict[str, Any]:
    parsed: dict[str, Any] = {
        "qty_step": 0.001,
        "qty_min": 0.0,
        "qty_prec": int(meta.get("quantityPrecision") or 3),
        "min_notional": 5.0,
        "source": "exchangeInfo",
    }
    for flt in meta.get("filters") or []:
        t = flt.get("filterType")
        if t in {"LOT_SIZE", "MARKET_LOT_SIZE"}:
            parsed["qty_step"] = float(flt.get("stepSize") or parsed["qty_step"])
            parsed["qty_min"] = float(flt.get("minQty") or 0)
        if t in {"MIN_NOTIONAL", "NOTIONAL"}:
            parsed["min_notional"] = float(
                flt.get("minNotional") or flt.get("notional") or parsed["min_notional"]
            )
    return parsed


def _fetch_filters(market: str, symbol: str) -> dict[str, Any] | None:
    symbol = symbol.upper()
    session = requests.Session()
    session.headers.update({"User-Agent": "channel-signal/paper-filters", "Accept": "application/json"})
    try:
        if market == "spot":
            for url in _SPOT_INFO_URLS:
                try:
                    r = session.get(url, params={"symbol": symbol}, timeout=8)
                    if r.status_code != 200:
                        continue
                    info = r.json()
                    symbols = info.get("symbols") or []
                    meta = next((x for x in symbols if x.get("symbol") == symbol), None)
                    if meta:
                        return _parse_symbol_meta(meta)
                except Exception:
                    continue
        else:
            for url in _FUT_INFO_URLS:
                try:
                    r = session.get(url, timeout=12)
                    if r.status_code != 200:
                        continue
                    info = r.json()
                    symbols = info.get("symbols") or []
                    meta = next((x for x in symbols if x.get("symbol") == symbol), None)
                    if meta:
                        return _parse_symbol_meta(meta)
                except Exception:
                    continue
    finally:
        session.close()
    return None


def get_filters(market: str, symbol: str) -> dict[str, Any]:
    key = (market, symbol.upper())
    now = time.time()
    with _lock:
        ts = _cache_ts.get(key, 0.0)
        if key in _cache and now - ts < _CACHE_TTL:
            return dict(_cache[key])
    parsed = _fetch_filters(market, symbol) or dict(_DEFAULT)
    with _lock:
        _cache[key] = parsed
        _cache_ts[key] = now
    return dict(parsed)


def round_qty_for_paper(market: str, symbol: str, qty: float) -> tuple[float, dict[str, Any]]:
    """向下取整到 stepSize；返回 (qty, filters)。"""
    flt = get_filters(market, symbol)
    step = float(flt.get("qty_step") or 0.001)
    prec = int(flt.get("qty_prec") or 3)
    q = _round_step(float(qty), step)
    q = float(f"{q:.{prec}f}")
    return q, flt


def validate_order_notional(market: str, symbol: str, qty: float, price: float) -> tuple[bool, str, dict[str, Any]]:
    """检查 qty/minQty/minNotional。通过返回 (True, '', filters)。"""
    q, flt = round_qty_for_paper(market, symbol, qty)
    if q <= 0:
        return False, "数量取整后为 0", flt
    min_qty = float(flt.get("qty_min") or 0)
    if q < min_qty:
        return False, f"数量 {q} 低于最小下单量 {min_qty}", flt
    notional = q * float(price)
    min_n = float(flt.get("min_notional") or 0)
    if notional < min_n:
        return False, f"名义 {notional:.4f} 低于下限 {min_n}", flt
    return True, "", {**flt, "qty_rounded": q}
