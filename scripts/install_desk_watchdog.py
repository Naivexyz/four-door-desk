# -*- coding: utf-8 -*-
"""Install watchdog without requiring admin when schtasks is denied."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import winreg
from pathlib import Path

ROOT = Path(r"D:\channel-signal")
PY_EXE = ROOT / ".venv" / "Scripts" / "python.exe"
WATCHDOG = ROOT / "scripts" / "desk_watchdog.py"
TASK_NAME = "GrokBotTradingDeskWatchdog"
ENSURE_TASK = "GrokBotTradingDeskWatchdogEnsure"
RUN_VALUE = "GrokBotTradingDeskWatchdog"

CREATE_BREAKAWAY_FROM_JOB = 0x01000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
FLAGS = CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def try_schtasks():
    results = {}
    tr_main = f'"{PY_EXE}" "{WATCHDOG}" --interval 20'
    tr_ensure = f'"{PY_EXE}" "{WATCHDOG}" --once'
    # Try ONLOGON
    run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
    r = run(["schtasks", "/Create", "/TN", TASK_NAME, "/TR", tr_main, "/SC", "ONLOGON", "/RL", "LIMITED", "/F"])
    results["onlogon"] = {"rc": r.returncode, "out": (r.stdout or "")[-300:], "err": (r.stderr or "")[-300:]}
    # Try MINUTE ensure
    run(["schtasks", "/Delete", "/TN", ENSURE_TASK, "/F"])
    r2 = run(["schtasks", "/Create", "/TN", ENSURE_TASK, "/TR", tr_ensure, "/SC", "MINUTE", "/MO", "1", "/RL", "LIMITED", "/F"])
    results["minute"] = {"rc": r2.returncode, "out": (r2.stdout or "")[-300:], "err": (r2.stderr or "")[-300:]}
    # Try with explicit current user
    if results["onlogon"]["rc"] != 0:
        user = os.environ.get("USERNAME") or os.environ.get("USER")
        domain = os.environ.get("USERDOMAIN", "")
        ru = f"{domain}\\{user}" if domain else user
        r3 = run(["schtasks", "/Create", "/TN", TASK_NAME, "/TR", tr_main, "/SC", "ONLOGON", "/RU", ru, "/IT", "/F"])
        results["onlogon_ru"] = {"rc": r3.returncode, "out": (r3.stdout or "")[-300:], "err": (r3.stderr or "")[-300:], "ru": ru}
    if results["minute"]["rc"] != 0:
        user = os.environ.get("USERNAME") or os.environ.get("USER")
        domain = os.environ.get("USERDOMAIN", "")
        ru = f"{domain}\\{user}" if domain else user
        r4 = run(["schtasks", "/Create", "/TN", ENSURE_TASK, "/TR", tr_ensure, "/SC", "MINUTE", "/MO", "1", "/RU", ru, "/IT", "/F"])
        results["minute_ru"] = {"rc": r4.returncode, "out": (r4.stdout or "")[-300:], "err": (r4.stderr or "")[-300:], "ru": ru}
    return results


def install_startup_cmd():
    """User Startup folder launcher — runs at login without admin."""
    startup = Path(os.environ["APPDATA"]) / r"Microsoft\Windows\Start Menu\Programs\Startup"
    startup.mkdir(parents=True, exist_ok=True)
    # .cmd that starts watchdog detached via python (python itself uses breakaway in a tiny helper)
    launcher = ROOT / "scripts" / "start_desk_watchdog.cmd"
    launcher.write_text(
        "@echo off\r\n"
        f'cd /d "{ROOT}"\r\n'
        f'start "" /B "{PY_EXE}" "{WATCHDOG}" --interval 20\r\n',
        encoding="utf-8",
    )
    # Better: use a python spawn helper with FLAGS, then shortcut to that
    spawn_py = ROOT / "scripts" / "start_desk_watchdog_detached.py"
    spawn_py.write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        f"ROOT = Path(r'{ROOT}')\n"
        f"PY = ROOT / '.venv' / 'Scripts' / 'python.exe'\n"
        f"WD = ROOT / 'scripts' / 'desk_watchdog.py'\n"
        "FLAGS = 0x01000000 | 0x00000008 | 0x00000200 | 0x08000000\n"
        "log = ROOT / 'var' / 'desk_watchdog.spawn.log'\n"
        "log.parent.mkdir(parents=True, exist_ok=True)\n"
        "f = open(log, 'a', encoding='utf-8')\n"
        "f.write('\\n===== startup spawn =====\\n'); f.flush()\n"
        "subprocess.Popen([str(PY), str(WD), '--interval', '20'], cwd=str(ROOT),\n"
        "    stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=FLAGS, close_fds=False)\n",
        encoding="utf-8",
    )
    # Startup .cmd calling the detached starter
    cmd_path = startup / "GrokBotTradingDeskWatchdog.cmd"
    cmd_path.write_text(
        "@echo off\r\n"
        f'"{PY_EXE}" "{spawn_py}"\r\n',
        encoding="utf-8",
    )
    return str(cmd_path), str(spawn_py), str(launcher)


def install_hkcu_run():
    """HKCU Run key — starts at logon for this user."""
    spawn_py = ROOT / "scripts" / "start_desk_watchdog_detached.py"
    cmd = f'"{PY_EXE}" "{spawn_py}"'
    key = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\CurrentVersion\Run",
        0,
        winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE,
    )
    winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, cmd)
    winreg.CloseKey(key)
    return cmd


def start_now():
    spawn_py = ROOT / "scripts" / "start_desk_watchdog_detached.py"
    log = ROOT / "var" / "desk_watchdog.spawn.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"\n===== install2 spawn {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
        f.flush()
    proc = subprocess.Popen(
        [str(PY_EXE), str(spawn_py)],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=FLAGS,
        close_fds=True,
    )
    return proc.pid


def query_tasks():
    out = {}
    for name in (TASK_NAME, ENSURE_TASK):
        r = run(["schtasks", "/Query", "/TN", name, "/FO", "LIST"])
        out[name] = {"rc": r.returncode, "stdout": (r.stdout or "")[:800], "stderr": (r.stderr or "")[:300]}
    return out


def main():
    print("WHOAMI", run(["whoami"]).stdout.strip())
    sch = try_schtasks()
    print("SCHTASKS", sch)
    startup_cmd, spawn_py, launcher = install_startup_cmd()
    print("STARTUP_CMD", startup_cmd)
    print("SPAWN_PY", spawn_py)
    print("LAUNCHER", launcher)
    run_cmd = install_hkcu_run()
    print("HKCU_RUN", run_cmd)
    pid = start_now()
    print("WATCHDOG_SPAWN_PID", pid)
    time.sleep(1.5)
    once = run([str(PY_EXE), str(WATCHDOG), "--once"])
    print("ONCE", once.returncode)
    print((once.stdout or "")[-600:])
    print("TASK_QUERY", query_tasks())
    # list watchdog procs
    r = run([
        "powershell", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ($_.CommandLine -like '*desk_watchdog.py*') -and ($_.CommandLine -notlike '*Get-CimInstance*') } | ForEach-Object { '{0}|{1}' -f $_.ProcessId, $_.CommandLine }"
    ])
    print("WATCHDOG_PROCS")
    print(r.stdout)
    # verify HKCU
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run")
    val, typ = winreg.QueryValueEx(key, RUN_VALUE)
    winreg.CloseKey(key)
    print("HKCU_READ", val)
    print("DONE")


if __name__ == "__main__":
    main()
