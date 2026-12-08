Set sh = CreateObject("WScript.Shell")
pyw = "D:\channel-signal\.venv\Scripts\pythonw.exe"
starter = "D:\channel-signal\scripts\start_desk_watchdog_detached.py"
sh.Run """" & pyw & """ """ & starter & """", 0, False
