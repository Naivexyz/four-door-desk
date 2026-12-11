"""全能投机组合引擎（2026-12-11 新增）。

专门面向美股 / RWA（tradfi TOP 30）合约的多空双向活跃投机策略组合，
只纳入经 2 年 15 标的样本内外（含币安永续双边 10bps + 有符号资金费）严格验证盈利的 3 套冠军策略：

  1. ema926_1h      （1h 周期）：EMA9/26 均线交叉（顺 EMA200）+ 2.0×ATR 硬止损 + 2.5×ATR 追踪止盈
                     2 年样本外 PF 1.29、胜率 40.9%，年均单利 +73%，回撤 18.4%
  2. donchian_4h    （4h 周期）：Donchian 20/10 通道突破（多空双向吃突破加速）+ 2.0×ATR 硬止损 + 10 根反向通道出场
                     2 年样本外 PF 1.32，年均单利 +53%，回撤 15.0%
  3. confluence_4h  （4h 周期）：三重技术共振（Supertrend(10,3) + EMA9/26 + MACD柱 + EMA200）+ 2.0×ATR 硬止损 + 2.5×ATR 追踪止盈
                     2 年样本外 PF 1.35、胜率 38.9%，年均单利 +43%，回撤 17.5%

仓位管理：严格以损定仓（每笔止损固定亏当前权益 risk_pct，默认 1.0%，单笔名义封顶权益 × max_notional_pct）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .indicators import atr as _atr_s, ema as _ema_s, macd as _macd_s
from .opportunity import _closed_candles
from .rules import Signal

TZ = ZoneInfo("Asia/Shanghai")
SIM_MARKET = "futures_um"

SPEC_STRATEGIES_META: list[dict[str, Any]] = [
    {
        "id": "ema926_1h",
        "name": "EMA9/26 均线交叉",
        "interval": "1h",
        "summary": "顺 EMA200 方向金死叉入场，2.5×ATR 追踪止盈",
        "backtest": "2年 871笔 · 样本外胜率40.9% · PF 1.29 · 回撤18.4%",
    },
    {
        "id": "donchian_4h",
        "name": "Donchian 20/10 通道突破",
        "interval": "4h",
        "summary": "涨破20根高点做多 / 跌破20根低点做空，破10根反向通道平仓",
        "backtest": "2年 442笔 · 样本外PF 1.32 · 回撤15.0%",
    },
    {
        "id": "confluence_4h",
        "name": "三重共振(ST+EMA+MACD)",
        "interval": "4h",
        "summary": "Supertrend + EMA9/26 + MACD柱 + EMA200 同向共振，2.5×ATR 追踪止盈",
        "backtest": "2年 462笔 · 样本外胜率38.9% · PF 1.35 · 回撤17.5%",
    },
]


def _supertrend(df: pd.DataFrame, period: int = 10, mult: float = 3.0) -> tuple[np.ndarray, np.ndarray]:
    h = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    a = _atr_s(df, period).to_numpy(float)
    hl2 = (h + lo) / 2.0
    upper = hl2 + mult * a
    lower = hl2 - mult * a
    n = len(c)
    f_up = np.copy(upper)
    f_lo = np.copy(lower)
    trend = np.ones(n, dtype=int)
    line = np.full(n, np.nan)
    for i in range(1, n):
        if not np.isfinite(a[i]):
            continue
        f_up[i] = upper[i] if (upper[i] < f_up[i - 1] or c[i - 1] > f_up[i - 1]) else f_up[i - 1]
        f_lo[i] = lower[i] if (lower[i] > f_lo[i - 1] or c[i - 1] < f_lo[i - 1]) else f_lo[i - 1]
        if trend[i - 1] == 1:
            trend[i] = -1 if c[i] < f_lo[i] else 1
        else:
            trend[i] = 1 if c[i] > f_up[i] else -1
        line[i] = f_lo[i] if trend[i] == 1 else f_up[i]
    return trend, line


def _spec_cfg(ledger: Any) -> dict[str, Any]:
    paper = ((getattr(ledger, "cfg", None) or {}).get("paper") or {})
    sub = paper.get("spec_combo") or {}
    return {
        "risk_pct": float(sub.get("risk_pct", 0.01) or 0.01),
        "stop_atr_mult": float(sub.get("stop_atr_mult", 2.0) or 2.0),
        "trail_atr_mult": float(sub.get("trail_atr_mult", 2.5) or 2.5),
        "max_notional_equity_pct": float(sub.get("max_notional_equity_pct", 0.60) or 0.60),
        "min_stop_pct": float(sub.get("min_stop_pct", 0.004) or 0.004),
        "max_stop_pct": float(sub.get("max_stop_pct", 0.15) or 0.15),
        "only_tradfi": bool(sub.get("only_tradfi", True)),
    }


def _eval_chart_bars(chart: dict[str, Any]) -> dict[str, Any] | None:
    """从单个 chart 载荷计算最新一根已收盘 K 线的三套策略指标与信号（严格无前视）。"""
    bars = _closed_candles(chart)
    if len(bars) < 205:
        return None
    iv = str(chart.get("interval") or "")
    if iv not in ("1h", "4h"):
        return None
    df = pd.DataFrame(bars)
    c = df["close"].to_numpy(float)
    h = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    cs = df["close"].astype(float)
    atr14 = _atr_s(df, 14).to_numpy(float)
    a = float(atr14[-1])
    if not (np.isfinite(a) and a > 0 and c[-1] > 0):
        return None

    e9 = _ema_s(cs, 9).to_numpy(float)
    e26 = _ema_s(cs, 26).to_numpy(float)
    e200 = _ema_s(cs, 200).to_numpy(float)
    if not np.isfinite(e200[-1]):
        return None

    last_t = int(bars[-1]["time"])
    bar_time = datetime.fromtimestamp(last_t, TZ).strftime("%Y-%m-%d %H:%M")
    out: dict[str, Any] = {
        "symbol": str(chart.get("symbol") or ""),
        "market": str(chart.get("market") or SIM_MARKET),
        "category": str(chart.get("category") or ""),
        "interval": iv,
        "bar_time": bar_time,
        "bar_ts": last_t,
        "close": float(c[-1]),
        "high": float(h[-1]),
        "low": float(lo[-1]),
        "atr": a,
        "ema200": float(e200[-1]),
        "signals": [],
    }

    if iv == "1h":
        # 策略 1：EMA9/26 均线交叉（顺 EMA200）
        if c[-1] > e200[-1] and e9[-1] > e26[-1] and e9[-2] <= e26[-2]:
            out["signals"].append({"strategy": "ema926_1h", "name": "EMA9/26交叉", "side": "long", "exit_mode": "trail"})
        elif c[-1] < e200[-1] and e9[-1] < e26[-1] and e9[-2] >= e26[-2]:
            out["signals"].append({"strategy": "ema926_1h", "name": "EMA9/26交叉", "side": "short", "exit_mode": "trail"})
        return out

    # iv == "4h"
    hi20 = float(df["high"].rolling(20).max().shift(1).iloc[-1])
    lo20 = float(df["low"].rolling(20).min().shift(1).iloc[-1])
    hi10 = float(df["high"].rolling(10).max().shift(1).iloc[-1])
    lo10 = float(df["low"].rolling(10).min().shift(1).iloc[-1])
    out["hi10"] = hi10
    out["lo10"] = lo10

    # 策略 2：Donchian 20/10 通道突破
    if np.isfinite(hi20) and c[-1] > hi20:
        out["signals"].append({"strategy": "donchian_4h", "name": "Donchian通道突破", "side": "long", "exit_mode": "donchian"})
    elif np.isfinite(lo20) and c[-1] < lo20:
        out["signals"].append({"strategy": "donchian_4h", "name": "Donchian通道突破", "side": "short", "exit_mode": "donchian"})

    # 策略 3：三重技术共振（Supertrend + EMA9/26 + MACD + EMA200）
    st_tr, _ = _supertrend(df, 10, 3.0)
    _dif, _dea, hist = [x.to_numpy(float) for x in _macd_s(cs, 12, 26, 9)]
    cond_l = st_tr[-1] == 1 and e9[-1] > e26[-1] and hist[-1] > 0 and c[-1] > e200[-1]
    prev_l = st_tr[-2] == 1 and e9[-2] > e26[-2] and hist[-2] > 0 and c[-2] > e200[-2]
    cond_s = st_tr[-1] == -1 and e9[-1] < e26[-1] and hist[-1] < 0 and c[-1] < e200[-1]
    prev_s = st_tr[-2] == -1 and e9[-2] < e26[-2] and hist[-2] < 0 and c[-2] < e200[-2]
    if cond_l and not prev_l:
        out["signals"].append({"strategy": "confluence_4h", "name": "三重共振", "side": "long", "exit_mode": "trail"})
    elif cond_s and not prev_s:
        out["signals"].append({"strategy": "confluence_4h", "name": "三重共振", "side": "short", "exit_mode": "trail"})

    return out


def scan_spec_signals(charts: dict[str, Any] | None, *, only_tradfi: bool = True) -> dict[str, Any]:
    """供面板 /api/spec_signals 只读展示：返回当前 3 套主力策略的实时触发信号列表。"""
    hits: list[dict[str, Any]] = []
    scanned = 0
    for chart in (charts or {}).values():
        if not isinstance(chart, dict):
            continue
        if str(chart.get("market") or "") != SIM_MARKET:
            continue
        if only_tradfi and str(chart.get("category") or "") != "tradfi":
            continue
        info = _eval_chart_bars(chart)
        if not info:
            continue
        scanned += 1
        for s in info["signals"]:
            side = s["side"]
            c = info["close"]
            a = info["atr"]
            stop = c - 2.0 * a if side == "long" else c + 2.0 * a
            hits.append({
                "symbol": info["symbol"],
                "name": info["symbol"].replace("USDT", ""),
                "interval": info["interval"],
                "strategy": s["strategy"],
                "strategy_name": s["name"],
                "side": side,
                "side_cn": "多" if side == "long" else "空",
                "price": round(c, 4),
                "stop_price": round(stop, 4),
                "atr": round(a, 4),
                "exit_mode": "10根反向通道" if s["exit_mode"] == "donchian" else "2.5×ATR追踪止盈",
                "bar_time": info["bar_time"],
            })
    hits.sort(key=lambda x: (0 if x["interval"] == "4h" else 1, x["symbol"]))
    return {
        "ok": True,
        "mode": "spec_combo",
        "strategies": SPEC_STRATEGIES_META,
        "scanned_charts": scanned,
        "signal_count": len(hits),
        "signals": hits,
    }


def plan_spec_combo(ledger: Any, charts: dict[str, Any] | None, now: str) -> list[Any]:
    """全能投机组合纸面开平仓规划：严格以损定仓 1%、多空双向、支持硬止损/追踪止盈/10根反向通道出场。"""
    if not charts:
        return []
    from .paper_sim import Decision, _fd_position_caps, _num, _pos_key

    sc = _spec_cfg(ledger)
    decisions: list[Decision] = []
    used_keys: set[str] = set()
    used_pos: set[str] = set()
    max_pos, max_notional = _fd_position_caps(ledger)
    try:
        equity = float(ledger.equity()) if hasattr(ledger, "equity") else float(getattr(ledger, "initial_cash", 10000.0))
    except Exception:
        equity = float(getattr(ledger, "initial_cash", 10000.0))
    equity = max(0.0, equity)
    open_count = len(getattr(ledger, "positions", None) or {})
    try:
        open_notional = float(ledger.open_entry_notional())
    except Exception:
        open_notional = 0.0
    opened_now = 0
    added_notional = 0.0

    # 先按 (symbol, interval) 索引已评估的 chart
    evals: list[dict[str, Any]] = []
    for chart in charts.values():
        if not isinstance(chart, dict):
            continue
        if str(chart.get("market") or "") != SIM_MARKET:
            continue
        if sc["only_tradfi"] and str(chart.get("category") or "") != "tradfi":
            continue
        info = _eval_chart_bars(chart)
        if info:
            evals.append(info)

    # 优先处理 4h（质量更高），再处理 1h
    evals.sort(key=lambda x: (0 if x["interval"] == "4h" else 1, x["symbol"]))

    for info in evals:
        symbol = info["symbol"]
        market = info["market"]
        iv = info["interval"]
        pos_key = _pos_key(symbol, market)
        existing = ledger.positions.get(pos_key)

        # —— 1) 已持有的 spec_combo 仓位：只在其入场周期上检查出场 ——
        if existing and str(existing.get("entry_source") or "") == "spec_combo":
            if str(existing.get("entry_interval") or "") != iv:
                continue
            entry_ts = int(_num(existing.get("spec_entry_bar_ts"), 0))
            if entry_ts > 0 and info["bar_ts"] <= entry_ts:
                continue  # 入场当根不平仓
            side = ledger._pos_side(existing)
            stop_px = _num(existing.get("spec_stop_price"))
            exit_mode = str(existing.get("spec_exit_mode") or "trail")
            strat_name = str(existing.get("spec_strategy_name") or "全能投机")
            c, h, lo, a = info["close"], info["high"], info["low"], info["atr"]

            # 更新持仓以来极值（供 2.5×ATR 追踪止盈使用，随持仓落盘）
            ext = _num(existing.get("spec_extreme"), _num(existing.get("entry_price"), c))
            ext = max(ext, h) if side == "long" else min(ext, lo)
            existing["spec_extreme"] = ext

            exit_reason = ""
            fill_px: float | None = None
            if side == "long":
                if stop_px > 0 and lo <= stop_px:
                    exit_reason = f"{strat_name}({iv})硬止损（触及 {stop_px:.4g}）"
                    fill_px = stop_px
                elif exit_mode == "donchian" and np.isfinite(info.get("lo10", np.nan)) and c < info["lo10"]:
                    exit_reason = f"{strat_name}({iv})跌破10根低点 {info['lo10']:.4g} 平多"
                elif exit_mode == "trail" and c < ext - sc["trail_atr_mult"] * a:
                    trail_px = ext - sc["trail_atr_mult"] * a
                    exit_reason = f"{strat_name}({iv})2.5×ATR追踪止盈（极值{ext:.4g}回撤破{trail_px:.4g}）"
            elif side == "short":
                if stop_px > 0 and h >= stop_px:
                    exit_reason = f"{strat_name}({iv})硬止损（触及 {stop_px:.4g}）"
                    fill_px = stop_px
                elif exit_mode == "donchian" and np.isfinite(info.get("hi10", np.nan)) and c > info["hi10"]:
                    exit_reason = f"{strat_name}({iv})升破10根高点 {info['hi10']:.4g} 平空"
                elif exit_mode == "trail" and c > ext + sc["trail_atr_mult"] * a:
                    trail_px = ext + sc["trail_atr_mult"] * a
                    exit_reason = f"{strat_name}({iv})2.5×ATR追踪止盈（极值{ext:.4g}反弹破{trail_px:.4g}）"

            if exit_reason:
                op = "close_long" if side == "long" else "close_short"
                kind = "卖出" if side == "long" else "平空"
                fk = f"spec|{op}|{symbol}|{market}|{iv}|{info['bar_time']}"
                if fk not in ledger.filled_keys and fk not in used_keys:
                    sig = Signal(
                        action="该卖" if side == "long" else "该买",
                        symbol=symbol, market=market, interval=iv,
                        price=fill_px or c, bar_time=info["bar_time"],
                        reasons=[exit_reason], extras={"entry_source": "spec_combo"},
                    )
                    used_keys.add(fk)
                    decisions.append(Decision(fk, op, sig, fill_px or c,
                                              f"{exit_reason}。纸面已{'平多' if side == 'long' else '平空'}",
                                              kind, fill_price=fill_px))
            continue

        # —— 2) 空仓：检查三套策略触发信号 ——
        if existing or pos_key in used_pos or not info["signals"]:
            continue
        chosen = info["signals"][0]
        side = chosen["side"]
        c, a = info["close"], info["atr"]
        stop_dist = sc["stop_atr_mult"] * a
        stop_pct = stop_dist / c
        if stop_pct < sc["min_stop_pct"] or stop_pct > sc["max_stop_pct"]:
            continue
        stop_px = c - stop_dist if side == "long" else c + stop_dist
        if stop_px <= 0:
            continue
        risk_notional = min(
            equity * sc["risk_pct"] / max(stop_pct, 1e-4),
            equity * sc["max_notional_equity_pct"],
        )
        if risk_notional < 10.0:
            continue
        if open_count + opened_now >= max_pos:
            continue
        if open_notional + added_notional + risk_notional > max_notional + 1e-9:
            continue
        op = "open_long" if side == "long" else "open_short"
        kind = "买入" if side == "long" else "开空"
        fk = f"spec|{op}|{chosen['strategy']}|{symbol}|{market}|{iv}|{info['bar_time']}"
        if fk in ledger.filled_keys or fk in used_keys:
            continue
        why = (
            f"{chosen['name']}({iv})做{'多' if side == 'long' else '空'}："
            f"现价{c:.4g}，以损定仓{risk_notional:.0f}U，硬止损{stop_px:.4g}，"
            f"出场={'10根反向通道' if chosen['exit_mode'] == 'donchian' else '2.5×ATR追踪止盈'}"
        )
        extras = {
            "entry_source": "spec_combo",
            "sim_entry_regime": "spec_combo",
            "sim_entry_structure": chosen["strategy"],
            "entry_atr": a,
            "sim_entry_width": 2.0 * stop_dist,  # HALF_WIDTH_K=0.5 -> 实时硬止损 2.0×ATR
            "risk_notional_usdt": round(risk_notional, 2),
            "spec_strategy": chosen["strategy"],
            "spec_strategy_name": chosen["name"],
            "spec_exit_mode": chosen["exit_mode"],
            "spec_stop_price": stop_px,
            "spec_entry_bar_ts": info["bar_ts"],
            "spec_extreme": c,
        }
        sig = Signal(
            action="该买" if side == "long" else "该卖",
            symbol=symbol, market=market, interval=iv,
            price=c, bar_time=info["bar_time"], reasons=[why], extras=extras,
        )
        used_keys.add(fk)
        used_pos.add(pos_key)
        opened_now += 1
        added_notional += risk_notional
        decisions.append(Decision(fk, op, sig, c, f"{why}。纸面已开{'多' if side == 'long' else '空'}", kind))
    return decisions
