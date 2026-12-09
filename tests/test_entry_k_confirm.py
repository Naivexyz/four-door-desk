"""入场K确认与短线层停用测试（2026-12-09 新增）。

背景：2026-12-09 纸面账本显示 5m 为最大亏损周期（113 笔 -500.89 USDT）、
1m 上的 40 笔平仓 0 胜；且不少入场记录写着“信号K·待确认”——确认 K 还没
走完就开了仓。本文件验证两项修复：
  1. 1m/5m 不再产生可交易机会（config scalp_intervals 为空 + 机会层降级）；
  2. 入场K须收盘确认（收盘突破信号K极值）才算信号成立，未确认只展示、不开仓；
     形成中的 K 线不参与决策（_closed_candles 已剔除）。

用法：python3 tests/test_entry_k_confirm.py
只用本地构造数据与已提交的 K 线缓存，不联网。
"""

from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml

from src.opportunity import _atr, _closed_candles, _entry_k_confirm, door_signal, evaluate_chart

ROOT = Path(__file__).resolve().parent.parent


def _bar(t, o, h, l, c):
    return {"time": float(t), "open": float(o), "high": float(h), "low": float(l), "close": float(c)}


def _long_setup(entry):
    """8 根高重叠震荡 K + 信号K（看跌、长下影）+ 入场K。

    entry 为最后一根 K：确认版收盘突破信号K高点；未确认版收盘未破信号K高点。
    """
    bars = []
    t = 0.0
    for (o, c) in [(95, 97), (97, 94), (94, 98), (98, 95), (95, 99), (99, 96), (96, 98), (98, 95)]:
        bars.append(_bar(t, o, 101, 90, c))
        t += 900
    sig = _bar(t, 100, 101, 90, 97)
    t += 900
    bars.append(sig)
    bars.append(_bar(t, *entry))
    return bars


def _confirmed_entry():
    # 看涨、收盘 103 > 信号K高点 101：确认
    return (95, 103.5, 92, 103)


def _unconfirmed_entry():
    # 看涨吞没形态成立，但收盘 100.5 未破信号K高点 101：待确认
    return (95, 101, 92, 100.5)


def test_entry_k_confirm_ok():
    bars = _long_setup(_confirmed_entry())
    ek = _entry_k_confirm(bars, "long")
    assert ek is not None and ek.get("ok") is True
    assert "入场K有效" in ek["text"]


def test_entry_k_confirm_pending():
    bars = _long_setup(_unconfirmed_entry())
    ek = _entry_k_confirm(bars, "long")
    assert ek is not None and ek.get("ok") is False
    assert "信号K·待确认" in ek["text"]


def test_door_signal_blocks_unconfirmed_entry_k():
    atr_ok = _atr(_long_setup(_confirmed_entry()))
    found_ok = door_signal(_long_setup(_confirmed_entry()), "long", True, chart=None, atr=atr_ok)
    assert found_ok["found"] is True
    bars_bad = _long_setup(_unconfirmed_entry())
    found_bad = door_signal(bars_bad, "long", True, chart=None, atr=_atr(bars_bad))
    assert found_bad["found"] is False
    assert "入场K未确认" in found_bad["detail"]
    assert "信号K·待确认" in found_bad["detail"]


def _trend_chart(interval="15m"):
    """40 根已收盘 K 的合成图：30 根震荡 + 信号K + 入场K（确认版）。"""
    bars = []
    t = 1700000000.0
    for i in range(30):
        o, c = (95 + (i % 3), 97 - (i % 2))
        bars.append(_bar(t, o, 101, 90, c))
        t += 900
    for (o, c) in [(95, 97), (97, 94), (94, 98), (98, 95), (95, 99), (99, 96), (96, 98), (98, 95)]:
        bars.append(_bar(t, o, 101, 90, c))
        t += 900
    bars.append(_bar(t, 100, 101, 90, 97))
    t += 900
    bars.append(_bar(t, 95, 103.5, 92, 103))
    candles = [{k: v for k, v in b.items()} for b in bars]
    return {
        "symbol": "BTCUSDT",
        "market": "futures_um",
        "interval": interval,
        "candles": candles,
    }


def test_forming_candle_ignored():
    chart = _trend_chart("15m")
    row_closed = evaluate_chart(chart, "intraday")
    assert row_closed is not None
    bar_time_closed = row_closed["bar_time"]
    # 追加一根正在形成中的 K（本 15m 周期内，未收盘）：不得改变决策
    now = time.time()
    step = 900
    forming_open = now - (now % step)
    forming = {"time": forming_open, "open": 103.0, "high": 109.0, "low": 102.0, "close": 108.5}
    chart2 = dict(chart)
    chart2["candles"] = list(chart["candles"]) + [forming]
    assert _closed_candles(chart2)[-1]["time"] == chart["candles"][-1]["time"]
    row_forming = evaluate_chart(chart2, "intraday")
    assert row_forming is not None
    assert row_forming["bar_time"] == bar_time_closed


def test_scalp_intervals_disabled():
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    assert list((cfg.get("scan") or {}).get("scalp_intervals") or []) == []


def test_scan_jobs_have_no_scalp_intervals():
    from src.universe import load_universe, scan_jobs

    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    instruments = load_universe(cfg)
    intervals = list(cfg.get("intervals", ["15m", "1h", "4h", "1d"]))
    jobs = list(scan_jobs(instruments, intervals))
    assert jobs, "主周期扫描任务为空"
    assert all(job[2] not in ("1m", "5m") for job in jobs)
    scalp = list((cfg.get("scan") or {}).get("scalp_intervals") or [])
    assert not [job for job in scan_jobs(instruments, scalp)]


TESTS = [
    ("entry_k_confirm_ok", test_entry_k_confirm_ok),
    ("entry_k_confirm_pending", test_entry_k_confirm_pending),
    ("door_signal_blocks_unconfirmed_entry_k", test_door_signal_blocks_unconfirmed_entry_k),
    ("forming_candle_ignored", test_forming_candle_ignored),
    ("scalp_intervals_disabled", test_scalp_intervals_disabled),
    ("scan_jobs_have_no_scalp_intervals", test_scan_jobs_have_no_scalp_intervals),
]


def main() -> int:
    passed = failed = 0
    for name, fn in TESTS:
        try:
            fn()
        except Exception:
            failed += 1
            print(f"FAILED: {name}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"passed: {name}")
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
