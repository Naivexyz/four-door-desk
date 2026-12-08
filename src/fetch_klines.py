"""从币安公开接口拉取已收盘 K 线。不使用 API Key，不下单。

带进程内缓存与简单节流，避免交易对变多后把公开接口打满。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests


INTERVAL_MAP = {
    # 2026-12-08：1m/5m 可由 scan.scalp_intervals 进扫描（默认仅合约）；30m 仍主要看图
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "4h": "4h",
    "1d": "1d",
}

INTERVAL_MS = {
    "1m": 60 * 1000,
    "5m": 5 * 60 * 1000,
    "15m": 15 * 60 * 1000,
    "30m": 30 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}

# 缓存存活：短周期短一些；若已有新的已收盘棒则会提前失效
CACHE_TTL_SEC = {
    "1m": 15,
    "5m": 30,
    "15m": 45,
    "30m": 60,
    "1h": 180,
    "4h": 600,
    "1d": 1800,
}


class KlineFetchError(RuntimeError):
    """行情拉取失败。"""


_session: requests.Session | None = None
_session_lock = threading.Lock()
_rate_lock = threading.Lock()
_rate_next = 0.0
_inflight = threading.Semaphore(5)
_cache: dict[tuple[str, str, str, int], tuple[float, pd.DataFrame]] = {}
_cache_lock = threading.Lock()
MIN_INTERVAL_SEC = 0.12  # 约每秒 8 次，现货/合约共用；略降以避免 IP 418 封禁

# 主 endpoint 被 418/403 时的备用（不改 config.yaml）
_FALLBACK_URLS = {
    "futures_um": [
        "https://fapi1.binance.com/fapi/v1/klines",
        "https://fapi2.binance.com/fapi/v1/klines",
        "https://fapi3.binance.com/fapi/v1/klines",
    ],
    "spot": [
        "https://api1.binance.com/api/v3/klines",
        "https://api2.binance.com/api/v3/klines",
        "https://api3.binance.com/api/v3/klines",
        "https://data-api.binance.vision/api/v3/klines",
    ],
}


def _get_session() -> requests.Session:
    global _session
    with _session_lock:
        if _session is None:
            s = requests.Session()
            s.headers.update({"User-Agent": "channel-signal/1.1 (local research; no trading)"})
            _session = s
        return _session


def _rate_wait() -> None:
    global _rate_next
    with _rate_lock:
        now = time.monotonic()
        wait = _rate_next - now
        if wait > 0:
            time.sleep(wait)
        _rate_next = max(_rate_next, time.monotonic()) + MIN_INTERVAL_SEC


def cache_key(symbol: str, interval: str, market: str, limit: int, include_forming: bool = False) -> tuple:
    return (symbol.upper(), interval, market, int(limit), bool(include_forming))


def _cache_fresh(entry: tuple[float, pd.DataFrame], interval: str) -> bool:
    fetched_at, df = entry
    if df is None or df.empty:
        return False
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    last_close = int(df["close_time_ms"].iloc[-1])
    step = INTERVAL_MS.get(interval, 60 * 60 * 1000)
    # 已有更新的已收盘棒时必须重拉
    if now_ms - last_close >= step + 1500:
        return False
    ttl = CACHE_TTL_SEC.get(interval, 60)
    return (time.time() - fetched_at) < ttl


def clear_kline_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _seed_path(symbol: str, market: str, interval: str) -> "Path | None":
    try:
        from pathlib import Path
        # D:\\channel-signal\\var\\kline_seed\\SYMBOL_market_interval.json
        root = Path(__file__).resolve().parents[1]
        return root / "var" / "kline_seed" / f"{symbol.upper()}_{market}_{interval}.json"
    except Exception:
        return None


def _load_seed_klines(symbol: str, market: str, interval: str, limit: int):
    """Last-resort: local seed JSON (same shape as Binance klines array)."""
    path = _seed_path(symbol, market, interval)
    if path is None or not path.is_file():
        return None
    try:
        import json
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list) and raw:
            return raw[-int(limit) :] if limit and len(raw) > limit else raw
    except Exception:
        return None
    return None


def fetch_klines(
    symbol: str,
    interval: str,
    market: str,
    limit: int,
    endpoints: dict,
    tz_name: str = "Asia/Shanghai",
    timeout: int = 8,
    retries: int = 2,
    quick_fallback: bool = False,
    use_cache: bool = True,
    include_forming: bool = False,
) -> pd.DataFrame:
    """拉取 K 线。默认丢弃尚未收盘的最后一根；include_forming=True 时保留当前棒。

    现货: GET /api/v3/klines
    U本位合约: GET /fapi/v1/klines
    """
    if interval not in INTERVAL_MAP:
        raise ValueError(f"不支持的周期: {interval}")
    if market not in endpoints:
        raise ValueError(f"未知市场: {market}")

    key = cache_key(symbol, interval, market, limit, include_forming)
    if use_cache:
        with _cache_lock:
            entry = _cache.get(key)
        if entry and _cache_fresh(entry, interval):
            return entry[1].copy()

    primary = endpoints[market]
    urls = [primary] + [u for u in _FALLBACK_URLS.get(market, []) if u != primary]
    params = {
        "symbol": symbol.upper(),
        "interval": INTERVAL_MAP[interval],
        "limit": int(limit),
    }

    last_err: Exception | None = None
    session = _get_session()
    raw = None
    used_seed = False
    for attempt in range(1, retries + 1):
        url = urls[(attempt - 1) % len(urls)]
        try:
            _inflight.acquire()
            try:
                _rate_wait()
                resp = session.get(url, params=params, timeout=timeout)
            finally:
                _inflight.release()
            if resp.status_code in (418, 403, 429):
                # IP 限流 / WAF：换备用域名并退避
                time.sleep(min(2.0, 0.8 * attempt))
                raise KlineFetchError(f"HTTP {resp.status_code} 限制 ({url})")
            resp.raise_for_status()
            raw = resp.json()
            if not isinstance(raw, list) or not raw:
                raise KlineFetchError(f"{symbol} {market} {interval} 返回空数据")
            break
        except Exception as exc:  # noqa: BLE001 — 网络层统一重试
            last_err = exc
            # 有本地种子时：交互路径第一次失败就回退，避免 418 长重试卡住出图
            if attempt == retries or quick_fallback:
                seeded = _load_seed_klines(symbol, market, interval, limit)
                if seeded is not None:
                    raw = seeded
                    used_seed = True
                    last_err = None
                    break
                if attempt == retries:
                    raise KlineFetchError(
                        f"拉取 {symbol} {market} {interval} 失败（已重试 {retries} 次）: {exc}"
                    ) from exc
            time.sleep(min(1.0, 0.4 * attempt))
    else:
        raise KlineFetchError(str(last_err))
    if raw is None:
        raise KlineFetchError(str(last_err) if last_err else "无数据")

    rows = []
    for item in raw:
        rows.append(
            {
                "open_time_ms": int(item[0]),
                "open": float(item[1]),
                "high": float(item[2]),
                "low": float(item[3]),
                "close": float(item[4]),
                "volume": float(item[5]),
                "close_time_ms": int(item[6]),
            }
        )
    df = pd.DataFrame(rows)
    tz = ZoneInfo(tz_name)
    df["open_time"] = pd.to_datetime(df["open_time_ms"], unit="ms", utc=True).dt.tz_convert(tz)
    df["close_time"] = pd.to_datetime(df["close_time_ms"], unit="ms", utc=True).dt.tz_convert(tz)

    now_utc = datetime.now(timezone.utc)
    closed = df["close_time_ms"] < int(now_utc.timestamp() * 1000)
    if include_forming:
        # 保留未收盘当前棒，供均线压制看当日冲高回落；扫描默认仍只用不含当前棒的结果。
        if not closed.any() and df.empty:
            raise KlineFetchError(f"{symbol} {market} {interval} 没有 K 线")
    else:
        df = df.loc[closed].reset_index(drop=True)
        if df.empty:
            raise KlineFetchError(f"{symbol} {market} {interval} 没有已收盘 K 线")

    if use_cache:
        with _cache_lock:
            _cache[key] = (time.time(), df)
    # refresh on-disk seed for offline / IP-ban fallback
    try:
        sp = _seed_path(symbol, market, interval)
        if sp is not None:
            sp.parent.mkdir(parents=True, exist_ok=True)
            # store raw-like rows from df for next seed load — keep binance array shape if we still have raw
            import json
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            arr = []
            for _, row in df.iterrows():
                # 种子只存已收盘，避免把未收盘棒固化
                if int(row["close_time_ms"]) >= now_ms:
                    continue
                arr.append([
                    int(row["open_time_ms"]),
                    str(row["open"]),
                    str(row["high"]),
                    str(row["low"]),
                    str(row["close"]),
                    str(row["volume"]),
                    int(row["close_time_ms"]),
                ])
            sp.write_text(json.dumps(arr), encoding="utf-8")
    except Exception:
        pass
    df.attrs["kline_source"] = "seed" if used_seed else "live"
    return df.copy()
