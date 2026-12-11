"""美股 / RWA AI 交易策略单元测试（2026-12-11 新增）。

重点验证无前视偏差（Look-ahead Bias Check）、熊市空仓避险、成本扣除与只读接口结构。
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.bt_engine import EngineConfig, simulate
from src.rwa_strategies import (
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


def _synth_panel(n: int = 420, seed: int = 7) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    start_ms = 1_650_000_000_000
    step_ms = 86_400_000
    out: dict[str, pd.DataFrame] = {}
    drifts = {"SPYUSDT": 0.0004, "QQQUSDT": 0.0006, "NVDAUSDT": 0.0010, "XAUUSDT": 0.0003, "INTCUSDT": -0.0004}
    for sym, mu in drifts.items():
        rets = rng.normal(mu, 0.015, size=n)
        close = 100.0 * np.cumprod(1.0 + rets)
        open_ = np.r_[close[0], close[:-1]]
        high = np.maximum(open_, close) * 1.008
        low = np.minimum(open_, close) * 0.992
        ts = start_ms + np.arange(n) * step_ms
        out[sym] = pd.DataFrame({
            "open_time_ms": ts,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": rng.uniform(1e6, 5e6, size=n),
            "close_time_ms": ts + step_ms - 1,
        })
    return out


def test_pullback_rsi2_no_lookahead():
    data = _synth_panel(320, seed=11)
    df = data["NVDAUSDT"]
    p = PullbackParams(rsi_entry=25.0)
    full_e, _ = pullback_signals(df, p)
    cut = 260
    sub_e, _ = pullback_signals(df.iloc[:cut].reset_index(drop=True), p)
    assert [(e.i, round(e.stop, 6)) for e in full_e if e.i < cut] == [(e.i, round(e.stop, 6)) for e in sub_e]
    # 跑一遍撮合确保正常闭合
    _, aux = pullback_signals(df, p)
    ec = EngineConfig(sizing="risk", risk_pct=0.01, max_leverage=1.0)
    tr = simulate(df, full_e, ec, symbol="NVDAUSDT", interval="1d", bar_hours=24.0, exit_fn=make_pullback_exit_fn(aux))
    assert isinstance(tr, list)


def test_dual_momentum_no_lookahead_and_bear_cash():
    data = _synth_panel(300, seed=21)
    close_df, _ = align_close_panel(data)
    p = DualMomParams(top_k=3, rebalance_days=5)
    w_full = dual_momentum_weights(close_df, p)
    cut = 230
    w_sub = dual_momentum_weights(close_df.iloc[:cut], p)
    assert np.allclose(w_full.iloc[:cut].to_numpy(), w_sub.to_numpy(), atol=1e-12)

    # 全体单边熊市：绝对动量门控应使尾部权重归零（空仓避险）
    bear = {s: df.copy() for s, df in data.items()}
    for s in bear:
        bear[s]["close"] = np.linspace(200.0, 60.0, len(bear[s]))
    bear_close, _ = align_close_panel(bear)
    w_bear = dual_momentum_weights(bear_close, p)
    assert float(w_bear.iloc[-1].sum()) == 0.0


def test_ai_multifactor_no_lookahead():
    data = _synth_panel(420, seed=33)
    close_df, _ = align_close_panel(data)
    p = AIMultiFactorParams(top_k=3, rebalance_days=5, train_window=120, horizon=5)
    w_full, sc_full = ai_multifactor_weights(close_df, p)
    cut = 360
    w_sub, sc_sub = ai_multifactor_weights(close_df.iloc[:cut], p)
    assert np.allclose(w_full.iloc[:cut].to_numpy(), w_sub.to_numpy(), atol=1e-10)
    mask = np.isfinite(sc_sub.to_numpy())
    assert np.allclose(sc_full.iloc[:cut].to_numpy()[mask], sc_sub.to_numpy()[mask], atol=1e-10)


def test_portfolio_costs_and_live_eval():
    data = _synth_panel(420, seed=42)
    close_df, _ = align_close_panel(data)
    w = dual_momentum_weights(close_df, DualMomParams())
    r_free = simulate_portfolio(close_df, w, taker=0.0, slippage=0.0, funding_daily=0.0)
    r_cost = simulate_portfolio(close_df, w, taker=0.0005, slippage=0.0005, funding_daily=0.0003)
    assert r_cost["all"]["total_ret"] < r_free["all"]["total_ret"]
    live = evaluate_rwa_live(data)
    assert live["ok"] is True
    assert len(live["items"]) == len(data)
    for it in live["items"]:
        assert "pb_signal" in it and "weight_ensemble" in it


def test_universe_counts_and_plan_rwa_rsi2():
    import yaml
    from src.paper_sim import plan_rwa_rsi2

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert len(cfg["universe"]["crypto"]) == 15
    assert len(cfg["universe"]["tradfi"]) == 30
    assert cfg["universe_filters"]["top_n_crypto"] == 15
    assert cfg["universe_filters"]["top_n_tradfi"] == 30
    assert cfg["paper"]["rwa_rsi2_enabled"] is True

    # 构造一根触发 RSI-2 顺势回调的 tradfi 1d 图表（长期上涨后最后 2 天急跌，仍站上 MA160）
    t0 = 1_700_000_000
    closes = list(np.linspace(100.0, 200.0, 178)) + [190.0, 180.0]
    candles = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i > 0 else c
        candles.append({
            "time": t0 + i * 86400,
            "open": float(o),
            "high": float(max(o, c) * 1.005),
            "low": float(min(o, c) * 0.995),
            "close": float(c),
            "volume": 1000.0,
        })

    class _DummyLedger:
        positions: dict = {}
        filled_keys: set = set()
        initial_cash = 10000.0
        order_margin_usdt = 500.0
        leverage = 3.0
        cfg = {"paper": {}}
        def open_entry_notional(self): return 0.0
        def _pos_side(self, p): return p.get("side", "long")

    ledger = _DummyLedger()
    chart = {"symbol": "NVDAUSDT", "market": "futures_um", "category": "tradfi", "interval": "1d", "candles": candles}
    decs = plan_rwa_rsi2(ledger, {"k": chart}, "2026-12-11 20:00")
    assert len(decs) == 1 and decs[0].op == "open_long"
    assert decs[0].sig.extras["entry_source"] == "rwa_rsi2"
    assert decs[0].sig.extras["rwa_stop_price"] < 180.0

    # 模拟已持有该仓位，下一天反弹站上 MA5 -> 触发止盈平仓
    ledger.positions = {
        "NVDAUSDT|futures_um": {
            "side": "long",
            "entry_source": "rwa_rsi2",
            "rwa_stop_price": decs[0].sig.extras["rwa_stop_price"],
            "rwa_entry_bar_ts": candles[-1]["time"],
        }
    }
    candles.append({"time": candles[-1]["time"] + 86400, "open": 182.0, "high": 205.0, "low": 181.0, "close": 202.0, "volume": 1000.0})
    decs2 = plan_rwa_rsi2(ledger, {"k": chart}, "2026-12-12 20:00")
    assert len(decs2) == 1 and decs2[0].op == "close_long"
    assert "站上MA5止盈" in decs2[0].note


def main() -> int:
    tests = [
        test_pullback_rsi2_no_lookahead,
        test_dual_momentum_no_lookahead_and_bear_cash,
        test_ai_multifactor_no_lookahead,
        test_portfolio_costs_and_live_eval,
        test_universe_counts_and_plan_rwa_rsi2,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"{len(tests)} passed, 0 failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
