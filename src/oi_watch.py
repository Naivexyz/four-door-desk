"""OI 异动盯盘：币安公开 openInterest / openInterestHist，只读展示，不参与开平仓。"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Iterable

import requests

from .livefeed import LIVE
from .universe import load_universe

FAPI_OI = "https://fapi.binance.com/fapi/v1/openInterest"
FAPI_OI_HIST = "https://fapi.binance.com/futures/data/openInterestHist"
_SESSION_HEADERS = {
    "User-Agent": "channel-signal/1.4 (public oi-watch; no trading)",
    "Accept": "application/json",
}

# 默认阈值：超过才标「OI 异动」，避免满屏闪。
_DEFAULT_THRESHOLDS = {"5m": 0.02, "15m": 0.05, "1h": 0.08}
# 用 5m 历史桶推算：1 根≈5m，3 根≈15m，12 根≈1h。
_LOOKBACK_BARS = {"5m": 1, "15m": 3, "1h": 12}

_lock = threading.RLock()
_session: requests.Session | None = None
_cache: dict[str, dict[str, Any]] = {}
_meta: dict[str, Any] = {
    "ts": 0.0,
    "error": None,
    "refreshing": False,
    "watchlist": [],
    "alerts": [],
}
_stop = threading.Event()
_started = False


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        s.headers.update(_SESSION_HEADERS)
        _session = s
    return _session


def _cfg(cfg: dict | None) -> dict[str, Any]:
    raw = (cfg or {}).get("oi_watch") or {}
    th = dict(_DEFAULT_THRESHOLDS)
    user_th = raw.get("thresholds") or {}
    for k in ("5m", "15m", "1h"):
        if k in user_th and user_th[k] is not None:
            try:
                th[k] = float(user_th[k])
            except (TypeError, ValueError):
                pass
    return {
        "enabled": bool(raw.get("enabled", True)),
        "refresh_seconds": max(30, int(raw.get("refresh_seconds", 60) or 60)),
        "workers": max(1, min(6, int(raw.get("workers", 3) or 3))),
        "request_pause_ms": max(0, int(raw.get("request_pause_ms", 80) or 80)),
        "hist_period": str(raw.get("hist_period", "5m") or "5m"),
        "hist_limit": max(14, int(raw.get("hist_limit", 14) or 14)),
        "thresholds": th,
    }


def _to_float(v: Any) -> float | None:
    try:
        if v is None or v == "":
            return None
        n = float(v)
        if n != n:  # NaN
            return None
        return n
    except (TypeError, ValueError):
        return None


def _fmt_pct(pct: float | None) -> str:
    if pct is None:
        return "—"
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct * 100:.2f}%"


def _fmt_compact(n: float | None) -> str:
    if n is None:
        return "—"
    abs_n = abs(n)
    sign = "-" if n < 0 else ""
    if abs_n >= 1e9:
        return f"{sign}{abs_n / 1e9:.2f}B"
    if abs_n >= 1e6:
        return f"{sign}{abs_n / 1e6:.2f}M"
    if abs_n >= 1e3:
        return f"{sign}{abs_n / 1e3:.1f}K"
    if abs_n >= 1:
        return f"{sign}{abs_n:.2f}"
    return f"{sign}{abs_n:.4g}"


def _empty_row(symbol: str, note: str = "暂无数据") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "ok": False,
        "oi": None,
        "oi_value": None,
        "mark": None,
        "chg": {
            "5m": {"pct": None, "qty_delta": None, "value_delta": None, "alert": False},
            "15m": {"pct": None, "qty_delta": None, "value_delta": None, "alert": False},
            "1h": {"pct": None, "qty_delta": None, "value_delta": None, "alert": False},
        },
        "alert": False,
        "alert_periods": [],
        "label": "",
        "short_label": "",
        "updated_ts": 0.0,
        "note": note,
    }


def build_watchlist(cfg: dict, extra_symbols: Iterable[str] | None = None) -> list[str]:
    """扫描池（有 U 本位合约的）+ 纸面/额外持仓标的。"""
    seen: set[str] = set()
    out: list[str] = []
    try:
        for inst in load_universe(cfg):
            markets = getattr(inst, "markets", None) or []
            if "futures_um" not in markets and "futures" not in markets:
                continue
            sym = str(getattr(inst, "symbol", "") or "").upper()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            out.append(sym)
    except Exception:
        pass
    for raw in extra_symbols or []:
        sym = str(raw or "").upper().strip()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        out.append(sym)
    # 纸面仓位
    try:
        from .ledger import PaperLedger

        ledger = PaperLedger.load(cfg)
        for key, pos in (getattr(ledger, "positions", None) or {}).items():
            if not pos:
                continue
            sym = str(pos.get("symbol") or "").upper()
            mkt = str(pos.get("market") or "")
            if "future" not in mkt and mkt not in ("futures_um", "um", ""):
                # 现货纸面仓也可看合约 OI（同标的），仍纳入
                pass
            if sym and sym not in seen:
                seen.add(sym)
                out.append(sym)
    except Exception:
        pass
    out.sort()
    return out


def _mark_price(symbol: str) -> float | None:
    try:
        q = LIVE.quotes() or {}
        for key in (f"{symbol}|futures_um", f"{symbol}|um"):
            rec = q.get(key)
            if isinstance(rec, dict) and rec.get("price") is not None:
                return _to_float(rec.get("price"))
            if isinstance(rec, (int, float)):
                return float(rec)
    except Exception:
        pass
    return None


def _get_json(url: str, timeout: float = 10.0) -> Any:
    resp = _get_session().get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _fetch_one(symbol: str, conf: dict[str, Any]) -> dict[str, Any]:
    row = _empty_row(symbol)
    try:
        oi_raw = _get_json(f"{FAPI_OI}?symbol={symbol}", timeout=10)
        oi_qty = _to_float((oi_raw or {}).get("openInterest"))
        pause = conf["request_pause_ms"] / 1000.0
        if pause:
            time.sleep(pause)
        hist = _get_json(
            f"{FAPI_OI_HIST}?symbol={symbol}&period={conf['hist_period']}&limit={conf['hist_limit']}",
            timeout=12,
        )
        if not isinstance(hist, list) or not hist:
            row["note"] = "暂无数据（历史为空）"
            if oi_qty is not None:
                row["oi"] = oi_qty
                mark = _mark_price(symbol)
                row["mark"] = mark
                if mark is not None:
                    row["oi_value"] = oi_qty * mark
                row["ok"] = True
                row["updated_ts"] = time.time()
                row["note"] = "仅有当前 OI，缺历史"
            return row

        hist = [h for h in hist if isinstance(h, dict)]
        latest = hist[-1]
        hist_oi = _to_float(latest.get("sumOpenInterest"))
        hist_val = _to_float(latest.get("sumOpenInterestValue"))
        cur_oi = oi_qty if oi_qty is not None else hist_oi
        mark = _mark_price(symbol)
        if mark is None and cur_oi and hist_oi and hist_val and hist_oi > 0:
            mark = hist_val / hist_oi
        cur_val = None
        if cur_oi is not None and mark is not None:
            cur_val = cur_oi * mark
        elif hist_val is not None:
            cur_val = hist_val

        thresholds = conf["thresholds"]
        chg: dict[str, Any] = {}
        alert_periods: list[str] = []
        label_bits: list[str] = []

        for period, bars in _LOOKBACK_BARS.items():
            slot = {"pct": None, "qty_delta": None, "value_delta": None, "alert": False}
            idx = -1 - bars
            if abs(idx) <= len(hist):
                old = hist[idx]
                old_oi = _to_float(old.get("sumOpenInterest"))
                old_val = _to_float(old.get("sumOpenInterestValue"))
                if cur_oi is not None and old_oi is not None and old_oi > 0:
                    pct = (cur_oi - old_oi) / old_oi
                    slot["pct"] = pct
                    slot["qty_delta"] = cur_oi - old_oi
                    if cur_val is not None and old_val is not None:
                        slot["value_delta"] = cur_val - old_val
                    thr = float(thresholds.get(period, 0.0) or 0.0)
                    if thr > 0 and abs(pct) >= thr:
                        slot["alert"] = True
                        alert_periods.append(period)
                        arrow = "↑" if pct >= 0 else "↓"
                        label_bits.append(f"{period}{arrow}{_fmt_pct(pct)}")
            chg[period] = slot

        row.update(
            {
                "ok": cur_oi is not None,
                "oi": cur_oi,
                "oi_value": cur_val,
                "mark": mark,
                "chg": chg,
                "alert": bool(alert_periods),
                "alert_periods": alert_periods,
                "label": ("OI异动 " + " ".join(label_bits)) if label_bits else "",
                "short_label": ("OI " + " ".join(label_bits)) if label_bits else "",
                "updated_ts": time.time(),
                "note": None if cur_oi is not None else "暂无数据",
            }
        )
        return row
    except Exception as exc:
        row["note"] = f"暂无数据（{exc}）"
        row["updated_ts"] = time.time()
        return row


def refresh(cfg: dict, symbols: list[str] | None = None, force: bool = False) -> dict[str, Any]:
    conf = _cfg(cfg)
    if not conf["enabled"]:
        return snapshot(cfg)

    with _lock:
        if _meta.get("refreshing") and not force:
            return snapshot(cfg)
        age = time.time() - float(_meta.get("ts") or 0)
        if not force and _cache and age < conf["refresh_seconds"] * 0.7:
            return snapshot(cfg)
        _meta["refreshing"] = True

    watch = symbols or build_watchlist(cfg)
    errors: list[str] = []
    fresh: dict[str, dict[str, Any]] = {}
    try:
        workers = min(conf["workers"], max(1, len(watch)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_fetch_one, sym, conf): sym for sym in watch}
            for fut in as_completed(futs):
                sym = futs[fut]
                try:
                    fresh[sym] = fut.result()
                except Exception as exc:
                    fresh[sym] = _empty_row(sym, f"暂无数据（{exc}）")
                    errors.append(f"{sym}: {exc}")
        alerts = [
            {
                "symbol": row["symbol"],
                "label": row.get("label") or "",
                "short_label": row.get("short_label") or "",
                "alert_periods": list(row.get("alert_periods") or []),
                "oi": row.get("oi"),
                "oi_value": row.get("oi_value"),
                "chg": row.get("chg") or {},
            }
            for row in fresh.values()
            if row.get("alert")
        ]
        alerts.sort(key=lambda a: a["symbol"])
        with _lock:
            _cache.clear()
            _cache.update(fresh)
            _meta["ts"] = time.time()
            _meta["error"] = "; ".join(errors[:5]) if errors else None
            _meta["watchlist"] = list(watch)
            _meta["alerts"] = alerts
            _meta["refreshing"] = False
    except Exception as exc:
        with _lock:
            _meta["error"] = str(exc)
            _meta["refreshing"] = False
    return snapshot(cfg)


def snapshot(cfg: dict | None = None) -> dict[str, Any]:
    conf = _cfg(cfg)
    with _lock:
        items = {k: dict(v) for k, v in _cache.items()}
        alerts = list(_meta.get("alerts") or [])
        ts = float(_meta.get("ts") or 0)
        err = _meta.get("error")
        refreshing = bool(_meta.get("refreshing"))
        watchlist = list(_meta.get("watchlist") or [])
    return {
        "ok": bool(items) and not (err and not items),
        "enabled": conf["enabled"],
        "thresholds": conf["thresholds"],
        "thresholds_pct": {k: round(v * 100, 2) for k, v in conf["thresholds"].items()},
        "items": items,
        "alerts": alerts,
        "alert_count": len(alerts),
        "watchlist": watchlist,
        "watch_count": len(watchlist),
        "updated_ts": ts,
        "age_sec": round(time.time() - ts, 3) if ts else None,
        "refreshing": refreshing,
        "error": err,
        "source": "binance_fapi_openInterest+openInterestHist",
        "note": "只读盯盘，不参与开平仓",
    }


def get_symbol(symbol: str) -> dict[str, Any] | None:
    sym = str(symbol or "").upper()
    with _lock:
        row = _cache.get(sym)
        return dict(row) if row else None


def loop(cfg: dict) -> None:
    conf = _cfg(cfg)
    if not conf["enabled"]:
        return
    # 启动后稍等 LIVE / 账本就绪，再首刷
    _stop.wait(4)
    while not _stop.is_set():
        try:
            refresh(cfg, force=True)
        except Exception:
            pass
        _stop.wait(max(30, conf["refresh_seconds"]))


def start(cfg: dict) -> None:
    global _started
    with _lock:
        if _started:
            return
        if not _cfg(cfg)["enabled"]:
            return
        _started = True
        _stop.clear()
    threading.Thread(target=loop, args=(cfg,), daemon=True, name="oi-watch").start()


def stop() -> None:
    _stop.set()
