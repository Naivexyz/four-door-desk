"""可切换的公开技术策略库。只根据已收盘 K 线回放买卖点与建议止盈/止损，默认不下单。

规则来自公开技术分析（StockCharts / 经典指标定义），不是收益承诺，也不抄袭广告式胜率话术。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .indicators import atr, ema, macd, rsi

MAX_MARKERS = 48
R_MULT = 1.5

# 2026-12-11：精简图表策略切换栏，只保留趋势通道看盘 + 全能投机组合核心指标（EMA9/26、Donchian、Supertrend）
# 早期无效的 macd_cross / ema120_daily 留在 STRATEGIES 里但不占主栏
ACTIVE_STRATEGY_IDS = ("channel_local", "ema_cross", "donchian", "supertrend")
# 2026-12-09：EMA9/26 交叉升为第二方向投票者（带 EMA200 趋势过滤；
# 没选 MACD——假信号多，也没选高一级通道方向——共振判定只拿到本周期一张图）。
# MACD / 日EMA120 仍只做对照与质量参考，不单独定买卖方向。
REFERENCE_STRATEGY_IDS = ("macd_cross", "ema120_daily")
DIRECTION_STRATEGY_IDS = ("channel_local", "ema_cross")

# 均线交叉专用周期（GMGN 常用 9/26）。不要改 indicators.ema_period / ema50_period
# 或这里的 ema(close, 20/50)：那些是通道过滤「收盘站上 EMA20」和默认图线 EMA20/50 用的。
EMA_CROSS_FAST = 9
EMA_CROSS_SLOW = 26

STRATEGIES: list[dict[str, Any]] = [
    {
        "id": "channel_local",
        "name": "本机通道/箱体",
        "short": "通道箱体",
        "source": "本机既有规则（公开通道/箱体结构；MACD / EMA20 仅质量备注）",
        "summary": "买卖方向看通道/箱体结构。MACD、EMA20 只作对照与质量备注，不再单独定方向，也不再凭它们升级为强烈。上轨不做空。",
        "risk": "买：止损放在下轨或近端摆动低点外侧 0.25×ATR，止盈看对轨或 1.5R。卖：止损收回箱底上方，止盈 1.5R。",
    },
    {
        "id": "ema_cross",
        "name": "EMA9/26 交叉",
        "short": "均线交叉",
        "source": "经典均线交叉（StockCharts Moving Average Crossovers）；快线 EMA9、慢线 EMA26（与 GMGN 默认一致），并用 EMA200 作对照过滤。",
        "summary": "第二方向投票者：EMA9 上穿 EMA26 且价格在 EMA200 之上为多，反之为做空；与本机通道/箱体同向才算多策略共振。",
        "risk": "方向票之一；止损看近 10 根摆动，止盈 1.5R。",
    },
    {
        "id": "macd_cross",
        "name": "MACD 金死叉",
        "short": "MACD·对照",
        "source": "Gerald Appel MACD(12,26,9)，公开定义。",
        "summary": "只作对照与质量参考：画出 DIF/DEA/柱。金死叉不再单独标买卖方向，也不参与定方向的共振投票。",
        "risk": "对照用。不作为独立开平仓信号。",
    },
    {
        "id": "rsi_reclaim",
        "name": "RSI 回收",
        "short": "RSI",
        "source": "J. Welles Wilder RSI(14)；回穿 30/70 的公开阈值用法。",
        "summary": "RSI 从下方回升穿过 30 为买，从上方跌破 70 为卖。不是「RSI 低于 30 就抄底」。",
        "risk": "止损近 10 根摆动，止盈 1.5R 或 RSI 走到对侧阈值。",
    },
    {
        "id": "donchian",
        "name": "Donchian 突破",
        "short": "唐奇安",
        "source": "Donchian / 海龟规则的公开版本：20 根突破入场，10 根反向退出，2×ATR 止损。",
        "summary": "收盘高于前 20 根最高为买，低于前 20 根最低为卖。",
        "risk": "初始止损 2×ATR，止盈 1.5R；也可在收盘跌破/升破 10 根通道时退出。",
    },
    {
        "id": "bollinger",
        "name": "布林带回带",
        "short": "布林带",
        "source": "Bollinger Bands(20,2) 均值回归（ChartSchool Bollinger Band Bounce）。",
        "summary": "收盘跌破下轨后再收回带内为买；收盘升破上轨后再收回带内为卖。",
        "risk": "止损放在近 3 根极值外侧，止盈看中轨。",
    },
    {
        "id": "supertrend",
        "name": "Supertrend",
        "short": "Supertrend",
        "source": "公开 ATR 轨道 Supertrend(10, 3) 算法。",
        "summary": "轨道由空翻多为买，由多翻空为卖。",
        "risk": "止损贴在 Supertrend 线外侧 0.1×ATR，止盈 1.5R 或反向翻转。",
    },
    {
        "id": "ema120_daily",
        "name": "均线压制支撑",
        "short": "均线压制·对照",
        "source": "15分钟/1小时/4小时/日线多周期 EMA120，叠加近期高点/低点结构（本机规则）。",
        "summary": "只作对照与质量参考：主图画本周期 EMA120，并投影日线均线或日线高点。压制/支撑/突破备注保留，但不再单独标买卖方向，也不参与定方向的共振投票。",
        "risk": "对照用。不作为独立开平仓信号。",
    },
]


def catalog() -> list[dict[str, Any]]:
    out = []
    for s in STRATEGIES:
        item = dict(s)
        item["enabled"] = s["id"] in ACTIVE_STRATEGY_IDS
        out.append(item)
    return out


def enabled_strategies() -> list[dict[str, Any]]:
    return [s for s in STRATEGIES if s["id"] in ACTIVE_STRATEGY_IDS]


def _strategy(sid: str) -> dict[str, Any]:
    sid = (sid or "channel_local").strip()
    if sid not in ACTIVE_STRATEGY_IDS:
        sid = "channel_local"
    for s in STRATEGIES:
        if s["id"] == sid:
            return s
    return STRATEGIES[0]


def _df_from_chart(chart: dict[str, Any]) -> pd.DataFrame:
    rows = []
    for c in chart.get("candles") or []:
        t = int(c.get("time") or 0)
        if t <= 0:
            continue
        rows.append(
            {
                "time": t,
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"]),
            }
        )
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.drop_duplicates("time").sort_values("time").reset_index(drop=True)
    # 含未收盘当前棒时，信号只用已收盘
    if chart.get("live") and len(df) >= 2:
        df = df.iloc[:-1].copy()
    close = df["close"]
    df["ema"] = ema(close, 20)
    df["ema50"] = ema(close, 50)
    df["ema200"] = ema(close, 200)
    df["ema_cross_fast"] = ema(close, EMA_CROSS_FAST)
    df["ema_cross_slow"] = ema(close, EMA_CROSS_SLOW)
    df["dif"], df["dea"], df["macd_hist"] = macd(close, 12, 26, 9)
    df["atr"] = atr(df, 14)
    df["rsi"] = rsi(close, 14)
    mid = (df["high"] + df["low"]) / 2.0
    std = close.rolling(20, min_periods=20).std(ddof=0)
    df["bb_mid"] = close.rolling(20, min_periods=20).mean()
    df["bb_up"] = df["bb_mid"] + 2 * std
    df["bb_dn"] = df["bb_mid"] - 2 * std
    df["dc20_high"] = df["high"].rolling(20, min_periods=20).max().shift(1)
    df["dc20_low"] = df["low"].rolling(20, min_periods=20).min().shift(1)
    df["dc10_high"] = df["high"].rolling(10, min_periods=10).max().shift(1)
    df["dc10_low"] = df["low"].rolling(10, min_periods=10).min().shift(1)
    st, st_dir = _supertrend(df, period=10, factor=3.0)
    df["supertrend"] = st
    df["st_dir"] = st_dir
    return df


def _supertrend(df: pd.DataFrame, period: int = 10, factor: float = 3.0) -> tuple[pd.Series, pd.Series]:
    n = len(df)
    atr10 = atr(df, period).to_numpy(dtype=float)
    hl2 = ((df["high"] + df["low"]) / 2.0).to_numpy(dtype=float)
    close = df["close"].to_numpy(dtype=float)
    fu = np.full(n, np.nan)
    fl = np.full(n, np.nan)
    st = np.full(n, np.nan)
    direction = np.zeros(n, dtype=int)
    for i in range(n):
        if not np.isfinite(atr10[i]):
            continue
        bu = hl2[i] + factor * atr10[i]
        bl = hl2[i] - factor * atr10[i]
        if i == 0 or not np.isfinite(fu[i - 1]):
            fu[i], fl[i] = bu, bl
        else:
            fu[i] = bu if (bu < fu[i - 1] or close[i - 1] > fu[i - 1]) else fu[i - 1]
            fl[i] = bl if (bl > fl[i - 1] or close[i - 1] < fl[i - 1]) else fl[i - 1]
        if i == 0 or not np.isfinite(st[i - 1]):
            direction[i] = 1 if close[i] > fu[i] else -1
        elif st[i - 1] == fu[i - 1]:
            direction[i] = 1 if close[i] > fu[i] else -1
        else:
            direction[i] = -1 if close[i] < fl[i] else 1
        st[i] = fl[i] if direction[i] == 1 else fu[i]
    return pd.Series(st, index=df.index), pd.Series(direction, index=df.index)


def _cross_up(a: pd.Series, b: pd.Series, i: int) -> bool:
    if i < 1:
        return False
    av, bv = float(a.iat[i]), float(b.iat[i])
    ap, bp = float(a.iat[i - 1]), float(b.iat[i - 1])
    if not all(np.isfinite(x) for x in (av, bv, ap, bp)):
        return False
    return ap <= bp and av > bv


def _cross_dn(a: pd.Series, b: pd.Series, i: int) -> bool:
    if i < 1:
        return False
    av, bv = float(a.iat[i]), float(b.iat[i])
    ap, bp = float(a.iat[i - 1]), float(b.iat[i - 1])
    if not all(np.isfinite(x) for x in (av, bv, ap, bp)):
        return False
    return ap >= bp and av < bv


def _swing(df: pd.DataFrame, i: int, side: str, lookback: int = 10) -> float | None:
    lo = max(0, i - lookback)
    sl = df.iloc[lo : i + 1]
    if sl.empty:
        return None
    return float(sl["low"].min()) if side == "long" else float(sl["high"].max())


def _risk(entry: float, sl: float | None, side: str, r_mult: float = R_MULT) -> tuple[float | None, float | None]:
    if sl is None or not np.isfinite(sl) or not np.isfinite(entry):
        return None, None
    if side == "long":
        if sl >= entry:
            sl = entry * 0.99
        risk = entry - sl
        return sl, entry + r_mult * risk if risk > 0 else None
    if sl <= entry:
        sl = entry * 1.01
    risk = sl - entry
    return sl, entry - r_mult * risk if risk > 0 else None


def _event(df: pd.DataFrame, i: int, side: str, reason: str, sl: float | None, tp: float | None) -> dict[str, Any]:
    row = df.iloc[i]
    return {
        "time": int(row["time"]),
        "side": side,
        "price": float(row["close"]),
        "reason": reason,
        "sl": None if sl is None else float(sl),
        "tp": None if tp is None else float(tp),
    }


def _line_value(line: list[dict[str, Any]] | None, t: int) -> float | None:
    if not line:
        return None
    pts = [(int(p["time"]), float(p["value"])) for p in line if p and p.get("time") is not None and p.get("value") is not None]
    if not pts:
        return None
    pts.sort()
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for i in range(1, len(pts)):
        t0, v0 = pts[i - 1]
        t1, v1 = pts[i]
        if t0 <= t <= t1:
            if t1 == t0:
                return v1
            w = (t - t0) / (t1 - t0)
            return v0 + w * (v1 - v0)
    return None


def _scan_channel(df: pd.DataFrame, chart: dict[str, Any]) -> list[dict[str, Any]]:
    ch = chart.get("channel") or {}
    box = chart.get("box") or {}
    events = []
    for i in range(2, len(df)):
        close = float(df["close"].iat[i])
        prev = float(df["close"].iat[i - 1])
        atr_v = float(df["atr"].iat[i]) if np.isfinite(df["atr"].iat[i]) else None
        ema_v = float(df["ema"].iat[i]) if np.isfinite(df["ema"].iat[i]) else None
        t = int(df["time"].iat[i])
        lower = _line_value(ch.get("lower"), t) if ch.get("valid") else None
        # 卖：收盘跌破箱底
        if box.get("valid") and box.get("bottom") is not None:
            bottom = float(box["bottom"])
            if prev >= bottom and close < bottom:
                sl, tp = _risk(close, bottom + (0.25 * atr_v if atr_v else close * 0.01), "short")
                events.append(_event(df, i, "short", "收盘跌破箱体下沿", sl, tp))
                continue
        # 买：通道下轨附近的结构点；MACD / EMA20 只写入理由作质量对照，不再作为入场门槛
        if lower is not None and atr_v:
            near = close - lower <= 0.4 * atr_v or float(df["low"].iat[i]) <= lower
            if near:
                macd_ok = _cross_up(df["dif"], df["dea"], i) or (
                    float(df["macd_hist"].iat[i - 1]) <= 0 and float(df["macd_hist"].iat[i]) > 0
                )
                ema_ok = bool(ema_v is not None and close >= ema_v)
                notes = ["下轨附近（结构）"]
                if macd_ok:
                    notes.append("MACD对照：转多")
                else:
                    notes.append("MACD对照：未转多")
                if ema_ok:
                    notes.append("EMA20对照：收盘站上")
                else:
                    notes.append("EMA20对照：收盘未站上")
                sw = _swing(df, i, "long")
                sl_raw = min(sw if sw is not None else lower, lower) - 0.25 * atr_v
                sl, tp = _risk(close, sl_raw, "long")
                events.append(_event(df, i, "long", "；".join(notes), sl, tp))
    return events


def _scan_ema(df: pd.DataFrame) -> list[dict[str, Any]]:
    events = []
    fast, slow = EMA_CROSS_FAST, EMA_CROSS_SLOW
    if "ema_cross_fast" not in df.columns or "ema_cross_slow" not in df.columns:
        return events
    for i in range(2, len(df)):
        e200 = float(df["ema200"].iat[i]) if np.isfinite(df["ema200"].iat[i]) else None
        close = float(df["close"].iat[i])
        if e200 is None:
            continue
        if _cross_up(df["ema_cross_fast"], df["ema_cross_slow"], i) and close > e200:
            sl, tp = _risk(close, _swing(df, i, "long"), "long")
            events.append(_event(df, i, "long", f"EMA{fast} 上穿 EMA{slow}，且价格在 EMA200 之上", sl, tp))
        elif _cross_dn(df["ema_cross_fast"], df["ema_cross_slow"], i) and close < e200:
            sl, tp = _risk(close, _swing(df, i, "short"), "short")
            events.append(_event(df, i, "short", f"EMA{fast} 下穿 EMA{slow}，且价格在 EMA200 之下", sl, tp))
    return events


def _scan_macd(df: pd.DataFrame) -> list[dict[str, Any]]:
    events = []
    for i in range(2, len(df)):
        close = float(df["close"].iat[i])
        if _cross_up(df["dif"], df["dea"], i):
            sl, tp = _risk(close, _swing(df, i, "long"), "long")
            events.append(_event(df, i, "long", "MACD(12,26,9) DIF 上穿 DEA", sl, tp))
        elif _cross_dn(df["dif"], df["dea"], i):
            sl, tp = _risk(close, _swing(df, i, "short"), "short")
            events.append(_event(df, i, "short", "MACD(12,26,9) DIF 下穿 DEA", sl, tp))
    return events


def _scan_rsi(df: pd.DataFrame) -> list[dict[str, Any]]:
    events = []
    for i in range(2, len(df)):
        close = float(df["close"].iat[i])
        if _cross_up(df["rsi"], pd.Series(30, index=df.index), i):
            sl, tp = _risk(close, _swing(df, i, "long"), "long")
            events.append(_event(df, i, "long", "RSI(14) 从下方回升穿过 30", sl, tp))
        elif _cross_dn(df["rsi"], pd.Series(70, index=df.index), i):
            sl, tp = _risk(close, _swing(df, i, "short"), "short")
            events.append(_event(df, i, "short", "RSI(14) 从上方跌破 70", sl, tp))
    return events


def _scan_donchian(df: pd.DataFrame) -> list[dict[str, Any]]:
    events = []
    for i in range(21, len(df)):
        close = float(df["close"].iat[i])
        hi = df["dc20_high"].iat[i]
        lo = df["dc20_low"].iat[i]
        atr_v = float(df["atr"].iat[i]) if np.isfinite(df["atr"].iat[i]) else None
        if np.isfinite(hi) and close > float(hi):
            sl, tp = _risk(close, close - 2 * atr_v if atr_v else _swing(df, i, "long"), "long")
            events.append(_event(df, i, "long", "收盘突破前 20 根最高（Donchian）", sl, tp))
        elif np.isfinite(lo) and close < float(lo):
            sl, tp = _risk(close, close + 2 * atr_v if atr_v else _swing(df, i, "short"), "short")
            events.append(_event(df, i, "short", "收盘跌破前 20 根最低（Donchian）", sl, tp))
    return events


def _scan_bollinger(df: pd.DataFrame) -> list[dict[str, Any]]:
    events = []
    for i in range(21, len(df)):
        close = float(df["close"].iat[i])
        prev = float(df["close"].iat[i - 1])
        up, dn, mid = df["bb_up"].iat[i], df["bb_dn"].iat[i], df["bb_mid"].iat[i]
        up0, dn0 = df["bb_up"].iat[i - 1], df["bb_dn"].iat[i - 1]
        if not all(np.isfinite(x) for x in (up, dn, mid, up0, dn0)):
            continue
        if prev < float(dn0) and close >= float(dn):
            sl = min(float(df["low"].iloc[max(0, i - 3) : i + 1].min()), float(dn)) 
            sl, tp = _risk(close, sl, "long")
            events.append(_event(df, i, "long", "收盘跌破布林下轨后再收回带内", sl, float(mid) if np.isfinite(mid) else tp))
        elif prev > float(up0) and close <= float(up):
            sl = max(float(df["high"].iloc[max(0, i - 3) : i + 1].max()), float(up))
            sl, tp = _risk(close, sl, "short")
            events.append(_event(df, i, "short", "收盘升破布林上轨后再收回带内", sl, float(mid) if np.isfinite(mid) else tp))
    return events


def _scan_supertrend(df: pd.DataFrame) -> list[dict[str, Any]]:
    events = []
    for i in range(2, len(df)):
        d0, d1 = int(df["st_dir"].iat[i - 1]), int(df["st_dir"].iat[i])
        if d0 == d1 or d1 == 0:
            continue
        close = float(df["close"].iat[i])
        st = float(df["supertrend"].iat[i]) if np.isfinite(df["supertrend"].iat[i]) else None
        atr_v = float(df["atr"].iat[i]) if np.isfinite(df["atr"].iat[i]) else 0.0
        if d1 == 1 and d0 == -1:
            sl, tp = _risk(close, (st - 0.1 * atr_v) if st is not None else _swing(df, i, "long"), "long")
            events.append(_event(df, i, "long", "Supertrend(10,3) 由空翻多", sl, tp))
        elif d1 == -1 and d0 == 1:
            sl, tp = _risk(close, (st + 0.1 * atr_v) if st is not None else _swing(df, i, "short"), "short")
            events.append(_event(df, i, "short", "Supertrend(10,3) 由多翻空", sl, tp))
    return events


def _markers(events: list[dict[str, Any]], *, reference: bool = False) -> list[dict[str, Any]]:
    """reference=True：指标对照页不画买卖箭头（线与质量备注仍保留）。"""
    if reference:
        return []
    picked = events[-MAX_MARKERS:]
    out = []
    for ev in picked:
        if ev["side"] == "long":
            out.append({"time": ev["time"], "position": "belowBar", "color": "#0ca678", "shape": "arrowUp", "text": "买"})
        else:
            out.append({"time": ev["time"], "position": "aboveBar", "color": "#f03e5e", "shape": "arrowDown", "text": "卖"})
    return out


def _scan_ema120(df: pd.DataFrame, data: dict[str, Any]) -> list[dict[str, Any]]:
    """事件来自当前周期与日线回放（短样本也会记高点拒绝）。"""
    try:
        from .ema120_daily import scan_events, fetch_tf
    except Exception:
        return []
    symbol = str(data.get("symbol") or "")
    market = str(data.get("market") or "futures_um")
    interval = str(data.get("interval") or "1h")
    if not symbol:
        return []
    evs: list[dict[str, Any]] = []
    # t1901 均线压制交易点只认 4小时/日线收盘确认，避免 15m/1h 刷点。
    for iv in ("4h", "1d"):
        frame = fetch_tf(symbol, market, iv, None)
        if frame is None:
            continue
        evs.extend(scan_events(frame, iv))
    if df is None or df.empty or "time" not in df.columns:
        return evs
    t0, t1 = int(df["time"].iloc[0]), int(df["time"].iloc[-1])
    # 日线事件时间是日开盘，允许对齐到图的窗口
    return [e for e in evs if t0 - 86400 <= int(e.get("time") or 0) <= t1 + 86400]



def _overlays(df: pd.DataFrame, sid: str) -> dict[str, list]:
    def line(col: str, pred=None):
        rows = []
        for i, row in df.iterrows():
            val = row.get(col)
            if val is None or not np.isfinite(float(val)):
                continue
            if pred and not pred(row):
                continue
            rows.append({"time": int(row["time"]), "value": float(val)})
        return rows

    if sid == "ema_cross":
        # 与 _scan_ema 同一组列，避免图上均线和交叉点对不上
        return {
            "ema_cross_fast": line("ema_cross_fast"),
            "ema_cross_slow": line("ema_cross_slow"),
            "ema200": line("ema200"),
            "ema_cross_fast_period": EMA_CROSS_FAST,
            "ema_cross_slow_period": EMA_CROSS_SLOW,
        }
    if sid == "bollinger":
        return {"band_upper": line("bb_up"), "band_mid": line("bb_mid"), "band_lower": line("bb_dn")}
    if sid == "donchian":
        return {"band_upper": line("dc20_high"), "band_lower": line("dc20_low")}
    if sid == "supertrend":
        return {"supertrend": line("supertrend")}
    return {}


def _open_risk(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not events:
        return []
    last = events[-1]
    lines = []
    if last.get("sl") is not None:
        lines.append({"kind": "sl", "price": float(last["sl"]), "title": "建议止损", "color": "#f03e5e"})
    if last.get("tp") is not None:
        lines.append({"kind": "tp", "price": float(last["tp"]), "title": "建议止盈", "color": "#0ca678"})
    return lines


def _scanners(df: pd.DataFrame, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "channel_local": lambda: _scan_channel(df, data),
        "ema_cross": lambda: _scan_ema(df),
        "macd_cross": lambda: _scan_macd(df),
        "rsi_reclaim": lambda: _scan_rsi(df),
        "donchian": lambda: _scan_donchian(df),
        "bollinger": lambda: _scan_bollinger(df),
        "supertrend": lambda: _scan_supertrend(df),
        "ema120_daily": lambda: _scan_ema120(df, data),
    }


def _run_all_scans(df: pd.DataFrame, data: dict[str, Any], *, only_active: bool = True) -> dict[str, list[dict[str, Any]]]:
    pool = enabled_strategies() if only_active else STRATEGIES
    out: dict[str, list[dict[str, Any]]] = {s["id"]: [] for s in pool}
    if df.empty:
        return out
    scanners = _scanners(df, data)
    for s in pool:
        sid = s["id"]
        fn = scanners.get(sid)
        if not fn:
            out[sid] = []
            continue
        try:
            out[sid] = fn() or []
        except Exception:
            out[sid] = []
    return out


# 只统计最近若干根已收盘 K 上的策略信号，避免把几周前的旧交叉当成「同时」。
LOOKBACK_BARS = {"15m": 12, "1h": 8, "4h": 6, "1d": 5}
INTERVAL_STEP = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


def _ensure_closed(df: pd.DataFrame, chart: dict[str, Any]) -> pd.DataFrame:
    """共振判定只用已收盘 K，去掉当前未收盘棒。"""
    if df is None or df.empty or len(df) < 2 or "time" not in df.columns:
        return df
    interval = str(chart.get("interval") or "")
    step = INTERVAL_STEP.get(interval)
    if step is None and len(df) >= 2:
        step = int(df["time"].iloc[-1]) - int(df["time"].iloc[-2])
    last = int(df["time"].iloc[-1])
    if chart.get("live"):
        return df.iloc[:-1].copy()
    if step and step > 0:
        import time as _time

        if last + int(step) > int(_time.time()) + 5:
            return df.iloc[:-1].copy()
    return df


def evaluate_confluence(chart: dict[str, Any] | None = None, *, df: pd.DataFrame | None = None) -> dict[str, Any]:
    """同一标的、同一周期上，定方向策略同向才算「多策略共振」。

    2026-12-09：MACD / 日EMA120 只作对照与质量参考，不入方向票。
    定方向策略为本机通道/箱体 + EMA9/26 交叉（带 EMA200 过滤）。
    同向票数必须多于反向票数。
    """
    data = dict(chart or {})
    if df is None:
        df = _df_from_chart(data)
        # _df_from_chart 在 live=True 时已去掉未收盘棒；扫描缓存图无该标记，再按时间切掉。
        if not data.get("live"):
            df = _ensure_closed(df, data)
    interval = str(data.get("interval") or "1h")
    events_map = _run_all_scans(df, data) if df is not None else {s["id"]: [] for s in enabled_strategies()}
    return _confluence_from_events(events_map, df, interval)


def _confluence_from_events(
    events_map: dict[str, list[dict[str, Any]]],
    df: pd.DataFrame | None,
    interval: str,
) -> dict[str, Any]:
    lookback = int(LOOKBACK_BARS.get(interval, 8))
    last_t = 0
    step = int(INTERVAL_STEP.get(interval) or 0)
    if df is not None and not df.empty and "time" in df.columns:
        last_t = int(df["time"].iloc[-1])
        if step <= 0 and len(df) >= 2:
            step = int(df["time"].iloc[-1]) - int(df["time"].iloc[-2])
    cutoff = last_t - (step or 0) * lookback if last_t and step else 0
    votes: list[dict[str, Any]] = []
    quality: list[dict[str, Any]] = []
    # 定方向只认通道/箱体 + EMA9/26 交叉；MACD / 日EMA120 只进质量对照，不入方向票。
    events_map = {sid: evs for sid, evs in (events_map or {}).items() if sid in ACTIVE_STRATEGY_IDS}
    meta_by_id = {s["id"]: s for s in enabled_strategies()}
    for sid in events_map.keys():
        meta = meta_by_id.get(sid) or {"id": sid, "name": sid, "short": sid}
        evs = events_map.get(meta["id"]) or []
        fresh = [e for e in evs if int(e.get("time") or 0) >= cutoff] if cutoff else []
        latest = fresh[-1] if fresh else None
        row = {
            "id": meta["id"],
            "name": meta["name"],
            "short": meta.get("short") or meta["name"],
            "side": latest.get("side") if latest else None,
            "time": int(latest["time"]) if latest and latest.get("time") is not None else None,
            "reason": latest.get("reason") if latest else None,
            "role": "reference" if meta["id"] in REFERENCE_STRATEGY_IDS else "direction",
        }
        if meta["id"] in REFERENCE_STRATEGY_IDS:
            # 对照项：保留最近交叉/事件备注，但不赋予方向票
            q = dict(row)
            q["side"] = None
            if latest and latest.get("reason"):
                q["reason"] = "对照：" + str(latest.get("reason"))
            quality.append(q)
            votes.append({**row, "side": None, "reason": q.get("reason")})
        else:
            votes.append(row)
    longs = [v for v in votes if v.get("side") == "long" and v.get("role") != "reference"]
    shorts = [v for v in votes if v.get("side") == "short" and v.get("role") != "reference"]
    neutrals = [v for v in votes if not v.get("side")]
    side = None
    agree: list[dict[str, Any]] = []
    against: list[dict[str, Any]] = []
    if len(longs) >= 2 and len(longs) > len(shorts):
        side, agree, against = "long", longs, shorts
    elif len(shorts) >= 2 and len(shorts) > len(longs):
        side, agree, against = "short", shorts, longs
    active = side is not None
    tally = f"{len(agree)}对{len(against)}" if active else f"{len(longs)}对{len(shorts)}"
    dir_cn = "买入" if side == "long" else ("卖出" if side == "short" else "")
    label = f"多策略共振{dir_cn}" if active else ""
    names = "、".join(v["short"] for v in agree)
    summary = f"{names}同意{dir_cn}（{tally}）" if active else ""
    return {
        "active": active,
        "side": side,
        "label": label,
        "tally": tally,
        "agree_count": len(agree) if active else 0,
        "against_count": len(against) if active else 0,
        "lookback_bars": lookback,
        "agree": agree,
        "against": against,
        "neutral": neutrals,
        "quality": quality,
        "summary": summary,
        "interval": interval,
        "direction_voters": list(DIRECTION_STRATEGY_IDS),
        "reference_ids": list(REFERENCE_STRATEGY_IDS),
    }


def _merge_resonance_marker(markers: list[dict[str, Any]], conf: dict[str, Any]) -> list[dict[str, Any]]:
    if not conf or not conf.get("active"):
        return markers
    times = [int(v["time"]) for v in (conf.get("agree") or []) if v.get("time") is not None]
    if not times:
        return markers
    t = max(times)
    long_side = conf.get("side") == "long"
    text = "多策略共振买" if long_side else "多策略共振卖"
    marker = {
        "time": t,
        "position": "belowBar" if long_side else "aboveBar",
        "color": "#0ca678" if long_side else "#f03e5e",
        "shape": "arrowUp" if long_side else "arrowDown",
        "text": text,
    }
    out = []
    replaced = False
    for m in markers or []:
        if int(m.get("time") or 0) == t:
            mm = dict(m)
            mm["text"] = text
            mm["color"] = marker["color"]
            out.append(mm)
            replaced = True
        else:
            out.append(m)
    if not replaced:
        out.append(marker)
    return out


def annotate_chart(chart: dict[str, Any], strategy_id: str | None, cfg: dict | None = None) -> dict[str, Any]:
    meta = _strategy(strategy_id or "channel_local")
    sid = meta["id"]
    data = dict(chart)
    df = _df_from_chart(data)
    all_events = _run_all_scans(df, data)
    events = all_events.get(sid, [])
    conf = _confluence_from_events(all_events, df, str(data.get("interval") or "1h"))
    is_ref = sid in REFERENCE_STRATEGY_IDS
    # 对照页：保留均线/MACD 线，不画独立买卖箭头，也不并入共振定方向标记
    base_markers = _markers(events, reference=is_ref)
    data["markers"] = base_markers if is_ref else _merge_resonance_marker(base_markers, conf)
    data["confluence"] = conf
    data["strategy"] = {
        **meta,
        "event_count": len(events),
        "latest": events[-1] if events else None,
        "role": "reference" if is_ref else "direction",
        "disclaimer": (
            "本页仅对照/质量参考：保留指标线，不单独定买卖方向，也不参与定方向共振。"
            if is_ref else
            "箭头按通道/箱体已收盘结构回放；MACD/均线只作质量备注。默认只提醒不下单，不是收益承诺。"
        ),
        "ema_cross_fast": EMA_CROSS_FAST if sid == "ema_cross" else None,
        "ema_cross_slow": EMA_CROSS_SLOW if sid == "ema_cross" else None,
    }
    data["risk_lines"] = [] if is_ref else _open_risk(events)
    data["overlays"] = _overlays(df, sid) if not df.empty else {}
    try:
        from .ema120_daily import attach_ema120_to_chart
        data = attach_ema120_to_chart(data, cfg, wait_s=0.4)
    except Exception:
        pass
    return data


__all__ = ["STRATEGIES", "ACTIVE_STRATEGY_IDS", "REFERENCE_STRATEGY_IDS", "DIRECTION_STRATEGY_IDS", "catalog", "enabled_strategies", "annotate_chart", "evaluate_confluence"]
