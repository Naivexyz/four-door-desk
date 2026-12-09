"""四道门优化冒烟测试（2026-12-09 新增）。

用法：python3 tests/test_paper_sim_smoke.py
输出：12 passed, 0 failed（任一失败即非 0 退出）。
只用本地构造数据，不联网、不碰真实账本（ledger 用 tmp_path）。
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

from src import paper_sim
from src.ledger import PaperLedger
from src.opportunity import ATR_MULTS_DEFAULT, _atr_mults, set_atr_mults
from src.paper_sim import (
    _fd_backup_exit,
    _fd_position_caps,
    _fd_trend_end,
    _stop_distance,
    _stop_level,
    sim_snapshot_fields,
)
from src.rules import Signal
from src.strategies import _confluence_from_events


def _cfg(**paper_overrides):
    paper = {
        "auto_fill": True,
        "entry_mode": "four_door",
        "order_margin_usdt": 500,
        "leverage": 3,
        "initial_cash": 10000,
        "currency": "USDT",
        "ledger_path": "var/paper_ledger.json",
    }
    paper.update(paper_overrides)
    return {
        "timezone": "Asia/Shanghai",
        "paper": paper,
        "autotrade": {"max_notional_usdt": 50, "leverage": 3},
        "buy": {"near_rail_atr": 0.4},
    }


class _StubLedger:
    def __init__(self, cfg, positions=None):
        self.cfg = cfg
        paper = cfg.get("paper") or {}
        self.order_margin_usdt = float(paper.get("order_margin_usdt", 500))
        self.leverage = float(paper.get("leverage", 3))
        self.initial_cash = float(paper.get("initial_cash", 10000))
        self.positions = positions or {}
        self.filled_keys = set()
        self.allow_reverse_short = True

    def is_block_new_long(self, pos_key):
        return False

    def open_entry_notional(self):
        total = 0.0
        for pos in self.positions.values():
            total += abs(float(pos.get("qty", 0)) * float(pos.get("entry_price", 0)))
        return total


class _FakeChannel:
    def __init__(self, kind, lower, upper):
        self.valid = True
        self.kind = kind
        self._lo = lower
        self._hi = upper
        self.end_index = 0
        self.alternates = []

    def lower_at(self, i):
        return self._lo

    def upper_at(self, i):
        return self._hi


def _sig(interval, close, kind="上升", lower=90.0, upper=110.0):
    return Signal(
        action="该买",
        symbol="BTCUSDT",
        market="futures_um",
        interval=interval,
        price=close,
        bar_time="2026-12-09 08:00",
        extras={"close": close, "high": close + 1, "low": close - 1, "atr": 2.0},
        channel=_FakeChannel(kind, lower, upper),
    )


def test_stop_distance():
    assert _stop_distance(1000, 100, 80) == 80.0  # max(50, 80)
    assert _stop_distance(1000, 100, 20) == 50.0  # max(50, 20)
    assert _stop_distance(1000, 100, None) == 50.0  # 无 ATR 回退仅区宽半宽
    assert _stop_distance(1000, 300, 500) == 100.0  # 封顶入场价 10%


def test_stop_level():
    long_pos = {"entry_price": 1000, "side": "long", "entry_width": 100}
    assert _stop_level(long_pos, 100, atr=80) == 920.0
    assert _stop_level(long_pos, 100) == 950.0
    short_pos = {"entry_price": 1000, "side": "short", "entry_width": 100}
    assert _stop_level(short_pos, 100, atr=80) == 1080.0


def test_confluence_ema_cross_votes():
    df = pd.DataFrame({"time": [i * 3600 for i in range(10)]})
    ev = lambda side: [{"time": 32400, "side": side, "reason": "x"}]
    events = {
        "channel_local": ev("long"),
        "ema_cross": ev("long"),
        "macd_cross": ev("long"),  # 对照：不入方向票
        "ema120_daily": [],
    }
    conf = _confluence_from_events(events, df, "1h")
    assert conf["active"] is True and conf["side"] == "long", conf
    assert conf["agree_count"] == 2, conf  # 通道 + EMA 交叉，MACD 不计票
    assert "ema_cross" in conf["direction_voters"]
    assert "ema_cross" not in conf["reference_ids"]
    assert "macd_cross" in conf["reference_ids"]


def test_fd_position_caps_default():
    ledger = _StubLedger(_cfg())
    max_pos, max_notional = _fd_position_caps(ledger)
    assert (max_pos, max_notional) == (20, 30000.0)


def test_fd_position_caps_leverage5():
    cfg5 = _cfg(leverage=5)
    ledger5 = _StubLedger(cfg5)
    max_pos, max_notional = _fd_position_caps(ledger5)
    assert max_pos == 20 and max_notional == 50000.0
    assert ledger5.order_margin_usdt * ledger5.leverage == 2500.0  # 单笔名义 2500U
    ledger3 = _StubLedger(_cfg())  # 改回 3
    assert _fd_position_caps(ledger3) == (20, 30000.0)
    # 显式填更紧的数可覆盖
    cfg_tight = _cfg(leverage=5, max_total_notional_usdt=10000)
    assert _fd_position_caps(_StubLedger(cfg_tight))[1] == 10000.0


def test_plan_four_door_caps():
    rows = []
    for k in range(25):
        rows.append(
            {
                "symbol": f"SYM{k:02d}USDT",
                "market": "futures_um",
                "interval": "1h",
                "bar_time": "2026-12-09 08:00",
                "price": 100.0 + k,
                "direction": "多",
                "status": "可交易机会",
                "why": "test",
                "doors": {"3": {"zones": []}, "4": {"patterns": []}},
                "quality": [],
            }
        )
    orig = paper_sim.collect_four_door_tradeables
    paper_sim.collect_four_door_tradeables = lambda charts: list(rows)
    try:
        ledger = _StubLedger(_cfg())
        decs = paper_sim.plan_four_door(ledger, {}, "2026-12-09 08:00")
        assert len(decs) == 20, f"满杠杆上限 20 仓，只开最好的 20 个，得 {len(decs)}"
        assert len({d.fill_key for d in decs}) == 20
        # 已满 20 仓：再来机会全部拦下，不生成 Decision
        ledger.positions = {f"SYM{k:02d}USDT|futures_um": {"qty": 1, "entry_price": 100.0} for k in range(20)}
        decs2 = paper_sim.plan_four_door(ledger, {}, "2026-12-09 08:00")
        assert decs2 == [], f"已满仓应 0 个 Decision，得 {len(decs2)}"
    finally:
        paper_sim.collect_four_door_tradeables = orig


def test_fd_trend_end_exit_conflict_hold():
    # 4h 跌破下轨 → exit
    verdict, _s, _w = _fd_trend_end("long", "1h", [_sig("4h", 80.0)])
    assert verdict == "exit", verdict
    # 4h 跌破 + 1d 未跌破 → conflict
    verdict, _s, _w = _fd_trend_end("long", "1h", [_sig("4h", 80.0), _sig("1d", 100.0)])
    assert verdict == "conflict", verdict
    # 轨内 → hold
    verdict, _s, _w = _fd_trend_end("long", "1h", [_sig("4h", 100.0)])
    assert verdict == "hold", verdict


def test_fd_backup_exit_trail():
    existing = {"entry_price": 100.0, "entry_atr": 2.0, "fd_trail_extreme": 110.0}
    sig = _sig("1h", 105.0)
    sig.extras = {"close": 105.0, "high": 112.0, "low": 104.0, "atr": 2.0}
    verdict, _s, why = _fd_backup_exit("long", "1h", [sig], existing, "hold",
                                       trailing_atr_mult=2.0, no_channel_bars=3)
    assert verdict == "exit", (verdict, why)  # 极值 112 回撤 2×ATR=4 → 108，收盘 105 跌破
    assert existing["fd_trail_extreme"] == 112.0


def test_fd_backup_exit_unknown():
    existing = {"entry_price": 100.0, "entry_atr": 2.0}
    sig = _sig("1h", 100.0)
    for _ in range(2):
        verdict, _s, _w = _fd_backup_exit("long", "1h", [sig], existing, "unknown",
                                          trailing_atr_mult=2.0, no_channel_bars=3)
        assert verdict == "hold", verdict
    verdict, _s, _w = _fd_backup_exit("long", "1h", [sig], existing, "unknown",
                                      trailing_atr_mult=2.0, no_channel_bars=3)
    assert verdict == "exit", verdict  # 连续 3 根 unknown 平
    # 非 unknown 重置计数
    existing2 = {"entry_price": 100.0, "entry_atr": 2.0, "fd_unknown_bars": 2}
    verdict, _s, _w = _fd_backup_exit("long", "1h", [sig], existing2, "hold",
                                      trailing_atr_mult=2.0, no_channel_bars=3)
    assert verdict == "hold" and existing2["fd_unknown_bars"] == 0


def test_align_with_live_and_snapshot(tmp_path=None):
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg()
        cfg["paper"]["ledger_path"] = str(Path(td) / "ledger.json")
        ledger = PaperLedger(cfg)
        assert ledger.order_margin_usdt == 500.0
        snap = sim_snapshot_fields(ledger)
        assert snap["paper_notional_usdt"] == 1500.0
        assert snap["live_max_notional_usdt"] == 50.0
        assert snap["paper_vs_live"] == "paper_notional 1500U vs live 50U，纸面是实盘的 30.0 倍", snap["paper_vs_live"]
        cfg2 = _cfg(align_with_live=True)
        cfg2["paper"]["ledger_path"] = str(Path(td) / "ledger2.json")
        cfg2["autotrade"] = {"max_notional_usdt": 50, "leverage": 5}
        ledger2 = PaperLedger(cfg2)
        assert ledger2.order_margin_usdt == 10.0  # 50U / 实盘杠杆 5
        cfg3 = _cfg(align_with_live=True)
        cfg3["paper"]["ledger_path"] = str(Path(td) / "ledger3.json")
        cfg3["autotrade"] = {"max_notional_usdt": 50, "leverage": 3}
        ledger3 = PaperLedger(cfg3)
        assert ledger3.order_margin_usdt == 50.0 / 3.0
        snap3 = sim_snapshot_fields(ledger3)
        assert snap3["paper_vs_live"] == "已按实盘对齐：50U = 50U", snap3["paper_vs_live"]


def test_atr_mults_config():
    assert _atr_mults()["fake_break"] == 0.02
    set_atr_mults({"fake_break": 0.03, "unknown_key": 1.0})
    assert _atr_mults()["fake_break"] == 0.03
    assert "unknown_key" not in _atr_mults()
    set_atr_mults(dict(ATR_MULTS_DEFAULT))
    assert _atr_mults() == ATR_MULTS_DEFAULT


def test_ledger_stop_price_and_persistence():
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = str(Path(td) / "ledger.json")
        cfg = _cfg()
        cfg["paper"]["ledger_path"] = path
        ledger = PaperLedger(cfg)
        pos = {"entry_price": 1000.0, "side": "long", "entry_width": 100.0, "entry_atr": 80.0}
        assert ledger._stop_price(pos) == 920.0  # max(50, 80)
        pos_no_atr = {"entry_price": 1000.0, "side": "long", "entry_width": 100.0}
        assert ledger._stop_price(pos_no_atr) == 950.0  # 老仓回退仅区宽半宽
        # entry_atr / fd_trail_extreme 随持仓落盘，重启不丢
        ledger.positions["BTCUSDT|futures_um"] = {
            "symbol": "BTCUSDT", "market": "futures_um", "side": "long",
            "qty": 0.015, "entry_price": 100000.0, "entry_time": "2026-12-09 08:00",
            "entry_interval": "1h", "entry_atr": 800.0, "fd_trail_extreme": 101000.0,
            "fd_unknown_bars": 2, "entry_width": 2000.0,
        }
        ledger.save()
        reloaded = PaperLedger.load(cfg)
        rp = reloaded.positions["BTCUSDT|futures_um"]
        assert rp["entry_atr"] == 800.0 and rp["fd_trail_extreme"] == 101000.0
        assert rp["fd_unknown_bars"] == 2


TESTS = [
    ("stop_distance", test_stop_distance),
    ("stop_level", test_stop_level),
    ("confluence_ema_cross_votes", test_confluence_ema_cross_votes),
    ("fd_position_caps_default", test_fd_position_caps_default),
    ("fd_position_caps_leverage5", test_fd_position_caps_leverage5),
    ("plan_four_door_caps", test_plan_four_door_caps),
    ("fd_trend_end_exit_conflict_hold", test_fd_trend_end_exit_conflict_hold),
    ("fd_backup_exit_trail", test_fd_backup_exit_trail),
    ("fd_backup_exit_unknown", test_fd_backup_exit_unknown),
    ("align_with_live_and_snapshot", test_align_with_live_and_snapshot),
    ("atr_mults_config", test_atr_mults_config),
    ("ledger_stop_price_and_persistence", test_ledger_stop_price_and_persistence),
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
