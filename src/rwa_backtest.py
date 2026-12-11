"""美股 / RWA 5 年样本内外对比回测（2026-12-11 新增）。

同时评估两类范式，并以 SPY 买入持有作基准：
  一、单标的事件驱动（1d，以损定仓 1%）：
      1) 美股顺势回调均值回归（Close > MA160 + RSI(2) < 10 + 站上 MA5 离场）
      2) 三重滤网·美股多头版（TSParams(sides='long')）
      3) 三重滤网·美股双边版（TSParams(sides='both')）
  二、跨资产组合轮动 + AI 多因子（1d，严格 t+1 执行，前 60% 样本内 / 后 40% 样本外）：
      1) 双动量 + 波动率目标（Dual Momentum + Vol Target）
      2) Walk-Forward AI 多因子打分（严格滚动前向岭回归 Ridge）
      3) 双动量 + AI 多因子融合（Ensemble 50/50）

两种费用口径并列展示：
  - 美股/RWA 现货口径：双边 0.10%（taker 0.05% + 滑点 5bps），无永续资金费；
  - 币安 RWA 永续口径：双边 0.10% + 永续资金费 0.01%/8h（约 0.03%/天，年化 ~10.95%）。

用法：
  python -m src.rwa_backtest
输出：var/rwa_backtest_report.md
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from .bt_engine import TABLE_HEAD, EngineConfig, fmt_row, simulate, summarize
from .rwa_history import DEFAULT_RWA_SYMBOLS, load_rwa_history
from .rwa_strategies import (
    AIMultiFactorParams,
    DualMomParams,
    PullbackParams,
    ai_multifactor_weights,
    align_close_panel,
    dual_momentum_weights,
    evaluate_rwa_live,
    make_pullback_exit_fn,
    pullback_signals,
    simulate_portfolio,
)
from .triple_screen import TSParams, find_signals

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")

PORT_HEAD = (
    "| 策略 | 区间 | 累计收益 | 年化CAGR | 夏普Sharpe | 最大回撤 | 卡玛Calmar | 平均仓位 | 年化换手 |\n"
    "|---|---|---:|---:|---:|---:|---:|---:|---:|"
)


def _port_row(name: str, label: str, m: dict[str, Any]) -> str:
    return (
        f"| {name} | {label} | {m['total_ret']:+.1%} | {m['cagr']:+.1%} | {m['sharpe']:.2f} | "
        f"{m['max_dd']:.1%} | {m['calmar']:.2f} | {m['avg_exp']:.1%} | {m['ann_to']:.1f}x |"
    )


def run_rwa_backtest(symbols: list[str], refresh: bool = False) -> dict[str, Any]:
    data: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        df = load_rwa_history(sym, "1d", refresh=refresh)
        if not df.empty:
            data[sym] = df
    close_df, _ = align_close_panel(data)
    # 有效回测区间从第 170 根（预热结束）开始；按前 60% / 后 40% 切分样本内/样本外
    valid_dates = close_df.index[170:]
    split_date = valid_dates[int(len(valid_dates) * 0.60)]
    split_ms = int(split_date.timestamp() * 1000)

    # ---------- 一、单标的事件驱动（1d，以损定仓 1%） ----------
    ec_spot = EngineConfig(cash=10_000.0, sizing="risk", risk_pct=0.01, max_leverage=1.0,
                           taker=0.0005, slippage=0.0005, funding_rate=0.0, max_stop_pct=0.25)
    ec_perp = EngineConfig(cash=10_000.0, sizing="risk", risk_pct=0.01, max_leverage=1.0,
                           taker=0.0005, slippage=0.0005, funding_rate=0.0001, funding_hours=8.0,
                           max_stop_pct=0.25)

    pb_p = PullbackParams()
    ts_long = TSParams(sides="long")
    ts_both = TSParams(sides="both")

    ev_trades: dict[str, list[dict[str, Any]]] = {
        "1. 美股顺势回调 RSI-2（现货口径）": [],
        "1b. 美股顺势回调 RSI-2（永续含资金费）": [],
        "2. 三重滤网·美股多头（现货口径）": [],
        "3. 三重滤网·美股双边（现货口径）": [],
    }
    for sym, df in data.items():
        entries, aux = pullback_signals(df, pb_p)
        ex_fn = make_pullback_exit_fn(aux, max_hold=pb_p.max_hold_bars)
        ev_trades["1. 美股顺势回调 RSI-2（现货口径）"] += simulate(
            df, entries, ec_spot, symbol=sym, interval="1d", bar_hours=24.0, exit_fn=ex_fn, strategy="pb_spot"
        )
        ev_trades["1b. 美股顺势回调 RSI-2（永续含资金费）"] += simulate(
            df, entries, ec_perp, symbol=sym, interval="1d", bar_hours=24.0, exit_fn=ex_fn, strategy="pb_perp"
        )
        ev_trades["2. 三重滤网·美股多头（现货口径）"] += simulate(
            df, find_signals(df, ts_long), ec_spot, symbol=sym, interval="1d", bar_hours=24.0, strategy="ts_long"
        )
        ev_trades["3. 三重滤网·美股双边（现货口径）"] += simulate(
            df, find_signals(df, ts_both), ec_spot, symbol=sym, interval="1d", bar_hours=24.0, strategy="ts_both"
        )
    ev_sums = {k: summarize(v, 10_000.0, split_ms) for k, v in ev_trades.items()}

    # ---------- 二、组合轮动 + AI 多因子 ----------
    w_spy = pd.DataFrame(0.0, index=close_df.index, columns=close_df.columns)
    if "SPYUSDT" in close_df.columns:
        w_spy["SPYUSDT"] = 1.0
    dm_p = DualMomParams()
    ai_p = AIMultiFactorParams()
    w_dm = dual_momentum_weights(close_df, dm_p)
    w_ai, _sc_ai = ai_multifactor_weights(close_df, ai_p)
    w_ens = 0.5 * w_dm + 0.5 * w_ai

    port_spot = {
        "基准 SPY 买入持有": simulate_portfolio(close_df, w_spy, taker=0.0, slippage=0.0, funding_daily=0.0, oos_split_date=split_date),
        "A 双动量 + 波动率目标": simulate_portfolio(close_df, w_dm, funding_daily=0.0, oos_split_date=split_date),
        "B Walk-Forward AI 多因子": simulate_portfolio(close_df, w_ai, funding_daily=0.0, oos_split_date=split_date),
        "C 双动量+AI 融合(Ensemble)": simulate_portfolio(close_df, w_ens, funding_daily=0.0, oos_split_date=split_date),
    }
    port_perp = {
        "A 双动量 + 波动率目标（永续含资金费）": simulate_portfolio(close_df, w_dm, funding_daily=0.0003, oos_split_date=split_date),
        "B Walk-Forward AI 多因子（永续含资金费）": simulate_portfolio(close_df, w_ai, funding_daily=0.0003, oos_split_date=split_date),
        "C 双动量+AI 融合（永续含资金费）": simulate_portfolio(close_df, w_ens, funding_daily=0.0003, oos_split_date=split_date),
    }

    live = evaluate_rwa_live(data, dm_p, ai_p)
    return {
        "symbols": sorted(data.keys()),
        "start_date": valid_dates[0].strftime("%Y-%m-%d"),
        "end_date": valid_dates[-1].strftime("%Y-%m-%d"),
        "split_date": split_date.strftime("%Y-%m-%d"),
        "ev_sums": ev_sums,
        "port_spot": port_spot,
        "port_perp": port_perp,
        "live": live,
    }


def write_rwa_report(res: dict[str, Any]) -> Path:
    L: list[str] = []
    L.append("# 美股 / RWA AI 交易策略 5 年样本内外回测报告")
    L.append("")
    L.append(f"生成时间：{datetime.now(TZ).strftime('%Y-%m-%d %H:%M')} 北京时间")
    L.append(f"标的池（{len(res['symbols'])} 个）：{', '.join(res['symbols'])}")
    L.append(f"有效评估区间：{res['start_date']} → {res['end_date']}（含 170 日预热；样本内/外切分点：{res['split_date']}，前 60% / 后 40%）")
    L.append("")

    L.append("## 一、跨资产轮动 & Walk-Forward AI 多因子（现货/美股无资金费口径）")
    L.append("")
    L.append(PORT_HEAD)
    for name, r in res["port_spot"].items():
        L.append(_port_row(name, "全样本", r["all"]))
        L.append(_port_row(name, "样本内", r["in_sample"]))
        L.append(_port_row(name, "样本外", r["out_sample"]))
    L.append("")

    L.append("## 二、币安 RWA 永续合约口径（含 0.01%/8h ≈ 年化 11% 资金费）")
    L.append("")
    L.append(PORT_HEAD)
    for name, r in res["port_perp"].items():
        L.append(_port_row(name, "全样本", r["all"]))
        L.append(_port_row(name, "样本外", r["out_sample"]))
    L.append("")

    L.append("## 三、按年份拆解（C 双动量+AI 融合 vs SPY 基准，现货口径）")
    L.append("")
    L.append(PORT_HEAD)
    spy_yr = res["port_spot"]["基准 SPY 买入持有"]["by_year"]
    ens_yr = res["port_spot"]["C 双动量+AI 融合(Ensemble)"]["by_year"]
    for yr in sorted(ens_yr.keys()):
        if yr in spy_yr:
            L.append(_port_row("SPY 基准", yr, spy_yr[yr]))
        L.append(_port_row("C 双动量+AI 融合", yr, ens_yr[yr]))
    L.append("")

    L.append("## 四、单标的事件驱动策略对比（1d 日线，以损定仓 1%）")
    L.append("")
    L.append(TABLE_HEAD)
    for name, sm in res["ev_sums"].items():
        L.append(fmt_row(f"{name}·全样本", sm["all"]))
        L.append(fmt_row(f"{name}·样本内", sm["in_sample"]))
        L.append(fmt_row(f"{name}·样本外", sm["out_sample"]))
    L.append("")

    live = res.get("live") or {}
    if live.get("ok"):
        L.append(f"## 五、最新只读信号快照（截至 {live['as_of']}，融合总仓位 {live['total_exposure_ensemble']:.1%}，现金 {live['cash_weight']:.1%}）")
        L.append("")
        L.append("| 标的 | 最新价 | 站上MA100 | 20日涨幅 | 60日涨幅 | AI评分 | 双动量权重 | AI权重 | 融合推荐权重 |")
        L.append("|---|---:|:---:|---:|---:|---:|---:|---:|---:|")
        for it in live["items"]:
            sc = f"{it['ai_score']:.1f}" if it["ai_score"] is not None else "-"
            L.append(
                f"| {it['symbol']} | {it['price']:.2f} | {'✓' if it['above_ma100'] else '✗'} | "
                f"{it['ret_20d_pct']:+.1f}% | {it['ret_60d_pct']:+.1f}% | {sc} | "
                f"{it['weight_dual_mom']:.1%} | {it['weight_ai']:.1%} | **{it['weight_ensemble']:.1%}** |"
            )
        L.append("")

    L.append("## 六、口径与风控说明")
    L.append("")
    L.append("- 数据代理：Yahoo Finance 复权日线（消除拆股跳空失真），对应 `config.yaml` 中 `universe.tradfi` 的核心美股/ETF/黄金白银原油 RWA 标的。")
    L.append("- 严格无前视：组合权重由 t 日收盘计算、t+1 日生效；AI 多因子 Ridge 模型在 t 日仅使用 `t - 5` 日前已完全兑现的历史样本训练。")
    L.append("- 成本对比：现货/美股券商口径含双边 0.10%（手续费+滑点）；币安 RWA 永续口径额外计提 0.01%/8h（年化 ~11%）资金费。")
    L.append("- 回测结果仅供研究与纸面验证，不构成投资建议；自动实盘默认保持关闭。")

    out_path = ROOT / "var" / "rwa_backtest_report.md"
    out_path.parent.mkdir(exist_ok=True)
    out_path.write_text("\n".join(L) + "\n", encoding="utf-8")
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="美股 / RWA 5 年样本内外回测")
    ap.add_argument("--symbols", default=",".join(DEFAULT_RWA_SYMBOLS))
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args(argv)
    syms = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    res = run_rwa_backtest(syms, refresh=a.refresh)
    rp = write_rwa_report(res)
    print(f"报告已生成：{rp}")
    print("\n--- 组合轮动 & AI 多因子（现货口径） ---")
    for name, r in res["port_spot"].items():
        print(_port_row(name, "全样本", r["all"]))
        print(_port_row(name, "样本外", r["out_sample"]))
    print("\n--- 组合轮动 & AI 多因子（币安永续含资金费口径） ---")
    for name, r in res["port_perp"].items():
        print(_port_row(name, "全样本", r["all"]))
        print(_port_row(name, "样本外", r["out_sample"]))
    print("\n--- 单标的事件驱动（1d） ---")
    for name, sm in res["ev_sums"].items():
        print(fmt_row(f"{name}·全样本", sm["all"]))
        print(fmt_row(f"{name}·样本外", sm["out_sample"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
