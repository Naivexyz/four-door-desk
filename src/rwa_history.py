"""美股 / RWA 历史 K 线拉取与缓存（2026-12-11 新增）。

数据源：Yahoo Finance v8 公开 chart 接口（免费、无需密钥），
用于把币安 TradFi/RWA 永续标的（config.yaml universe.tradfi）映射到对应美股/ETF/大宗代理，
拉取 5 年日线（1d）与 2 年小时线（1h）进行长周期样本内外回测。

缓存目录：data/history_rwa/<SYMBOL>_<IV>.csv.gz（已加入 .gitignore，不入库）。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
RWA_DIR = ROOT / "data" / "history_rwa"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"

# 币安 TradFi/RWA 永续合约 -> 美股/ETF/商品代理映射（与 config.yaml universe.tradfi 对齐）
RWA_MAP: dict[str, str] = {
    "SPYUSDT": "SPY",      # 标普500
    "QQQUSDT": "QQQ",      # 纳斯达克100
    "TQQQUSDT": "TQQQ",    # 3x 纳指
    "SOXLUSDT": "SOXL",    # 3x 半导体
    "NVDAUSDT": "NVDA",    # 英伟达
    "AMDUSDT": "AMD",      # AMD
    "TSLAUSDT": "TSLA",    # 特斯拉
    "GOOGLUSDT": "GOOGL",  # 谷歌
    "MUUSDT": "MU",        # 美光
    "INTCUSDT": "INTC",    # 英特尔
    "MSTRUSDT": "MSTR",    # MicroStrategy
    "COINUSDT": "COIN",    # Coinbase
    "EWYUSDT": "EWY",      # 韩国 ETF
    "XAUUSDT": "GLD",      # 黄金 RWA 代理
    "XAGUSDT": "SLV",      # 白银 RWA 代理
    "CLUSDT": "USO",       # 原油 RWA 代理
}

DEFAULT_RWA_SYMBOLS = [
    "SPYUSDT", "QQQUSDT", "NVDAUSDT", "AMDUSDT", "TSLAUSDT",
    "GOOGLUSDT", "MUUSDT", "INTCUSDT", "MSTRUSDT", "COINUSDT",
    "SOXLUSDT", "TQQQUSDT", "XAUUSDT", "XAGUSDT", "CLUSDT",
]

COLS = ["open_time_ms", "open", "high", "low", "close", "volume", "close_time_ms"]


def to_yahoo_ticker(symbol: str) -> str:
    s = symbol.strip().upper()
    if s in RWA_MAP:
        return RWA_MAP[s]
    if s.endswith("USDT"):
        return s[:-4]
    return s


def _cache_path(symbol: str, interval: str) -> Path:
    return RWA_DIR / f"{symbol.upper()}_{interval}.csv.gz"


def fetch_yahoo(symbol: str, interval: str = "1d", range_str: str | None = None) -> pd.DataFrame:
    """从 Yahoo Finance v8 拉取单个美股/RWA 标的的历史 K 线。"""
    ticker = to_yahoo_ticker(symbol)
    if range_str is None:
        range_str = "5y" if interval == "1d" else "2y"
    url = YAHOO_URL.format(ticker=ticker)
    last_err: Exception | None = None
    data = None
    for k in range(3):
        try:
            r = requests.get(
                url,
                params={"range": range_str, "interval": interval, "includePrePost": "false"},
                timeout=20,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            r.raise_for_status()
            data = r.json()
            break
        except Exception as exc:
            last_err = exc
            time.sleep(1.2 * (k + 1))
    if data is None:
        raise RuntimeError(f"Yahoo 拉取失败 {symbol}({ticker}) {interval}: {last_err}")
    res = (data.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Yahoo 返回空结果 {symbol}({ticker}) {interval}")
    item = res[0]
    ts = item.get("timestamp") or []
    q = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    adj = ((item.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose")
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []
    step_ms = 86_400_000 if interval == "1d" else 3_600_000
    rows = []
    for i, t in enumerate(ts):
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        lo = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        v = vols[i] if i < len(vols) else 0.0
        if o is None or h is None or lo is None or c is None:
            continue
        # 日线用复权因子按比例调整 OHLC，消除拆股（如 NVDA 10:1）带来的跳空失真
        if interval == "1d" and adj and i < len(adj) and adj[i] is not None and c > 0:
            ratio = float(adj[i]) / float(c)
            o, h, lo, c = float(o) * ratio, float(h) * ratio, float(lo) * ratio, float(adj[i])
        else:
            o, h, lo, c = float(o), float(h), float(lo), float(c)
        t_ms = int(t) * 1000
        rows.append([t_ms, o, h, lo, c, float(v or 0.0), t_ms + step_ms - 1])
    df = pd.DataFrame(rows, columns=COLS)
    df = df.drop_duplicates("open_time_ms").sort_values("open_time_ms").reset_index(drop=True)
    return df


def load_rwa_history(symbol: str, interval: str = "1d", refresh: bool = False) -> pd.DataFrame:
    """加载美股/RWA 历史 K 线，本地有缓存且 refresh=False 时直接读缓存。"""
    RWA_DIR.mkdir(parents=True, exist_ok=True)
    path = _cache_path(symbol, interval)
    if path.is_file() and not refresh:
        df = pd.read_csv(path)
        for c in ("open", "high", "low", "close", "volume"):
            df[c] = df[c].astype(float)
        return df
    df = fetch_yahoo(symbol, interval)
    if not df.empty:
        tmp = path.with_suffix(".tmp.gz")
        df.to_csv(tmp, index=False, compression="gzip")
        tmp.replace(path)
    return df


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="拉取美股/RWA 历史 K 线")
    ap.add_argument("--symbols", default=",".join(DEFAULT_RWA_SYMBOLS))
    ap.add_argument("--intervals", default="1d,1h")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args(argv)
    syms = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    ivs = [x.strip() for x in a.intervals.split(",") if x.strip()]
    for s in syms:
        for iv in ivs:
            try:
                df = load_rwa_history(s, iv, refresh=a.refresh)
                t0 = pd.to_datetime(df["open_time_ms"].iloc[0], unit="ms")
                t1 = pd.to_datetime(df["open_time_ms"].iloc[-1], unit="ms")
                print(f"{s:10s} ({to_yahoo_ticker(s):5s}) {iv}: {len(df):5d} 根  {t0:%Y-%m-%d} → {t1:%Y-%m-%d}")
            except Exception as exc:
                print(f"{s:10s} {iv}: 失败 {exc}")
            time.sleep(0.25)
    return 0


if __name__ == "__main__":
    sys.exit(main())
