"""长历史 K 线拉取与缓存（2026-12-11 新增）。

数据源：data-api.binance.vision 现货 K 线（本机 fapi / api.binance.com 451/418，
唯一可用源）。按 endTime 向前分页，每页 1000 根，缓存为 data/history/<SYM>_<IV>.csv.gz
（已加入 .gitignore，不随仓库发布）。再次调用只补拉缺口（向前补更早、向后补最新）。

用法：
  python -m src.history --symbols BTCUSDT,ETHUSDT,SOLUSDT --intervals 1h,4h,1d --days 1095
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
HIST_DIR = ROOT / "data" / "history"
VISION_KLINES = "https://data-api.binance.vision/api/v3/klines"
INTERVAL_MS = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000,
}
COLS = ["open_time_ms", "open", "high", "low", "close", "volume", "close_time_ms"]


def _path(symbol: str, interval: str) -> Path:
    return HIST_DIR / f"{symbol.upper()}_{interval}.csv.gz"


def _get(params: dict, retries: int = 4) -> list:
    last: Exception | None = None
    for k in range(retries):
        try:
            r = requests.get(VISION_KLINES, params=params, timeout=30,
                             headers={"User-Agent": "four-door-desk/history"})
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, list) else []
        except Exception as e:  # 网络抖动重试
            last = e
            time.sleep(1.5 * (k + 1))
    raise RuntimeError(f"拉取失败 {params}: {last}")


def _to_df(raw: list) -> pd.DataFrame:
    if not raw:
        return pd.DataFrame(columns=COLS)
    df = pd.DataFrame([[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]),
                        float(x[5]), int(x[6])] for x in raw], columns=COLS)
    return df


def _fetch_range(symbol: str, interval: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    """拉取 [start_ms, end_ms] 区间（按 startTime 向后翻页）。"""
    step = INTERVAL_MS[interval]
    out: list[pd.DataFrame] = []
    cur = start_ms
    while cur <= end_ms:
        raw = _get({"symbol": symbol.upper(), "interval": interval, "startTime": cur,
                    "endTime": end_ms, "limit": 1000})
        if not raw:
            break
        df = _to_df(raw)
        out.append(df)
        nxt = int(df["open_time_ms"].iloc[-1]) + step
        if nxt <= cur or len(raw) < 1000:
            break
        cur = nxt
        time.sleep(0.15)
    if not out:
        return pd.DataFrame(columns=COLS)
    return pd.concat(out, ignore_index=True)


def load_history(symbol: str, interval: str, days: int = 1095, refresh: bool = True) -> pd.DataFrame:
    """返回最近 `days` 天的已收盘 K（列：open_time_ms/open/high/low/close/volume/close_time_ms）。"""
    if interval not in INTERVAL_MS:
        raise ValueError(f"不支持的周期 {interval}")
    HIST_DIR.mkdir(parents=True, exist_ok=True)
    path = _path(symbol, interval)
    now_ms = int(time.time() * 1000)
    want_start = now_ms - int(days) * 86_400_000
    cached = pd.read_csv(path) if path.is_file() else pd.DataFrame(columns=COLS)
    parts = [cached]
    changed = False
    if refresh or cached.empty:
        if cached.empty:
            parts.append(_fetch_range(symbol, interval, want_start, now_ms))
            changed = True
        else:
            first = int(cached["open_time_ms"].iloc[0])
            last = int(cached["open_time_ms"].iloc[-1])
            if first > want_start + INTERVAL_MS[interval]:
                parts.append(_fetch_range(symbol, interval, want_start, first - 1))
                changed = True
            if last + INTERVAL_MS[interval] < now_ms:
                parts.append(_fetch_range(symbol, interval, last + 1, now_ms))
                changed = True
    if changed:
        df = pd.concat([p for p in parts if not p.empty], ignore_index=True) if any(not p.empty for p in parts) else cached
        df = df.drop_duplicates("open_time_ms").sort_values("open_time_ms").reset_index(drop=True)
        if not df.empty:
            tmp = path.with_suffix(".tmp.gz")
            df.to_csv(tmp, index=False, compression="gzip")
            tmp.replace(path)
    else:
        df = cached
    df = df.loc[(df["close_time_ms"] < now_ms) & (df["open_time_ms"] >= want_start)].reset_index(drop=True)
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)
    return df


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="拉取长历史 K 线到 data/history/")
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT")
    ap.add_argument("--intervals", default="1h,4h,1d")
    ap.add_argument("--days", type=int, default=1095)
    a = ap.parse_args(argv)
    for s in [x.strip().upper() for x in a.symbols.split(",") if x.strip()]:
        for iv in [x.strip() for x in a.intervals.split(",") if x.strip()]:
            df = load_history(s, iv, a.days)
            if df.empty:
                print(f"{s} {iv}: 无数据")
                continue
            t0 = pd.to_datetime(df["open_time_ms"].iloc[0], unit="ms")
            t1 = pd.to_datetime(df["open_time_ms"].iloc[-1], unit="ms")
            print(f"{s} {iv}: {len(df)} 根  {t0:%Y-%m-%d} → {t1:%Y-%m-%d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
