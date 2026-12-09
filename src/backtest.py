"""四道门离线回测（2026-12-09 新增）。

口径：
  - 逐根已收盘 K 重放 evaluate_chart，status=可交易机会才开仓，
    成交价=信号根收盘价，同标的同时最多一仓。
  - 出场 = 新版硬止损 max(区宽半宽, 1×ATR，封顶入场价 10%)
    + 完整复用 _fd_trend_end + 备用出场 _fd_backup_exit
    （ATR 追踪止损 2.0× / 高一级连续 unknown 3 根平）。
  - 费用：taker 0.05%/边 + 滑点 5bps/边 + 资金费 0.01%/8h（有符号，多付空收）。
  - 仓位：500U 保证金 ×3 倍 = 1500U 名义，本金 1 万 U。
  - 数据：本机 fapi 与 api.binance.com 均 451，唯一可用源是
    data-api.binance.vision 现货归档；回测用现货 K 线作永续价格代理。

用法：
  python3 -m src.backtest --symbols BTCUSDT,ETHUSDT,SOLUSDT --intervals 1h,4h --limit 500 --cash 10000
输出：var/backtest_report.md、var/backtest_trades_<日期>.csv；K 线缓存 data/klines/。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")

VISION_KLINES = "https://data-api.binance.vision/api/v3/klines"
INTERVAL_SEC = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}
WARMUP_BARS = 200  # 结构拟合需要回看（通道次级 140 + 门 150），前 200 根只预热不开仓
WINDOW_BARS = 260  # 每根重放只取最近 260 根（覆盖全部回看窗口，控制耗时）

# 趋势结束判断需要的高一级周期（与 paper_sim.FD_HIGHER_INTERVAL 一致）
HIGHER = {"1h": "4h", "4h": "1d"}


def _load_cfg() -> dict:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _cache_path(symbol: str, interval: str) -> Path:
    return ROOT / "data" / "klines" / f"{symbol}_{interval}.json"


def fetch_series(symbol: str, interval: str, limit: int) -> pd.DataFrame:
    """现货归档 K 线（data-api.binance.vision），带本地缓存；只返回已收盘 K。"""
    path = _cache_path(symbol, interval)
    raw = None
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list) and len(raw) >= limit:
                raw = raw[-limit:]
            elif isinstance(raw, list) and raw:
                pass  # 缓存不足仍先用缓存（离线时），否则重新拉
            else:
                raw = None
        except (OSError, ValueError):
            raw = None
    if raw is None or len(raw) < limit:
        resp = requests.get(
            VISION_KLINES,
            params={"symbol": symbol.upper(), "interval": interval, "limit": int(limit)},
            timeout=30,
            headers={"User-Agent": "four-door-desk/backtest"},
        )
        resp.raise_for_status()
        raw = resp.json()
        if not isinstance(raw, list) or not raw:
            raise RuntimeError(f"{symbol} {interval} 返回空数据")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(raw), encoding="utf-8")
    rows = [
        {
            "open_time_ms": int(item[0]),
            "open": float(item[1]),
            "high": float(item[2]),
            "low": float(item[3]),
            "close": float(item[4]),
            "volume": float(item[5]),
            "close_time_ms": int(item[6]),
        }
        for item in raw
    ]
    df = pd.DataFrame(rows)
    df["open_time"] = pd.to_datetime(df["open_time_ms"], unit="ms", utc=True).dt.tz_convert(TZ)
    df["close_time"] = pd.to_datetime(df["close_time_ms"], unit="ms", utc=True).dt.tz_convert(TZ)
    now_ms = int(time.time() * 1000)
    df = df.loc[df["close_time_ms"] < now_ms].reset_index(drop=True)
    return df


def _bar_time_ms(df: pd.DataFrame, i: int) -> int:
    return int(df["open_time_ms"].iloc[i])


def _signal_for_window(df: pd.DataFrame, cfg: dict, symbol: str, interval: str, end_i: int):
    """对 df[:end_i+1] 的最后一根已收盘 K 算 rules 信号（带通道对象，供 _fd_trend_end 用）。"""
    from .indicators import add_indicators
    from .rules import evaluate_bar

    lo = max(0, end_i + 1 - WINDOW_BARS)
    win = add_indicators(df.iloc[lo : end_i + 1].copy(), cfg)
    if len(win) < 30:
        return None
    try:
        return evaluate_bar(win, cfg, symbol, "futures_um", interval)
    except Exception:
        return None


def run_backtest(symbols: list[str], intervals: list[str], limit: int, cash: float, cfg: dict) -> dict[str, Any]:
    from .indicators import add_indicators
    from .opportunity import _atr, _closed_candles, evaluate_chart, style_for_interval
    from .paper_sim import _fd_backup_exit, _fd_trend_end, _stop_distance, _zone_width
    from .rules import Signal, evaluate_bar
    from .scan import build_chart_payload

    paper = cfg.get("paper") or {}
    margin = float(paper.get("order_margin_usdt", 500) or 500)
    lev = float(paper.get("leverage", 3) or 3)
    notional = margin * lev
    taker = float(paper.get("taker_fee_rate", 0.0005) or 0.0005)
    slip = float(paper.get("slippage_bps", 5) or 5) / 10000.0
    funding_rate = float(paper.get("funding_rate_default", 0.0001) or 0.0001)
    funding_hours = float(paper.get("funding_interval_hours", 8) or 8)
    fd_exit = paper.get("four_door_exit") or {}
    trail_mult = float(fd_exit.get("trailing_atr_mult", 2.0) or 2.0)
    no_channel_bars = int(fd_exit.get("no_channel_bars", 3) or 3)

    # 1d 只作 4h/1h 持仓的趋势结束判断辅助，不交易
    aux_intervals = sorted({HIGHER[iv] for iv in intervals if iv in HIGHER} - set(intervals))

    series: dict[tuple[str, str], pd.DataFrame] = {}
    for sym in symbols:
        for iv in sorted(set(intervals) | set(aux_intervals)):
            df = add_indicators(fetch_series(sym, iv, limit), cfg)
            series[(sym, iv)] = df

    def fmt_time(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, TZ).strftime("%Y-%m-%d %H:%M")

    trades: list[dict[str, Any]] = []
    open_pos: dict[str, dict[str, Any]] = {}  # symbol -> 持仓
    equity = cash
    realized_curve: list[float] = [cash]  # 已实现权益（每笔平仓后）；最大回撤按此计
    peak = cash
    max_dd = 0.0
    bars_replayed = 0
    signals_seen = 0

    for sym in symbols:
        for iv in intervals:
            df = series[(sym, iv)]
            step = INTERVAL_SEC[iv]
            for i in range(WARMUP_BARS, len(df)):
                bar = df.iloc[i]
                bar_ms = _bar_time_ms(df, i)
                bar_time = fmt_time(bar_ms)
                close = float(bar["close"])
                bars_replayed += 1
                # --- 在手仓先算出场（只在持仓自身的周期上检查；入场当根不检查）---
                pos = open_pos.get(sym)
                if pos is not None and iv == pos["entry_interval"] and pos["entry_bar_i"] != i:
                    # 资金费按本周期计提（多付空收）
                    hours = step / 3600.0
                    signed = funding_rate * (hours / funding_hours)
                    pos["funding"] += pos["notional"] * signed * (1 if pos["side"] == "long" else -1)
                    exited = False
                    exit_price = None
                    exit_reason = ""
                    # (1) 硬止损：日内高低刺穿止损价
                    stop = pos["stop_price"]
                    if pos["side"] == "long" and float(bar["low"]) <= stop:
                        exit_price, exit_reason = stop * (1 - slip), "硬止损"
                        exited = True
                    elif pos["side"] == "short" and float(bar["high"]) >= stop:
                        exit_price, exit_reason = stop * (1 + slip), "硬止损"
                        exited = True
                    if not exited:
                        # (2)(3) 趋势结束 + 备用出场（完整复用 paper_sim 逻辑）
                        sigs = []
                        entry_sig = _signal_for_window(df, cfg, sym, iv, i)
                        if entry_sig is not None:
                            sigs.append(entry_sig)
                        h1 = HIGHER.get(iv)
                        if h1 and (sym, h1) in series:
                            hdf = series[(sym, h1)]
                            # 高一级只取在当前根收盘前已收盘的根（开盘 + 周期 <= 当前根收盘），
                            # 正在形成的根不算——否则会用到未来的收盘价（前视偏差）。
                            h_step = INTERVAL_SEC[h1]
                            cut = bar_ms + step * 1000 - h_step * 1000
                            j = int(hdf["open_time_ms"].searchsorted(cut, side="right")) - 1
                            if j >= 0:
                                hs = _signal_for_window(hdf, cfg, sym, h1, j)
                                if hs is not None:
                                    sigs.append(hs)
                        h2 = HIGHER.get(h1 or "")
                        if h2 and (sym, h2) in series:
                            hdf2 = series[(sym, h2)]
                            h2_step = INTERVAL_SEC[h2]
                            cut2 = bar_ms + step * 1000 - h2_step * 1000
                            j2 = int(hdf2["open_time_ms"].searchsorted(cut2, side="right")) - 1
                            if j2 >= 0:
                                hs2 = _signal_for_window(hdf2, cfg, sym, h2, j2)
                                if hs2 is not None:
                                    sigs.append(hs2)
                        if sigs:
                            verdict, hsig, _why = _fd_trend_end(pos["side"], iv, sigs)
                            if verdict == "exit" and hsig is not None:
                                fill = float(hsig.price)
                                exit_price = fill * (1 - slip) if pos["side"] == "long" else fill * (1 + slip)
                                exit_reason = "趋势结束"
                                exited = True
                            elif verdict != "exit":
                                bverdict, bsig, _bwhy = _fd_backup_exit(
                                    pos["side"], iv, sigs, pos, verdict,
                                    trailing_atr_mult=trail_mult, no_channel_bars=no_channel_bars,
                                )
                                if bverdict == "exit" and bsig is not None:
                                    fill = float(bsig.price)
                                    exit_price = fill * (1 - slip) if pos["side"] == "long" else fill * (1 + slip)
                                    exit_reason = "ATR追踪止损" if "追踪" in _bwhy else "高一级连续unknown"
                                    exited = True
                    if exited and exit_price is not None:
                        qty = pos["qty"]
                        entry_fill = pos["entry_fill"]
                        if pos["side"] == "long":
                            gross = (exit_price - entry_fill) * qty
                        else:
                            gross = (entry_fill - exit_price) * qty
                        exit_notional = qty * exit_price
                        fee = pos["entry_fee"] + exit_notional * taker
                        pnl_net = gross - fee - pos["funding"]
                        risk = pos["risk_usdt"]
                        trades.append(
                            {
                                "symbol": sym,
                                "interval": pos["entry_interval"],
                                "side": pos["side"],
                                "entry_time": pos["entry_time"],
                                "entry_price": round(entry_fill, 8),
                                "exit_time": bar_time,
                                "exit_price": round(exit_price, 8),
                                "exit_reason": exit_reason,
                                "qty": round(qty, 8),
                                "notional": round(pos["notional"], 2),
                                "risk_usdt": round(risk, 2),
                                "pnl_gross": round(gross, 2),
                                "fees": round(fee, 2),
                                "funding": round(pos["funding"], 2),
                                "pnl_net": round(pnl_net, 2),
                                "r_multiple": round(pnl_net / risk, 2) if risk > 0 else 0.0,
                                "bars_held": i - pos["entry_bar_i"],
                            }
                        )
                        equity += pnl_net
                        realized_curve.append(equity)
                        if equity > peak:
                            peak = equity
                        dd = peak - equity
                        if dd > max_dd:
                            max_dd = dd
                        del open_pos[sym]
                        pos = None
                # --- 开仓：本根重放 evaluate_chart ---
                if pos is None:
                    lo = max(0, i + 1 - WINDOW_BARS)
                    win = df.iloc[lo : i + 1].copy()
                    try:
                        sig = evaluate_bar(win, cfg, sym, "futures_um", iv)
                    except Exception:
                        continue
                    try:
                        chart = build_chart_payload(win, sig)
                    except Exception:
                        continue
                    chart["market"] = "futures_um"
                    try:
                        row = evaluate_chart(chart, style_for_interval(iv))
                    except Exception:
                        continue
                    if not row or row.get("status") != "可交易机会":
                        continue
                    direction = row.get("direction")
                    if direction not in ("多", "空"):
                        continue
                    signals_seen += 1
                    side = "long" if direction == "多" else "short"
                    width = _zone_width(row)
                    try:
                        bars = _closed_candles(chart)
                        entry_atr = _atr(bars) or 0.0
                    except Exception:
                        entry_atr = 0.0
                    entry_fill = close * (1 + slip) if side == "long" else close * (1 - slip)
                    qty = notional / entry_fill
                    entry_fee = notional * taker
                    if width is None or width <= 0:
                        continue
                    dist = _stop_distance(entry_fill, width, entry_atr if entry_atr > 0 else None)
                    if dist <= 0:
                        continue
                    stop_price = entry_fill - dist if side == "long" else entry_fill + dist
                    open_pos[sym] = {
                        "symbol": sym,
                        "side": side,
                        "entry_interval": iv,
                        "entry_bar_i": i,
                        "entry_index": (iv, i),
                        "entry_time": bar_time,
                        "entry_fill": entry_fill,
                        "qty": qty,
                        "notional": notional,
                        "entry_fee": entry_fee,
                        "funding": 0.0,
                        "risk_usdt": dist * qty,
                        "stop_price": stop_price,
                        "entry_atr": entry_atr,
                        "fd_trail_extreme": entry_fill,
                        "fd_unknown_bars": 0,
                    }
    closed = [t for t in trades]
    wins = [t for t in closed if t["pnl_net"] > 0]
    total_net = sum(t["pnl_net"] for t in closed)
    # 期末权益：已实现权益 + 持有仓按最后重放收盘标记的浮盈（近似值）
    final_equity = equity
    for sym, p in open_pos.items():
        last_close = float(series[(sym, p["entry_interval"])]["close"].iloc[-1])
        if p["side"] == "long":
            final_equity += (last_close - p["entry_fill"]) * p["qty"]
        else:
            final_equity += (p["entry_fill"] - last_close) * p["qty"]
    avg_r = (sum(t["r_multiple"] for t in closed) / len(closed)) if closed else 0.0
    by_reason: dict[str, dict[str, Any]] = {}
    for t in closed:
        r = by_reason.setdefault(t["exit_reason"], {"count": 0, "pnl": 0.0, "wins": 0})
        r["count"] += 1
        r["pnl"] += t["pnl_net"]
        if t["pnl_net"] > 0:
            r["wins"] += 1
    return {
        "symbols": symbols,
        "intervals": intervals,
        "limit": limit,
        "cash": cash,
        "bars_replayed": bars_replayed,
        "signals_seen": signals_seen,
        "trades": trades,
        "open_positions": [
            {
                "symbol": sym,
                "side": p["side"],
                "interval": p["entry_interval"],
                "entry_time": p["entry_time"],
                "entry_price": round(p["entry_fill"], 8),
                "qty": round(p["qty"], 8),
                "notional": round(p["notional"], 2),
                "funding_accrued": round(p["funding"], 2),
            }
            for sym, p in open_pos.items()
        ],
        "closed_count": len(closed),
        "win_count": len(wins),
        "win_rate": (len(wins) / len(closed)) if closed else 0.0,
        "avg_r": avg_r,
        "total_net": total_net,
        "final_equity": final_equity,
        "max_drawdown": max_dd,
        "by_reason": by_reason,
    }


def write_outputs(result: dict[str, Any], date_str: str) -> tuple[Path, Path]:
    var_dir = ROOT / "var"
    var_dir.mkdir(parents=True, exist_ok=True)
    csv_path = var_dir / f"backtest_trades_{date_str}.csv"
    fields = [
        "symbol", "interval", "side", "entry_time", "entry_price", "exit_time", "exit_price",
        "exit_reason", "qty", "notional", "risk_usdt", "pnl_gross", "fees", "funding",
        "pnl_net", "r_multiple", "bars_held",
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for t in result["trades"]:
            w.writerow({k: t.get(k) for k in fields})
    lines: list[str] = []
    lines.append("# 四道门回测报告")
    lines.append("")
    lines.append(f"生成时间：{datetime.now(TZ).strftime('%Y-%m-%d %H:%M')} 北京时间")
    lines.append(f"标的：{', '.join(result['symbols'])}；周期：{', '.join(result['intervals'])}；每系列 {result['limit']} 根 K 线")
    lines.append(f"重放根数：{result['bars_replayed']}（预热 {WARMUP_BARS} 根/系列后逐根重放）；可交易机会信号：{result['signals_seen']} 个")
    lines.append("")
    lines.append("## 结论（先说）")
    lines.append("")
    if result["closed_count"] and result["total_net"] < 0:
        lines.append(
            f"策略仍未验证有效：{result['closed_count']} 笔已平，胜率 {result['win_rate']:.1%}，"
            f"平均 R {result['avg_r']:.2f}，总净盈亏 {result['total_net']:.2f} USDT。"
            "只看回测，不要据此实盘。"
        )
    elif result["closed_count"]:
        lines.append(
            f"{result['closed_count']} 笔已平，胜率 {result['win_rate']:.1%}，"
            f"平均 R {result['avg_r']:.2f}，总净盈亏 {result['total_net']:.2f} USDT。"
            "样本小，仍未验证有效，不要据此实盘。"
        )
    else:
        lines.append("无已平仓交易，无法评价策略。")
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append(f"- 已平仓：{result['closed_count']} 笔（另 {len(result['open_positions'])} 笔持有，未计入盈亏）")
    lines.append(f"- 胜率：{result['win_rate']:.1%}（胜 {result['win_count']} 笔）")
    lines.append(f"- 平均 R：{result['avg_r']:.2f}")
    lines.append(f"- 总净盈亏：{result['total_net']:.2f} USDT（含手续费与资金费）")
    lines.append(f"- 最大回撤：{result['max_drawdown']:.2f} USDT（按已实现权益曲线计，未含持有仓盘中浮亏）")
    lines.append(f"- 期末权益：{result['final_equity']:.2f} USDT（本金 {result['cash']:.2f} USDT，持有仓按最后收盘标记估算）")
    lines.append("")
    lines.append("## 出场分布")
    lines.append("")
    for reason, agg in sorted(result["by_reason"].items(), key=lambda kv: -kv[1]["count"]):
        avg_r = ""
        rs = [t["r_multiple"] for t in result["trades"] if t["exit_reason"] == reason]
        if rs:
            avg_r = f"，平均 R {sum(rs) / len(rs):.2f}"
        lines.append(f"- {reason}：{agg['count']} 笔（{agg['wins']} 胜），合计 {agg['pnl']:.2f} USDT{avg_r}")
    if result["open_positions"]:
        lines.append("")
        lines.append("## 持有仓（回测结束时未平）")
        lines.append("")
        for p in result["open_positions"]:
            lines.append(
                f"- {p['symbol']} {p['interval']} {'多' if p['side'] == 'long' else '空'}，"
                f"入场 {p['entry_time']} @ {p['entry_price']}，名义 {p['notional']:.0f}U，"
                f"已计资金费 {p['funding_accrued']:.2f}U"
            )
    lines.append("")
    lines.append("## 口径")
    lines.append("")
    lines.append("- 逐根已收盘 K 重放 evaluate_chart，status=可交易机会才开仓，成交价=信号根收盘价，同标的同时最多一仓。")
    lines.append("- 出场：硬止损 max(区宽半宽, 1×ATR，封顶入场价 10%，日内高低刺穿触发）+ _fd_trend_end + _fd_backup_exit（ATR 追踪止损 2.0× / 高一级连续 unknown 3 根平）。")
    lines.append("- 费用：taker 0.05%/边 + 滑点 5bps/边 + 资金费 0.01%/8h（有符号，多付空收，按持仓周期计提）。")
    lines.append("- 仓位：500U 保证金 ×3 倍 = 1500U 名义，本金 1 万 U；R = 净盈亏 / 初始风险（止损距离 × 数量）。")
    lines.append("- 数据限制：本机 fapi 与 api.binance.com 均 451，唯一可用源是 data-api.binance.vision 现货归档；回测用现货 K 线作永续价格代理，资金费按默认费率计提、未用真实费率。")
    lines.append("- ATR 来源差异未消除：回测用 opportunity._atr（截尾均值）算入场 ATR；纸面信号用信号 extras['atr']。两者口径不同，结果仅供对照。")
    lines.append(f"- 逐笔清单：var/backtest_trades_{date_str}.csv；K 线缓存：data/klines/。")
    report_path = var_dir / "backtest_report.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path, csv_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="四道门离线回测")
    parser.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT")
    parser.add_argument("--intervals", default="1h,4h")
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--cash", type=float, default=10000)
    args = parser.parse_args(argv)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    intervals = [s.strip() for s in args.intervals.split(",") if s.strip()]
    cfg = _load_cfg()
    t0 = time.time()
    result = run_backtest(symbols, intervals, args.limit, args.cash, cfg)
    date_str = datetime.now(TZ).strftime("%Y-%m-%d")
    report_path, csv_path = write_outputs(result, date_str)
    print(f"已平仓：{result['closed_count']} 笔（另 {len(result['open_positions'])} 笔持有）")
    print(f"胜率：{result['win_rate']:.1%}，平均 R：{result['avg_r']:.2f}，总净盈亏：{result['total_net']:.2f} USDT")
    print(f"最大回撤：{result['max_drawdown']:.2f} USDT，期末权益：{result['final_equity']:.2f} USDT")
    for reason, agg in sorted(result["by_reason"].items(), key=lambda kv: -kv[1]["count"]):
        print(f"  {reason}：{agg['count']} 笔（{agg['wins']} 胜），合计 {agg['pnl']:.2f} USDT")
    print(f"报告：{report_path}")
    print(f"逐笔：{csv_path}")
    print(f"耗时：{time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
