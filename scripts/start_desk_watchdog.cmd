@echo off
REM Silent only ? no console. Prefer HKCU Run pythonw path at login.
wscript //B //Nologo "%~dp0start_desk_watchdog.vbs"
