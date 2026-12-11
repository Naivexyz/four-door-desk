"""三重滤网策略与通用回测引擎单元测试（2026-12-11 新增）。"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.bt_engine import EngineConfig, EntrySignal, simulate, summarize
from src.triple_screen import TSParams, find_signals, latest_status, trend_side


def _mk_df(closes: list[float], spread: float = 0.005, start_ms: int = 1_700_000_000_000, step_ms: int = 3_600_000) -> pd.DataFrame:
    rows = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i > 0 else c
        hi = max(o, c) * (1 + spread)
        lo = min(o, c) * (1 - spread)
        t = start_ms + i * step_ms
        rows.append({
            "open_time_ms": t,
            "open": float(o),
            "high": float(hi),
            "low": float(lo),
            "close": float(c),
            "volume": 1000.0,
            "close_time_ms": t + step_ms - 1,
        })
    return pd.DataFrame(rows)


def test_bt_engine_2r_take_profit_and_risk_sizing():
    # 入场在 i=1，close=100，stop=98 -> 距离≈2；目标 2R ≈ 104；第 3 根 high 冲到 106 触发止盈
    closes = [100.0, 100.0, 101.0, 106.0, 105.0]
    df = _mk_df(closes, spread=0.001)
    ec = EngineConfig(cash=10_000.0, sizing="risk", risk_pct=0.01, max_leverage=5.0,
                      taker=0.0, slippage=0.0, funding_rate=0.0)
    tr = simulate(df, [EntrySignal(i=1, side="long", stop=98.0, target_r=2.0, tag="二买")],
                  ec, symbol="TEST", interval="1h", bar_hours=1.0, strategy="test")
    assert len(tr) == 1
    t = tr[0]
    assert t["exit_reason"] == "止盈"
    assert abs(t["risk_usdt"] - 100.0) < 1e-6
    assert abs(t["pnl_net"] - 200.0) < 1e-6
    assert abs(t["r_multiple"] - 2.0) < 1e-3


def test_bt_engine_conservative_same_bar_stop_wins():
    # 同一根内既触止损又触止盈，保守按止损计
    df = _mk_df([100.0, 100.0, 100.0, 100.0], spread=0.0)
    df.loc[2, "low"] = 95.0
    df.loc[2, "high"] = 110.0
    ec = EngineConfig(cash=10_000.0, sizing="risk", risk_pct=0.01, taker=0.0, slippage=0.0, funding_rate=0.0)
    tr = simulate(df, [EntrySignal(i=1, side="long", stop=98.0, target_r=2.0)],
                  ec, symbol="TEST", interval="1h", bar_hours=1.0)
    assert len(tr) == 1
    assert tr[0]["exit_reason"] == "止损"
    assert abs(tr[0]["r_multiple"] - (-1.0)) < 1e-3


def test_bt_engine_short_and_oos_split():
    closes = [100.0, 100.0, 95.0, 95.0, 100.0, 100.0, 103.0]
    df = _mk_df(closes, spread=0.0)
    ec = EngineConfig(cash=10_000.0, sizing="risk", risk_pct=0.01, taker=0.0, slippage=0.0, funding_rate=0.0)
    entries = [
        EntrySignal(i=1, side="short", stop=102.0, target_r=2.0, tag="二卖"),
        EntrySignal(i=5, side="short", stop=102.0, target_r=2.0, tag="三卖"),
    ]
    tr = simulate(df, entries, ec, symbol="TEST", interval="1h", bar_hours=1.0)
    assert len(tr) == 2
    assert tr[0]["pnl_net"] > 0
    assert tr[1]["pnl_net"] < 0
    split_ms = int(df["open_time_ms"].iloc[4])
    sm = summarize(tr, ec.cash, split_ms)
    assert sm["in_sample"]["trades"] == 1 and sm["in_sample"]["win_rate"] == 1.0
    assert sm["out_sample"]["trades"] == 1 and sm["out_sample"]["win_rate"] == 0.0


def test_triple_screen_trend_side():
    # 先平后升：尾部 MA40 > MA160 -> +1
    closes = [100.0] * 180 + list(np.linspace(100.0, 160.0, 80))
    df = _mk_df(closes)
    ts = trend_side(df)
    assert int(ts.iloc[-1]) == 1
    assert int(ts.iloc[10]) == 0  # 预热期数据不足


def test_triple_screen_no_lookahead_and_signal_contract():
    # 构造带趋势+回踩的合成序列，验证截断前缀后的信号与完整序列中早于截断点的信号一致（无前视）
    rng = np.random.default_rng(42)
    t = np.arange(600)
    base = 100.0 + 0.15 * t + 8.0 * np.sin(t / 18.0) + rng.normal(0, 0.3, size=len(t))
    df = _mk_df(list(base), spread=0.004)
    p = TSParams(require_macd=False, time_ratio=0.2, max_ordinal=4, hold_ma160=False)
    full = find_signals(df, p)
    cut = 420
    sub = find_signals(df.iloc[:cut].reset_index(drop=True), p)
    full_before = [(s.i, s.side, round(s.stop, 6), s.tag) for s in full if s.i < cut]
    sub_all = [(s.i, s.side, round(s.stop, 6), s.tag) for s in sub]
    assert full_before == sub_all, f"前视不一致: {full_before} != {sub_all}"
    # 验证 latest_status 结构
    st = latest_status(df, p)
    assert "status" in st and st["status"] != "数据不足"


def main() -> int:
    tests = [
        test_bt_engine_2r_take_profit_and_risk_sizing,
        test_bt_engine_conservative_same_bar_stop_wins,
        test_bt_engine_short_and_oos_split,
        test_triple_screen_trend_side,
        test_triple_screen_no_lookahead_and_signal_contract,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"{len(tests)} passed, 0 failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
