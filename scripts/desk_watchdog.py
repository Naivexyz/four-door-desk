# -*- coding: utf-8 -*-
"""Keep Grok Bot Trading Desk (src.server) alive on this machine.

Independent of interactive shells: loop forever, open 8765 if missing,
never use --replace, never kill a healthy listener.
Silent: pythonw + CREATE_NO_WINDOW only (never DETACHED_PROCESS together).
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(r"D:\channel-signal")
PY_EXE = ROOT / ".venv" / "Scripts" / "python.exe"


def _pythonw() -> Path:
    w = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    return w if w.is_file() else PY_EXE


PYW_EXE = _pythonw()
HOST = "127.0.0.1"
PORT = 8765
INTERVAL_S = 20
START_GRACE_S = 8.0
MUTEX_NAME = "Local\\GrokBotTradingDeskWatchdog.v1"

# CREATE_NO_WINDOW and DETACHED_PROCESS are mutually exclusive on Windows.
# Using both made consoles flash. Prefer CREATE_NO_WINDOW for silence.
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
FLAGS = CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW

LOG_DIR = ROOT / "var"
LOG_PATH = LOG_DIR / "desk_watchdog.log"
STATE_PATH = LOG_DIR / "desk_watchdog.state.json"


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    line = f"[{now()}] {msg}"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def write_state(data: dict) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        payload = dict(data)
        payload["updated_at"] = now()
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def port_open(timeout: float = 0.6) -> bool:
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((HOST, PORT)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def http_ok(path: str = "/", timeout: float = 2.5) -> bool:
    try:
        import urllib.request

        req = urllib.request.Request(
            f"http://{HOST}:{PORT}{path}",
            headers={"Cache-Control": "no-store"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def _hidden_startupinfo() -> subprocess.STARTUPINFO:
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


def list_server_procs() -> list[dict]:
    """Return processes whose command line contains -m src.server for this project.

    Avoids a visible console: CREATE_NO_WINDOW + SW_HIDE. Do not call on the
    healthy path every tick — only when 8765 is down.
    """
    ps = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine -and "
        "($_.CommandLine -like '* -m src.server*') -and "
        "($_.CommandLine -notlike '*Get-CimInstance*') -and "
        "($_.CommandLine -notlike '*desk_watchdog*') } | "
        "ForEach-Object { '{0}|{1}|{2}' -f $_.ProcessId, $_.ParentProcessId, $_.CommandLine }"
    )
    try:
        r = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                ps,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            startupinfo=_hidden_startupinfo(),
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as e:
        log(f"list_server_procs error: {e}")
        return []
    rows = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        parts = line.split("|", 2)
        if len(parts) < 3:
            continue
        pid_s, ppid_s, cmd = parts
        if not pid_s.isdigit():
            continue
        cmd_l = cmd.lower()
        ours = ("channel-signal" in cmd_l) or ("src.server" in cmd_l)
        if not ours:
            continue
        rows.append(
            {
                "pid": int(pid_s),
                "ppid": int(ppid_s) if ppid_s.isdigit() else None,
                "cmd": cmd,
            }
        )
    return rows


def acquire_mutex() -> object | None:
    """Single-instance lock. Returns handle, or None if another watchdog owns it."""
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None
    err = kernel32.GetLastError()
    if err == 183:
        kernel32.CloseHandle(handle)
        return None
    return handle


def start_server() -> int | None:
    if not PY_EXE.is_file() and not PYW_EXE.is_file():
        log(f"python missing: {PY_EXE}")
        return None
    if not (ROOT / "src" / "server.py").is_file():
        log(f"server.py missing under {ROOT}")
        return None
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    spawn_mu = kernel32.CreateMutexW(None, False, "Local\\GrokBotTradingDeskSpawn.v1")
    waited = kernel32.WaitForSingleObject(spawn_mu, 8000) if spawn_mu else 0
    if waited == 258:
        log("spawn mutex busy; skip start")
        if spawn_mu:
            kernel32.CloseHandle(spawn_mu)
        return None
    try:
        if port_open():
            log("port opened while waiting for spawn mutex; skip start")
            return None
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        out_path = LOG_DIR / "desk_server-out.log"
        err_path = LOG_DIR / "desk_server-err.log"
        outf = open(out_path, "a", encoding="utf-8", errors="replace")
        errf = open(err_path, "a", encoding="utf-8", errors="replace")
        try:
            outf.write(f"\n===== watchdog spawn {now()} =====\n")
            outf.flush()
            errf.write(f"\n===== watchdog spawn {now()} =====\n")
            errf.flush()
            proc = subprocess.Popen(
                [str(PYW_EXE), "-m", "src.server", "--no-browser"],
                cwd=str(ROOT),
                stdout=outf,
                stderr=errf,
                stdin=subprocess.DEVNULL,
                startupinfo=_hidden_startupinfo(),
                creationflags=FLAGS,
                close_fds=False,
            )
            log(f"spawned src.server pid={proc.pid} cmd={PYW_EXE} -m src.server --no-browser")
            t0 = time.time()
            while time.time() - t0 < START_GRACE_S:
                if port_open():
                    break
                time.sleep(0.2)
            return proc.pid
        except Exception as e:
            log(f"spawn failed: {e}")
            return None
        finally:
            try:
                outf.close()
            except Exception:
                pass
            try:
                errf.close()
            except Exception:
                pass
    finally:
        if spawn_mu:
            kernel32.ReleaseMutex(spawn_mu)
            kernel32.CloseHandle(spawn_mu)


def wait_until_up(timeout_s: float = START_GRACE_S) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if port_open() and http_ok("/"):
            return True
        time.sleep(0.25)
    return port_open()


def ensure_once(force_log: bool = False) -> dict:
    listening = port_open()
    status = {
        "listening": listening,
        "http_ok": False,
        "procs": [],
        "action": "noop",
    }
    if listening:
        # Healthy path: do NOT spawn PowerShell every tick (was flashing CMD).
        status["http_ok"] = http_ok("/")
        status["action"] = "ok"
        if force_log:
            log(f"ok listening={listening} http={status['http_ok']}")
        write_state(status)
        return status

    procs = list_server_procs()
    status["procs"] = procs

    if procs:
        log(
            f"src.server present but 8765 closed; waiting up to {START_GRACE_S:.0f}s "
            f"pids={[p['pid'] for p in procs]}"
        )
        if wait_until_up(START_GRACE_S):
            status["listening"] = True
            status["http_ok"] = http_ok("/")
            status["action"] = "became_ready"
            status["procs"] = list_server_procs()
            log(f"became ready pids={[p['pid'] for p in status['procs']]}")
            write_state(status)
            return status
        log("still not listening after grace; attempting new spawn (no --replace)")

    if port_open():
        status["listening"] = True
        status["http_ok"] = http_ok("/")
        status["action"] = "ok"
        write_state(status)
        return status

    pid = start_server()
    status["action"] = "spawned"
    status["spawn_pid"] = pid
    up = wait_until_up(START_GRACE_S + 4)
    status["listening"] = up
    status["http_ok"] = http_ok("/") if up else False
    status["procs"] = list_server_procs()
    if up:
        log(f"up after spawn http={status['http_ok']} pids={[p['pid'] for p in status['procs']]}")
    else:
        log(f"spawned but not up yet spawn_pid={pid}")
    write_state(status)
    return status


def loop(interval: float) -> int:
    handle = acquire_mutex()
    if handle is None:
        log("another desk_watchdog already holds the mutex; exiting")
        return 0
    log(f"watchdog start pid={os.getpid()} interval={interval}s root={ROOT}")
    write_state({"watchdog_pid": os.getpid(), "interval_s": interval, "action": "start"})
    heartbeat_every = max(1, int(60 / max(1, interval)))
    n = 0
    try:
        while True:
            try:
                ensure_once(force_log=(n % heartbeat_every == 0))
            except Exception as e:
                log(f"ensure_once exception: {e}")
            n += 1
            time.sleep(interval)
    except KeyboardInterrupt:
        log("watchdog stopped by KeyboardInterrupt")
        return 0
    finally:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grok Bot Trading Desk watchdog")
    parser.add_argument("--once", action="store_true", help="single check/start then exit")
    parser.add_argument("--interval", type=float, default=INTERVAL_S, help="loop seconds")
    args = parser.parse_args(argv)
    if args.once:
        ensure_once(force_log=True)
        return 0
    return loop(max(5.0, float(args.interval)))


if __name__ == "__main__":
    raise SystemExit(main())
