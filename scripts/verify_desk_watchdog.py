# -*- coding: utf-8 -*-
"""Controlled verification: stop src.server, wait for watchdog to bring it back."""
from __future__ import annotations

import json
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

ROOT = Path(r"D:\channel-signal")
OUT = Path(r"C:\Users\Administrator\Desktop\cs-deploy-compare\watchdog_verify.json")


def port_open() -> bool:
    s = socket.socket(); s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", 8765)) == 0
    finally:
        s.close()


def http_get(path: str, timeout: float = 4.0):
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:8765{path}", timeout=timeout) as r:
            body = r.read()
            return {"ok": True, "status": r.status, "bytes": len(body), "ms": round((time.perf_counter()-t0)*1000,1), "body": body}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "ms": round((time.perf_counter()-t0)*1000,1)}


def server_pids():
    r = subprocess.run([
        "powershell", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ($_.CommandLine -like '* -m src.server*') -and ($_.CommandLine -notlike '*Get-CimInstance*') -and ($_.CommandLine -notlike '*desk_watchdog*') } | ForEach-Object { '{0}|{1}' -f $_.ProcessId, $_.CommandLine }"
    ], capture_output=True, text=True, encoding="utf-8", errors="replace")
    rows = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if "|" in line:
            pid, cmd = line.split("|", 1)
            if pid.isdigit():
                rows.append({"pid": int(pid), "cmd": cmd})
    return rows


def watchdog_pids():
    r = subprocess.run([
        "powershell", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ($_.CommandLine -like '*desk_watchdog.py*') -and ($_.CommandLine -notlike '*Get-CimInstance*') } | ForEach-Object { '{0}|{1}' -f $_.ProcessId, $_.CommandLine }"
    ], capture_output=True, text=True, encoding="utf-8", errors="replace")
    rows = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if "|" in line:
            pid, cmd = line.split("|", 1)
            if pid.isdigit():
                rows.append({"pid": int(pid), "cmd": cmd})
    return rows


def task_status(name: str) -> str:
    r = subprocess.run(["schtasks", "/Query", "/TN", name, "/FO", "LIST"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    status = ""
    for line in (r.stdout or "").splitlines():
        if line.strip().startswith("Status:"):
            status = line.split(":", 1)[1].strip()
    return status or f"query_rc={r.returncode}"


def stop_servers():
    stopped = []
    for p in server_pids():
        subprocess.run(["taskkill", "/PID", str(p["pid"]), "/F"], capture_output=True)
        stopped.append(p["pid"])
        time.sleep(0.15)
    # wait port free
    for _ in range(40):
        if not port_open() and not server_pids():
            break
        time.sleep(0.25)
    return stopped


def main():
    result = {
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": {
            "GrokBotTradingDeskWatchdog": task_status("GrokBotTradingDeskWatchdog"),
            "GrokBotTradingDeskWatchdogEnsure": task_status("GrokBotTradingDeskWatchdogEnsure"),
        },
        "watchdog_before": watchdog_pids(),
        "servers_before": server_pids(),
        "port_before": port_open(),
    }
    settings = http_get("/api/settings")
    if settings.get("ok"):
        st = json.loads(settings["body"].decode())
        result["settings_before"] = {k: st.get(k) for k in ("configured","autotrade_enabled","autotrade_armed","mode_label")}
    else:
        result["settings_before_error"] = settings.get("error")

    stopped = stop_servers()
    result["stopped_pids"] = stopped
    t0 = time.perf_counter()
    result["port_after_stop"] = port_open()
    result["servers_after_stop"] = server_pids()

    recovered = None
    for i in range(90):  # up to ~45s if 0.5 sleep; interval is 20s so allow 60s+
        time.sleep(0.5)
        listening = port_open()
        ok = False
        if listening:
            g = http_get("/", timeout=3)
            ok = bool(g.get("ok"))
        if listening and ok:
            recovered = {
                "i": i,
                "seconds": round(time.perf_counter() - t0, 2),
                "servers": server_pids(),
                "http": {k: g.get(k) for k in ("ok", "status", "bytes", "ms")},
            }
            break
    result["recovered"] = recovered
    result["watchdog_after"] = watchdog_pids()
    result["servers_after"] = server_pids()
    result["elapsed_s"] = round(time.perf_counter() - t0, 2)

    # settings after
    settings = http_get("/api/settings")
    if settings.get("ok"):
        st = json.loads(settings["body"].decode())
        result["settings_after"] = {k: st.get(k) for k in ("configured","autotrade_enabled","autotrade_armed","mode_label")}
    else:
        result["settings_after_error"] = settings.get("error")

    # duplicate check: count unique server trees (venv stub + real python often = 2)
    result["server_count"] = len(result["servers_after"])
    # typically 2 processes for one service (launcher + python); flag if > 4
    result["likely_duplicate_services"] = len(result["servers_after"]) > 4

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
