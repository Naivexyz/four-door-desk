"""通用回测撮合引擎（2026-12-11 新增）。

和具体策略解耦：策略只负责给出「入场信号」（信号根下标、方向、止损价），
引擎统一负责成交、止损/止盈、费用、资金费、仓位计算与统计，保证不同策略同口径可比。

口径（与 src/backtest.py 保持一致的部分）：
  - 成交价 = 信号根收盘价 ± 滑点（信号在收盘确认后立即市价进场）。
  - taker 手续费每边、滑点每边、资金费按持仓时长计提（多付空收）。
  - 同一 (标的, 周期) 同时最多一仓；持仓期间的新信号忽略。
  - 从入场下一根起逐根检查：同一根内止损与止盈都被触及时按止损计（保守）。
  - 跳空越过止损/止盈时按开盘价成交。

仓位两种模式：
  - fixed：固定名义（如 500U×3 = 1500U），即旧口径；
  - risk ：以损定仓，每笔亏到止损 = 本金 × risk_pct（资料：以损定仓 1%/2%），
           名义再受 max_leverage × 本金 上限约束。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

TZ = ZoneInfo("Asia/Shanghai")


@dataclass
class EntrySignal:
    i: int                      # 信号根下标（已收盘）
    side: str                   # "long" / "short"
    stop: float                 # 止损价
    target_r: float | None = 2.0  # 止盈 = 入场 ± R × target_r；None = 不设固定止盈
    tag: str = ""               # 形态/位置标签（如 二买/三买）
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class EngineConfig:
    cash: float = 10_000.0
    sizing: str = "risk"         # "risk" | "fixed"
    risk_pct: float = 0.01       # 以损定仓：每笔风险占本金比例
    fixed_notional: float = 1500.0
    max_leverage: float = 3.0    # 单笔名义上限 = cash × max_leverage
    taker: float = 0.0005
    slippage: float = 0.0005
    funding_rate: float = 0.0001
    funding_hours: float = 8.0
    max_hold_bars: int | None = None
    min_stop_pct: float = 0.0    # 止损距离小于入场价该比例的信号跳过（避免费用吃掉 R）
    max_stop_pct: float = 0.15   # 止损距离大于该比例的信号跳过


def _fmt(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, TZ).strftime("%Y-%m-%d %H:%M")


def simulate(
    df: pd.DataFrame,
    entries: Iterable[EntrySignal],
    ec: EngineConfig,
    *,
    symbol: str,
    interval: str,
    bar_hours: float,
    exit_fn: Callable[[int, dict[str, Any]], float | None] | None = None,
    strategy: str = "",
) -> list[dict[str, Any]]:
    """单一 (标的, 周期) 序列撮合。exit_fn(j, pos) 返回出场价则在第 j 根收盘按该价离场（策略自定义出场）。"""
    o = df["open"].to_numpy(float)
    h = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    t = df["open_time_ms"].to_numpy(np.int64)
    n = len(df)
    by_i: dict[int, EntrySignal] = {}
    for e in entries:
        if 0 <= e.i < n - 1 and e.i not in by_i:
            by_i[e.i] = e
    trades: list[dict[str, Any]] = []
    funding_per_bar = ec.funding_rate * (bar_hours / ec.funding_hours)
    i = 0
    order = sorted(by_i)
    k = 0
    while k < len(order):
        i = order[k]
        e = by_i[i]
        k += 1
        long = e.side == "long"
        fill = c[i] * (1 + ec.slippage) if long else c[i] * (1 - ec.slippage)
        dist = (fill - e.stop) if long else (e.stop - fill)
        if not np.isfinite(dist) or dist <= 0:
            continue
        if dist / fill < ec.min_stop_pct or dist / fill > ec.max_stop_pct:
            continue
        if ec.sizing == "risk":
            qty = ec.cash * ec.risk_pct / dist
            notional = qty * fill
            cap = ec.cash * ec.max_leverage
            if notional > cap:
                qty = cap / fill
                notional = cap
        else:
            notional = ec.fixed_notional
            qty = notional / fill
        risk_usdt = dist * qty
        target = None
        if e.target_r:
            target = fill + e.target_r * dist if long else fill - e.target_r * dist
        pos = {"side": e.side, "entry_i": i, "fill": fill, "entry_price": fill,
               "stop": e.stop, "target": target,
               "qty": qty, "risk_per_unit": dist, "extreme": fill, **e.meta}
        exit_px = None
        reason = ""
        j = i + 1
        funding = 0.0
        while j < n:
            funding += notional * funding_per_bar * (1 if long else -1)
            stop_px = pos["stop"]
            if long:
                if o[j] <= stop_px:
                    exit_px, reason = o[j], "止损(跳空)"
                elif target is not None and o[j] >= target:
                    exit_px, reason = o[j], "止盈(跳空)"
                elif lo[j] <= stop_px:
                    exit_px, reason = stop_px, "止损"
                elif target is not None and h[j] >= target:
                    exit_px, reason = target, "止盈"
            else:
                if o[j] >= stop_px:
                    exit_px, reason = o[j], "止损(跳空)"
                elif target is not None and o[j] <= target:
                    exit_px, reason = o[j], "止盈(跳空)"
                elif h[j] >= stop_px:
                    exit_px, reason = stop_px, "止损"
                elif target is not None and lo[j] <= target:
                    exit_px, reason = target, "止盈"
            if exit_px is None and exit_fn is not None:
                px = exit_fn(j, pos)
                if px is not None:
                    exit_px, reason = px, pos.get("exit_reason", "策略出场")
            if exit_px is None and ec.max_hold_bars and j - i >= ec.max_hold_bars:
                exit_px, reason = c[j], "超时"
            if exit_px is not None:
                break
            pos["extreme"] = max(pos["extreme"], h[j]) if long else min(pos["extreme"], lo[j])
            j += 1
        if exit_px is None:
            # 数据结束仍持有：按最后收盘标记，记为未平
            j = n - 1
            exit_px, reason = c[j], "未平(期末标记)"
        if reason.startswith("止损") or reason in ("策略出场", "超时") or reason.startswith("未平"):
            exit_fill = exit_px * (1 - ec.slippage) if long else exit_px * (1 + ec.slippage)
        else:
            exit_fill = exit_px  # 止盈按挂单价成交，不计滑点
        gross = (exit_fill - fill) * qty if long else (fill - exit_fill) * qty
        fees = notional * ec.taker + qty * exit_fill * ec.taker
        net = gross - fees - funding
        trades.append({
            "strategy": strategy,
            "symbol": symbol,
            "interval": interval,
            "side": e.side,
            "tag": e.tag,
            "entry_ms": int(t[i]),
            "exit_ms": int(t[j]),
            "entry_time": _fmt(int(t[i])),
            "exit_time": _fmt(int(t[j])),
            "entry_price": round(fill, 8),
            "stop_price": round(e.stop, 8),
            "target_price": round(target, 8) if target is not None else None,
            "exit_price": round(exit_fill, 8),
            "exit_reason": reason,
            "notional": round(notional, 2),
            "risk_usdt": round(risk_usdt, 2),
            "pnl_gross": round(gross, 2),
            "fees": round(fees, 2),
            "funding": round(funding, 2),
            "pnl_net": round(net, 2),
            "r_multiple": round(net / risk_usdt, 3) if risk_usdt > 0 else 0.0,
            "bars_held": int(j - i),
            "closed": not reason.startswith("未平"),
        })
        # 持仓期间的信号全部跳过
        while k < len(order) and order[k] <= j:
            k += 1
    return trades


# ---------------------------------------------------------------- 统计

def _stats(tr: list[dict[str, Any]], cash: float) -> dict[str, Any]:
    closed = [x for x in tr if x.get("closed", True)]
    n = len(closed)
    if n == 0:
        return {"trades": 0, "win_rate": 0.0, "avg_r": 0.0, "pf": 0.0, "net": 0.0,
                "max_dd": 0.0, "max_dd_pct": 0.0, "avg_win_r": 0.0, "avg_loss_r": 0.0}
    closed = sorted(closed, key=lambda x: x["exit_ms"])
    wins = [x for x in closed if x["pnl_net"] > 0]
    losses = [x for x in closed if x["pnl_net"] <= 0]
    gp = sum(x["pnl_net"] for x in wins)
    gl = -sum(x["pnl_net"] for x in losses)
    eq = cash
    peak = cash
    mdd = 0.0
    mdd_pct = 0.0
    for x in closed:
        eq += x["pnl_net"]
        peak = max(peak, eq)
        if peak - eq > mdd:
            mdd = peak - eq
            mdd_pct = mdd / peak
    return {
        "trades": n,
        "win_rate": len(wins) / n,
        "avg_r": sum(x["r_multiple"] for x in closed) / n,
        "avg_win_r": (sum(x["r_multiple"] for x in wins) / len(wins)) if wins else 0.0,
        "avg_loss_r": (sum(x["r_multiple"] for x in losses) / len(losses)) if losses else 0.0,
        "pf": (gp / gl) if gl > 0 else float("inf") if gp > 0 else 0.0,
        "net": sum(x["pnl_net"] for x in closed),
        "max_dd": mdd,
        "max_dd_pct": mdd_pct,
    }


def summarize(trades: list[dict[str, Any]], cash: float, oos_split_ms: int | None = None) -> dict[str, Any]:
    """整体 + 样本内/样本外 + 按标的/周期/年份/标签拆分。"""
    out: dict[str, Any] = {"all": _stats(trades, cash)}
    if oos_split_ms is not None:
        out["in_sample"] = _stats([x for x in trades if x["entry_ms"] < oos_split_ms], cash)
        out["out_sample"] = _stats([x for x in trades if x["entry_ms"] >= oos_split_ms], cash)
    def group(key: Callable[[dict[str, Any]], str]) -> dict[str, Any]:
        g: dict[str, list] = {}
        for x in trades:
            g.setdefault(key(x), []).append(x)
        return {k: _stats(v, cash) for k, v in sorted(g.items())}
    out["by_symbol"] = group(lambda x: x["symbol"])
    out["by_interval"] = group(lambda x: x["interval"])
    out["by_year"] = group(lambda x: x["entry_time"][:4])
    out["by_side"] = group(lambda x: x["side"])
    out["by_tag"] = group(lambda x: x.get("tag") or "-")
    return out


def fmt_row(name: str, s: dict[str, Any]) -> str:
    pf = "∞" if s["pf"] == float("inf") else f"{s['pf']:.2f}"
    return (f"| {name} | {s['trades']} | {s['win_rate']:.1%} | {s['avg_r']:+.3f} | {pf} | "
            f"{s['net']:+.2f} | {s['max_dd']:.2f} ({s['max_dd_pct']:.1%}) |")


TABLE_HEAD = ("| 组 | 笔数 | 胜率 | 平均R(期望) | 盈亏因子PF | 净盈亏U | 最大回撤U |\n"
              "|---|---:|---:|---:|---:|---:|---:|")
