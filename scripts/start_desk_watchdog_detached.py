# -*- coding: utf-8 -*-
"""Silent login starter: spawn watchdog + one ensure loop with pythonw, no console."""
from __future__ import annotations

import ctypes
import subprocess
from pathlib import Path

ROOT = Path(r"D:\channel-signal")
PY = ROOT / ".venv" / "Scripts" / "pythonw.exe"
if not PY.is_file():
    PY = ROOT / ".venv" / "Scripts" / "python.exe"
WD = ROOT / "scripts" / "desk_watchdog.py"
ENSURE = ROOT / "scripts" / "desk_watchdog_ensure_loop.py"

# CREATE_NO_WINDOW only — do not combine with DETACHED_PROCESS (causes flashes).
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
FLAGS = CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW

STARTER_MU = "Local\\GrokBotTradingDeskStarter.v1"
ENSURE_MU = "Local\\GrokBotTradingDeskEnsureLoop.v1"


def _hidden_startupinfo() -> subprocess.STARTUPINFO:
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si


def main() -> int:
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    # Collapse duplicate login entries (Startup folder + HKCU Run) into one spawn.
    starter = k32.CreateMutexW(None, False, STARTER_MU)
    if starter and k32.GetLastError() == 183:
        k32.CloseHandle(starter)
        return 0

    log = ROOT / "var" / "desk_watchdog.spawn.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    f = open(log, "a", encoding="utf-8")
    f.write("\n===== startup spawn =====\n")
    f.flush()
    subprocess.Popen(
        [str(PY), str(WD), "--interval", "20"],
        cwd=str(ROOT),
        stdout=f,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        startupinfo=_hidden_startupinfo(),
        creationflags=FLAGS,
        close_fds=False,
    )

    # Only spawn ensure if none is holding the ensure mutex yet.
    # CreateMutex here is a probe; the ensure process itself re-acquires and holds it.
    h = k32.CreateMutexW(None, False, ENSURE_MU)
    already = bool(h and k32.GetLastError() == 183)
    if h:
        k32.CloseHandle(h)
    if not already:
        ef = open(ROOT / "var" / "desk_watchdog_ensure.spawn.log", "a", encoding="utf-8")
        ef.write("\n===== ensure spawn =====\n")
        ef.flush()
        subprocess.Popen(
            [str(PY), str(ENSURE)],
            cwd=str(ROOT),
            stdout=ef,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            startupinfo=_hidden_startupinfo(),
            creationflags=FLAGS,
            close_fds=False,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
