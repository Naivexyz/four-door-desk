# -*- coding: utf-8 -*-
"""Point logon autostart at a single silent pythonw launcher. No Startup .cmd/.vbs."""
from __future__ import annotations

import os
import time
import winreg
from pathlib import Path

ROOT = Path(r"D:\channel-signal")
PYW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
if not PYW.is_file():
    PYW = ROOT / ".venv" / "Scripts" / "python.exe"
SPAWN = ROOT / "scripts" / "start_desk_watchdog_detached.py"
RUN_VALUE = "GrokBotTradingDeskWatchdog"


def main() -> int:
    startup = Path(os.environ["APPDATA"]) / r"Microsoft\Windows\Start Menu\Programs\Startup"
    startup.mkdir(parents=True, exist_ok=True)
    # Remove duplicate Startup launchers (were causing double spawn + CMD flashes).
    for name in (
        "GrokBotTradingDeskWatchdog.cmd",
        "GrokBotTradingDeskWatchdog.vbs",
        "GrokBotTradingDeskWatchdog.bat",
        "GrokBotTradingDeskWatchdog.lnk",
    ):
        p = startup / name
        if p.exists():
            p.unlink()
            print("REMOVED", p)

    cmd = f'"{PYW}" "{SPAWN}"'
    key = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\CurrentVersion\Run",
        0,
        winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE,
    )
    winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, cmd)
    val, _ = winreg.QueryValueEx(key, RUN_VALUE)
    winreg.CloseKey(key)
    print("HKCU_RUN", val)
    print("DONE", time.strftime("%Y-%m-%d %H:%M:%S"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
