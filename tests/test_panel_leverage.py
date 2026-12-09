"""面板改杠杆测试（2026-12-09 新增）。

用法：python3 tests/test_panel_leverage.py
输出：N passed, 0 failed（任一失败即非 0 退出）。
只用本地构造数据与临时 config 副本，不联网、不碰真实账本与真实 config。
覆盖：杠杆夹紧 1–10 倍、写回 config.yaml（手术式替换、保留注释、写前备份）、
杠杆 5X 时派生上限自动变 50000U、public_status 回显杠杆。
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml

from src.paper_sim import _fd_position_caps
from src.secrets_store import clamp_leverage, public_status, save_leverage_config


class _StubLedger:
    def __init__(self, cfg, positions=None):
        self.cfg = cfg
        paper = cfg.get("paper") or {}
        self.order_margin_usdt = float(paper.get("order_margin_usdt", 500))
        self.leverage = float(paper.get("leverage", 3))
        self.initial_cash = float(paper.get("initial_cash", 10000))
        self.positions = positions or {}

    def open_entry_notional(self):
        total = 0.0
        for pos in self.positions.values():
            total += abs(float(pos.get("qty", 0)) * float(pos.get("entry_price", 0)))
        return total


def _cfg(leverage=3):
    return {
        "timezone": "Asia/Shanghai",
        "paper": {
            "order_margin_usdt": 500,
            "leverage": leverage,
            "initial_cash": 10000,
            "currency": "USDT",
            "ledger_path": "var/paper_ledger.json",
        },
        "autotrade": {"max_notional_usdt": 50, "leverage": leverage},
    }


def test_clamp_leverage():
    assert clamp_leverage(3) == 3
    assert clamp_leverage(5) == 5
    assert clamp_leverage(10) == 10
    assert clamp_leverage(1) == 1
    assert clamp_leverage(0) == 1  # 下限夹紧
    assert clamp_leverage(-2) == 1
    assert clamp_leverage(11) == 10  # 上限夹紧
    assert clamp_leverage(99) == 10
    assert clamp_leverage("5") == 5
    assert clamp_leverage(2.6) == 3  # 四舍五入
    assert clamp_leverage(None) == 3  # 非法值回退默认
    assert clamp_leverage("abc") == 3
    assert clamp_leverage(float("nan")) == 3


def test_save_leverage_config_roundtrip():
    root = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "config.yaml"
        shutil.copy(root / "config.yaml", tmp)
        original = tmp.read_text(encoding="utf-8")
        assert "leverage: 3" in original
        result = save_leverage_config(tmp, paper_lev=5, live_lev=10)
        assert result == {"paper_leverage": 5, "autotrade_leverage": 10}
        # 写前备份存在且内容等于原文件
        backups = list(Path(td).glob("config.yaml.bak.*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == original
        # 手术式替换：注释保留，其它内容不动
        new_text = tmp.read_text(encoding="utf-8")
        assert "# 2026-12-09：杠杆改成配置项" in new_text
        assert "max_notional_usdt: 50" in new_text
        data = yaml.safe_load(new_text)
        assert data["paper"]["leverage"] == 5
        assert data["autotrade"]["leverage"] == 10
        # 只改一个时另一个不动
        result2 = save_leverage_config(tmp, paper_lev=3)
        assert result2 == {"paper_leverage": 3}
        data2 = yaml.safe_load(tmp.read_text(encoding="utf-8"))
        assert data2["paper"]["leverage"] == 3
        assert data2["autotrade"]["leverage"] == 10
        # 超限输入写前夹紧
        result3 = save_leverage_config(tmp, paper_lev=99, live_lev=0)
        assert result3 == {"paper_leverage": 10, "autotrade_leverage": 1}
        data3 = yaml.safe_load(tmp.read_text(encoding="utf-8"))
        assert data3["paper"]["leverage"] == 10
        assert data3["autotrade"]["leverage"] == 1


def test_derived_caps_follow_leverage():
    # 3X：20 仓 / 30000U；5X：名义上限自动变 50000U；10X：100000U
    for lev, expected in ((3, 30000.0), (5, 50000.0), (10, 100000.0)):
        ledger = _StubLedger(_cfg(leverage=lev))
        max_pos, max_notional = _fd_position_caps(ledger)
        assert max_pos == 20, (lev, max_pos)
        assert max_notional == expected, (lev, max_notional)


def test_public_status_echoes_leverage():
    st = public_status(_cfg(leverage=5))
    assert st["paper_leverage"] == 5
    assert st["autotrade_leverage"] == 5
    st3 = public_status(_cfg(leverage=3))
    assert st3["paper_leverage"] == 3
    assert st3["autotrade_leverage"] == 3


TESTS = [
    test_clamp_leverage,
    test_save_leverage_config_roundtrip,
    test_derived_caps_follow_leverage,
    test_public_status_echoes_leverage,
]


def main() -> int:
    passed = 0
    failures = []
    for fn in TESTS:
        try:
            fn()
            passed += 1
        except Exception:
            failures.append(fn.__name__)
            traceback.print_exc()
    print(f"{passed} passed, {len(failures)} failed")
    if failures:
        print("FAILED:", ", ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
