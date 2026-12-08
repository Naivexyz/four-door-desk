# -*- coding: utf-8 -*-
"""Backup ensure loop: if the long-running watchdog dies, respawn it silently.

Holds Local\\GrokBotTradingDeskEnsureLoop.v1 for this process lifetime so only
one ensure loop can run. Uses OpenMutex to check the watchdog (does not create
a throwaway mutex that races the real watchdog).
"""
from __future__ import annotations

import ctypes
import subprocess
import time
from pathlib import Path

ROOT = Path(r"D:\channel-signal")
PY = ROOT / ".venv" / "Scripts" / "pythonw.exe"
if not PY.is_file():
    PY = ROOT / ".venv" / "Scripts" / "python.exe"
WD = ROOT / "scripts" / "desk_watchdog.py"
SPAWN = ROOT / "scripts" / "start_desk_watchdog_detached.py"
LOG = ROOT / "var" / "desk_watchdog_ensure.log"
WATCHDOG_MUTEX = "Local\\GrokBotTradingDeskWatchdog.v1"
ENSURE_MUTEX = "Local\\GrokBotTradingDeskEnsureLoop.v1"
INTERVAL = 30

CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
FLAGS = CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _hidden_startupinfo() -> subprocess.STARTUPINFO:
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si


def acquire_ensure_mutex():
    """Return handle if we own the single ensure-loop lock; else None."""
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = k32.CreateMutexW(None, False, ENSURE_MUTEX)
    if not handle:
        return None
    if k32.GetLastError() == 183:
        k32.CloseHandle(handle)
        return None
    return handle


def watchdog_alive() -> bool:
    """True if another process already owns the watchdog mutex."""
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    # OpenMutexW: SYNCHRONIZE = 0x00100000
    handle = k32.OpenMutexW(0x00100000, False, WATCHDOG_MUTEX)
    if handle:
        k32.CloseHandle(handle)
        return True
    return False


def main() -> int:
    handle = acquire_ensure_mutex()
    if handle is None:
        log("another ensure_loop already running; exiting")
        return 0
    log(f"ensure_loop start interval={INTERVAL}s")
    try:
        while True:
            try:
                subprocess.run(
                    [str(PY), str(WD), "--once"],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    startupinfo=_hidden_startupinfo(),
                    creationflags=FLAGS,
                )
                if not watchdog_alive():
                    log("watchdog mutex free; respawning long-running watchdog")
                    subprocess.Popen(
                        [str(PY), str(SPAWN)],
                        cwd=str(ROOT),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        startupinfo=_hidden_startupinfo(),
                        creationflags=FLAGS,
                        close_fds=True,
                    )
            except Exception as e:
                log(f"ensure_loop error: {e}")
            time.sleep(INTERVAL)
    finally:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
