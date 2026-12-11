"""三重滤网策略（2026-12-11 新增）。

规则来源：Google Drive「Joy讲交易」《三重滤网01/02/03》《三重滤网指标测试训练》
《千盘试炼381/352》《千盘破茧11 三重滤网plus版》。按资料的七步口诀逐条机械化：

  1. 定方向：MA40 在 MA160 上方只做多（下方只做空）。               —— 第一重滤网
  2. 等回踩：MA10 死叉 MA40 才算一笔完整回调（只勾一勾不算）。          —— 第二重滤网
  3. 数位置：只做二买 / 三买（回调低点高于上一笔启动低点；
             回调期间趋势已成立；第几次回调由 max_ordinal 限制，避开「三买后追高」）。
  4. 看提醒：MACD 在 40 线下方金叉（金叉那根收盘 < MA40，且早于扳机根）。
  5. 判时间：回调根数 ≥ 前一笔上涨根数 × 1/3（从最高点那根数起）。
  6. 扣扳机：收盘实体站上 MA40（阳线、收盘 > MA40，前一根收盘 ≤ MA40）。不接针。
  7. 定盈亏：止损放回调低点外（再留 stop_atr_buf × ATR），目标 2 倍（2R）。
  另：资料《千盘试炼381》要求「回踩不破 MA160」，由 hold_ma160 控制。
  做空完全镜像（资料中的「二类空」）。

MA 为简单移动平均（观潮 TideView 的 MA）。只用已收盘 K，单次正向扫描，无前视。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any

import numpy as np
import pandas as pd

from .bt_engine import EntrySignal
from .indicators import atr as _atr_series
from .indicators import macd as _macd


@dataclass
class TSParams:
    ma_fast: int = 10
    ma_mid: int = 40
    ma_slow: int = 160
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    time_ratio: float = 1 / 3       # 回调根数 ≥ 前笔根数 × time_ratio
    max_ordinal: int = 2            # 趋势成立后第几次回调以内（1=二买，2=三买）
    hold_ma160: bool = True         # 回调低点不破 MA160
    require_macd: bool = True       # 必须有 40 线下方的 MACD 金叉提醒
    require_body: bool = True       # 扳机根须为实体阳线（空为阴线）
    stop_atr_buf: float = 0.1       # 止损 = 回调极值 ∓ buf × ATR
    target_r: float = 2.0
    sides: str = "both"             # "long" | "short" | "both"
    atr_period: int = 14

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_lines(df: pd.DataFrame, p: TSParams) -> pd.DataFrame:
    out = df.copy()
    c = out["close"].astype(float)
    out["ma10"] = c.rolling(p.ma_fast).mean()
    out["ma40"] = c.rolling(p.ma_mid).mean()
    out["ma160"] = c.rolling(p.ma_slow).mean()
    out["ts_dif"], out["ts_dea"], _ = _macd(c, p.macd_fast, p.macd_slow, p.macd_signal)
    out["ts_atr"] = _atr_series(out, p.atr_period)
    return out


def _side_scan(o, h, lo, c, ma10, ma40, ma160, dif, dea, atr, p: TSParams, side: str) -> list[EntrySignal]:
    """单向扫描。做空时把价格取负、高低互换，复用做多逻辑。"""
    n = len(c)
    sig: list[EntrySignal] = []
    if side == "short":
        o, c, ma10, ma40, ma160, dif, dea = -o, -c, -ma10, -ma40, -ma160, -dif, -dea
        h, lo = -lo, -h
    crosses: list[tuple[int, int]] = []     # (下标, +1 金叉 / -1 死叉)  MA10 vs MA40
    trend_start = -1                         # 最近一次 MA40 上穿 MA160 的下标
    last_macd: tuple[int, int, bool] | None = None  # (下标, ±1, 金叉根收盘<MA40)
    used_pullback: set[int] = set()
    start = p.ma_slow + 2
    for t in range(1, n):
        if not (np.isfinite(ma160[t]) and np.isfinite(ma160[t - 1])):
            continue
        # —— 更新事件 ——
        if ma10[t] > ma40[t] and ma10[t - 1] <= ma40[t - 1]:
            crosses.append((t, 1))
        elif ma10[t] < ma40[t] and ma10[t - 1] >= ma40[t - 1]:
            crosses.append((t, -1))
        if ma40[t] > ma160[t] and ma40[t - 1] <= ma160[t - 1]:
            trend_start = t
        if dif[t] > dea[t] and dif[t - 1] <= dea[t - 1]:
            last_macd = (t, 1, bool(c[t] < ma40[t]))
        elif dif[t] < dea[t] and dif[t - 1] >= dea[t - 1]:
            last_macd = (t, -1, False)
        if t < start:
            continue
        # 6. 扣扳机（先判最便宜的条件）
        if not (c[t] > ma40[t] and c[t - 1] <= ma40[t - 1]):
            continue
        if p.require_body and not (c[t] > o[t]):
            continue
        # 1. 定方向
        if not (ma40[t] > ma160[t]):
            continue
        # 2. 等回踩：最近一次 MA10/MA40 交叉须为死叉，且之前有金叉、更早有死叉
        if len(crosses) < 3 or crosses[-1][1] != -1:
            continue
        d = crosses[-1][0]
        u = crosses[-2][0]
        d0 = crosses[-3][0]
        if d in used_pullback:
            continue
        # 回调开始时趋势须已成立（「方向没立住，不做」）
        if not (ma40[d] > ma160[d]):
            continue
        # 前一笔上涨：启动低点（d0..u 区间最低）与最高点（u..d 区间最高）
        l_idx = d0 + int(np.argmin(lo[d0:u + 1]))
        h_idx = u + int(np.argmax(h[u:d + 1]))
        l_prev = lo[l_idx]
        # 回调低点：最高点之后到扳机前一根
        seg = lo[h_idx:t]
        if len(seg) == 0:
            continue
        c_idx = h_idx + int(np.argmin(seg))
        l_cur = lo[c_idx]
        # 3. 数位置：低点抬高 + 第几次回调
        if not (l_cur > l_prev):
            continue
        ordinal = sum(1 for (ix, kind) in crosses if kind == -1 and ix > trend_start)
        if trend_start < 0:
            ordinal = max(ordinal, 1)
        if ordinal < 1 or ordinal > p.max_ordinal:
            continue
        if p.hold_ma160 and not (l_cur > ma160[c_idx]):
            continue
        # 4. 看提醒：最近一次 MACD 交叉为金叉，发生在回调内、早于扳机根，且当时收盘在 MA40 下方
        if p.require_macd:
            if last_macd is None:
                continue
            m_idx, m_kind, m_below = last_macd
            if not (m_kind == 1 and m_below and h_idx < m_idx < t):
                continue
        # 5. 判时间
        up_bars = h_idx - l_idx
        if (t - h_idx) < up_bars * p.time_ratio:
            continue
        # 7. 定盈亏
        buf = p.stop_atr_buf * (atr[t] if np.isfinite(atr[t]) else 0.0)
        stop_neg = l_cur - buf
        used_pullback.add(d)
        tag = "二买" if ordinal == 1 else "三买" if ordinal == 2 else f"第{ordinal}买"
        if side == "short":
            tag = tag.replace("买", "卖")
        stop = stop_neg if side == "long" else -stop_neg
        sig.append(EntrySignal(i=t, side=side, stop=float(stop), target_r=p.target_r, tag=tag,
                               meta={"pullback_bars": int(t - h_idx), "up_bars": int(up_bars),
                                     "ordinal": int(ordinal)}))
    return sig


def find_signals(df: pd.DataFrame, p: TSParams | None = None) -> list[EntrySignal]:
    p = p or TSParams()
    x = compute_lines(df, p)
    arrs = [x[k].to_numpy(float) for k in ("open", "high", "low", "close", "ma10", "ma40", "ma160", "ts_dif", "ts_dea", "ts_atr")]
    out: list[EntrySignal] = []
    if p.sides in ("long", "both"):
        out += _side_scan(*arrs, p, "long")
    if p.sides in ("short", "both"):
        out += _side_scan(*arrs, p, "short")
    out.sort(key=lambda e: e.i)
    return out


def trend_side(df: pd.DataFrame, p: TSParams | None = None) -> pd.Series:
    """第一重滤网方向序列：+1 = MA40 在 MA160 上方（只做多），-1 = 下方（只做空），0 = 数据不足。"""
    p = p or TSParams()
    c = df["close"].astype(float)
    m40 = c.rolling(p.ma_mid).mean()
    m160 = c.rolling(p.ma_slow).mean()
    s = np.where(m40 > m160, 1, np.where(m40 < m160, -1, 0))
    s = np.where(m160.isna(), 0, s)
    return pd.Series(s, index=df.index)


def latest_status(df: pd.DataFrame, p: TSParams | None = None) -> dict[str, Any]:
    """面板用：最后一根已收盘 K 的三重滤网状态（只读）。"""
    p = p or TSParams()
    if len(df) < p.ma_slow + 5:
        return {"status": "数据不足"}
    x = compute_lines(df, p)
    last = x.iloc[-1]
    side = 1 if last["ma40"] > last["ma160"] else -1
    sigs = find_signals(df, p)
    fired = [s for s in sigs if s.i == len(df) - 1]
    if fired:
        s = fired[0]
        return {"status": "可交易机会", "direction": "多" if s.side == "long" else "空", "tag": s.tag,
                "stop": s.stop, "target_r": s.target_r, "price": float(last["close"])}
    pullback = (last["ma10"] < last["ma40"]) if side == 1 else (last["ma10"] > last["ma40"])
    return {"status": "回踩中·等扳机" if pullback else "趋势中·等回踩",
            "direction": "多" if side == 1 else "空",
            "ma10": float(last["ma10"]), "ma40": float(last["ma40"]), "ma160": float(last["ma160"]),
            "price": float(last["close"])}
