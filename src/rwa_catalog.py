"""RWA / TradFi 只读目录（Phase A，2026-12-08）。

来源：币安 U 本位公开 exchangeInfo（contractType == TRADIFI_PERPETUAL 且 status == TRADING），
附带 24h 合约成交额用于排序。只读展示用，不加入 60 秒扫描 universe，不参与纸面记账，不下单。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parents[1]
CACHE_PATH = ROOT / "var" / "rwa_catalog.json"
TTL_SEC = 600

EXINFO_URLS = (
    "https://fapi.binance.com/fapi/v1/exchangeInfo",
    "https://fapi1.binance.com/fapi/v1/exchangeInfo",
    "https://fapi2.binance.com/fapi/v1/exchangeInfo",
)
TICKER_URLS = (
    "https://fapi.binance.com/fapi/v1/ticker/24hr",
    "https://fapi1.binance.com/fapi/v1/ticker/24hr",
    "https://fapi2.binance.com/fapi/v1/ticker/24hr",
)

SUBTYPE_CN = {
    "EQUITY": "美股",
    "HK_EQUITY": "港股",
    "KR_EQUITY": "韩股",
    "TW_EQUITY": "台股",
    "CN_EQUITY": "A股",
    "COMMODITY": "商品",
    "INDEX": "指数",
    "FX": "外汇",
    "PREMARKET": "盘前",
}

_lock = threading.Lock()
_mem: dict[str, Any] = {"ts": 0.0, "data": None}


def _get_json(urls: tuple[str, ...], timeout: float = 12.0) -> Any:
    last: Exception | None = None
    for url in urls:
        try:
            r = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code in (418, 403, 429):
                last = RuntimeError(f"HTTP {r.status_code} {url}")
                continue
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise RuntimeError(f"币安公开接口不可用: {last}")


def _desk_symbols(cfg: dict | None) -> set[str]:
    out: set[str] = set()
    uni = (cfg or {}).get("universe") or {}
    for rows in uni.values():
        for row in rows or []:
            sym = row.get("symbol") if isinstance(row, dict) else row
            if sym:
                out.add(str(sym).upper())
    return out


def build_catalog(cfg: dict | None = None) -> dict[str, Any]:
    info = _get_json(EXINFO_URLS)
    vols: dict[str, float] = {}
    chg: dict[str, float] = {}
    last_px: dict[str, float] = {}
    try:
        for t in _get_json(TICKER_URLS) or []:
            sym = str(t.get("symbol") or "").upper()
            try:
                vols[sym] = float(t.get("quoteVolume") or 0)
                chg[sym] = float(t.get("priceChangePercent") or 0)
                last_px[sym] = float(t.get("lastPrice") or 0)
            except (TypeError, ValueError):
                continue
    except Exception:
        pass
    desk = _desk_symbols(cfg)
    items: list[dict[str, Any]] = []
    for s in info.get("symbols") or []:
        if s.get("contractType") != "TRADIFI_PERPETUAL" or s.get("status") != "TRADING":
            continue
        if str(s.get("quoteAsset") or "").upper() != "USDT":
            continue
        sym = str(s.get("symbol") or "").upper()
        ut = str(s.get("underlyingType") or "")
        items.append(
            {
                "symbol": sym,
                "name": str(s.get("baseAsset") or sym.replace("USDT", "")),
                "market": "futures_um",
                "markets": ["futures_um"],
                "category": "rwa",
                "category_cn": "RWA",
                "underlying_type": ut,
                "subtype_cn": SUBTYPE_CN.get(ut, ut or "其他"),
                "quote_volume_24h": vols.get(sym),
                "change_pct_24h": chg.get(sym),
                "last_price": last_px.get(sym),
                "in_desk_universe": sym in desk,
            }
        )
    items.sort(key=lambda x: -(x.get("quote_volume_24h") or 0))
    for i, it in enumerate(items, 1):
        it["volume_rank"] = i
    counts: dict[str, int] = {}
    for it in items:
        counts[it["subtype_cn"]] = counts.get(it["subtype_cn"], 0) + 1
    now = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "ok": True,
        "read_only": True,
        "source": "Binance USDT-M exchangeInfo · contractType=TRADIFI_PERPETUAL · status=TRADING",
        "note": "只读目录：不加入 60 秒扫描名单，不参与纸面记账，不下单。点选后按需拉 K 线。",
        "updated_at": now,
        "count": len(items),
        "subtype_counts": counts,
        "in_desk_count": sum(1 for it in items if it["in_desk_universe"]),
        "items": items,
    }


def _load_disk() -> dict[str, Any] | None:
    try:
        if CACHE_PATH.is_file():
            return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


def get_catalog(cfg: dict | None = None, refresh: bool = False) -> dict[str, Any]:
    with _lock:
        now = time.time()
        if not refresh and _mem["data"] is not None and now - _mem["ts"] < TTL_SEC:
            return _mem["data"]
        try:
            data = build_catalog(cfg)
            _mem["data"] = data
            _mem["ts"] = now
            try:
                CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
                CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception:
                pass
            return data
        except Exception as exc:  # noqa: BLE001
            stale = _mem["data"] or _load_disk()
            if stale:
                out = dict(stale)
                out["stale"] = True
                out["error"] = str(exc)
                return out
            return {"ok": False, "read_only": True, "error": str(exc), "items": [], "count": 0}