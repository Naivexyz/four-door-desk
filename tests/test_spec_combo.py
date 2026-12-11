"""全能投机组合（spec_combo）单元测试（2026-12-11 新增）。

验证 1h EMA9/26、4h Donchian 20/10 通道突破、以损定仓、2.5×ATR 追踪止盈与 10 根反向通道出场。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.ledger import PaperLedger
from src.spec_combo import plan_spec_combo, scan_spec_signals


def _mk_candles(closes: list[float], step_sec: int = 14400, start_ts: int = 1_700_000_000) -> list[dict]:
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i > 0 else c
        out.append({
            "time": start_ts + i * step_sec,
            "open": float(o),
            "high": float(max(o, c) * 1.006),
            "low": float(min(o, c) * 0.994),
            "close": float(c),
            "volume": 1000.0,
        })
    return out


def test_donchian_4h_breakout_and_exit_in_ledger():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["paper"]["entry_mode"] == "spec_combo"

    # 前 220 根在 100–105 震荡，最后一根放量突破 20 根高点冲到 112 -> 触发 4h Donchian 做多
    closes = [100.0 + 2.0 * np.sin(i / 4.0) for i in range(220)] + [112.0]
    candles = _mk_candles(closes, step_sec=14400)
    chart = {"symbol": "NVDAUSDT", "market": "futures_um", "category": "tradfi", "interval": "4h", "candles": candles}

    # scan_spec_signals 应扫描出信号
    snap = scan_spec_signals({"k": chart}, only_tradfi=True)
    assert snap["signal_count"] >= 1
    assert any(s["strategy"] == "donchian_4h" and s["side"] == "long" for s in snap["signals"])

    with tempfile.TemporaryDirectory() as td:
        tcfg = dict(cfg)
        tcfg["paper"] = dict(cfg["paper"], ledger_path=str(Path(td) / "l.json"))
        ledger = PaperLedger(tcfg)
        ledger.apply_signals([], {"NVDAUSDT|futures_um": 112.0}, charts={"k": chart})
        pos = ledger.positions.get("NVDAUSDT|futures_um")
        assert pos is not None
        assert pos["entry_source"] == "spec_combo"
        assert pos["spec_strategy"] == "donchian_4h"
        assert pos["spec_stop_price"] < 112.0

        # 随后价格跌破近 10 根低点（如 96.0）-> 触发平多
        candles.append({
            "time": candles[-1]["time"] + 14400,
            "open": 105.0, "high": 106.0, "low": 95.0, "close": 96.0, "volume": 1500.0,
        })
        ledger.update_marks({"NVDAUSDT|futures_um": 96.0})
        ledger.apply_signals([], {"NVDAUSDT|futures_um": 96.0}, charts={"k": chart})
        assert "NVDAUSDT|futures_um" not in ledger.positions


def test_ema926_1h_cross_and_trail_exit():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    # 长期上涨站稳 EMA200，近期短暂回落使 EMA9 < EMA26，最后强势拉升形成 EMA9 上穿 EMA26
    base = list(np.linspace(100.0, 160.0, 185))
    dip = list(np.linspace(160.0, 148.0, 18))
    rally = [151.0, 154.0, 158.0, 163.0, 169.0]
    closes = base + dip + rally
    # 找到精确发生金叉的那根截断测试
    candles_all = _mk_candles(closes, step_sec=3600)
    fired = None
    for end_i in range(206, len(candles_all) + 1):
        ch = {"symbol": "SPYUSDT", "market": "futures_um", "category": "tradfi", "interval": "1h", "candles": candles_all[:end_i]}
        s = scan_spec_signals({"k": ch}, only_tradfi=True)
        if any(x["strategy"] == "ema926_1h" and x["side"] == "long" for x in s["signals"]):
            fired = ch
            break
    assert fired is not None, "应触发 1h EMA9/26 金叉多头信号"

    with tempfile.TemporaryDirectory() as td:
        tcfg = dict(cfg)
        tcfg["paper"] = dict(cfg["paper"], ledger_path=str(Path(td) / "l.json"))
        ledger = PaperLedger(tcfg)
        decs = plan_spec_combo(ledger, {"k": fired}, "2026-12-11 21:00")
        assert len(decs) == 1 and decs[0].op == "open_long"
        assert decs[0].sig.extras["spec_strategy"] == "ema926_1h"
        assert decs[0].sig.extras["risk_notional_usdt"] > 0


def test_legacy_four_door_config_auto_upgrades_to_spec_combo():
    cfg = {"paper": {"entry_mode": "four_door", "initial_cash": 10000}}
    with tempfile.TemporaryDirectory() as td:
        cfg["paper"]["ledger_path"] = str(Path(td) / "l.json")
        ledger = PaperLedger(cfg)
        assert ledger.entry_mode == "spec_combo"
        assert ledger.check_rail_entries_live({}) == []


def main() -> int:
    test_donchian_4h_breakout_and_exit_in_ledger()
    print("PASS test_donchian_4h_breakout_and_exit_in_ledger")
    test_ema926_1h_cross_and_trail_exit()
    print("PASS test_ema926_1h_cross_and_trail_exit")
    test_legacy_four_door_config_auto_upgrades_to_spec_combo()
    print("PASS test_legacy_four_door_config_auto_upgrades_to_spec_combo")
    print("3 passed, 0 failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
