"""用 pandas/numpy 实现 MACD、EMA、ATR、RSI 与成交量均线。不依赖 TA-Lib。"""

from __future__ import annotations

import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    """标准 EMA：alpha = 2/(period+1)，adjust=False 与常见行情软件一致。"""
    period = int(period)
    return series.astype(float).ewm(span=period, adjust=False).mean()


def macd(
    close: pd.Series,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """MACD(fast, slow, signal)：DIF = EMA_fast - EMA_slow，DEA = EMA(DIF, signal)，柱 = DIF - DEA。"""
    dif = ema(close, fast) - ema(close, slow)
    dea = ema(dif, signal)
    hist = dif - dea
    return dif, dea, hist


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """ATR：真实波幅的 EMA。"""
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return ema(tr, period)


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """RSI：平均涨跌用 Wilder 平滑（alpha=1/period 的 EWM）。"""
    period = int(period)
    delta = close.astype(float).diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    # 用 numpy NaN，避免 pd.NA 导致后续 float() 抛 NAType
    avg_loss = avg_loss.replace(0.0, float("nan"))
    rs = avg_gain / avg_loss
    out = 100.0 - (100.0 / (1.0 + rs))
    # 平均跌幅为 0 且有上涨时视为 100，否则保持 NaN
    out = out.where(~((avg_gain > 0) & avg_loss.isna()), 100.0)
    return out.astype("float64")


def add_indicators(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """增加 dif / dea / macd_hist / ema / ema50 / ema200 / atr / rsi / vol_sma。"""
    ind = cfg.get("indicators", {})
    out = df.copy()
    close = out["close"]
    out["dif"], out["dea"], out["macd_hist"] = macd(
        close,
        int(ind.get("macd_fast", 12)),
        int(ind.get("macd_slow", 26)),
        int(ind.get("macd_signal", 9)),
    )
    ema_p = int(ind.get("ema_period", 20))
    out["ema"] = ema(close, ema_p)
    out["ema50"] = ema(close, int(ind.get("ema50_period", 50)))
    out["ema200"] = ema(close, int(ind.get("ema200_period", 200)))
    out["atr"] = atr(out, int(ind.get("atr_period", 14)))
    out["rsi"] = rsi(close, int(ind.get("rsi_period", 14)))
    vol_p = int(ind.get("vol_sma_period", 20))
    if "volume" in out.columns:
        out["vol_sma"] = out["volume"].astype(float).rolling(vol_p, min_periods=max(5, vol_p // 2)).mean()
    else:
        out["vol_sma"] = float("nan")
    return out
