@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher "py" not found. Please install Python 3.11 and enable the py launcher.
  goto :fail
)

py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,11) else 1)" >nul 2>nul
if errorlevel 1 (
  echo Python 3.11 not found. Please install Python 3.11.
  goto :fail
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment .venv ...
  py -3.11 -m venv .venv
  if errorlevel 1 (
    echo Failed to create .venv
    goto :fail
  )
)

if /I "%~1"=="--once" goto :needdeps
if /I "%~1"=="--reset-ledger" goto :needdeps
if /I "%~1"=="--restart" goto :needdeps

REM If the panel is already listening, open the browser immediately.
REM Do not wait for pip — that was delaying "reopen" when the service was already up.
".venv\Scripts\python.exe" -c "import socket,sys; s=socket.socket(); s.settimeout(0.4); r=s.connect_ex(('127.0.0.1',8765)); s.close(); sys.exit(0 if r==0 else 1)"
if not errorlevel 1 (
  echo.
  echo Panel already running at http://127.0.0.1:8765/
  echo Opening the browser. Use run.bat --restart to reload new code.
  echo.
  start "" http://127.0.0.1:8765/
  endlocal
  goto :eof
)

:needdeps
call ".venv\Scripts\activate.bat"

REM Only reinstall deps when requirements.txt changed since the last successful install.
fc /b "requirements.txt" ".venv\.req-stamp" >nul 2>nul
if not errorlevel 1 goto :deps_ok
echo Checking Python dependencies...
python -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 (
  echo Failed to install dependencies.
  goto :fail
)
copy /Y "requirements.txt" ".venv\.req-stamp" >nul

:deps_ok
if /I "%~1"=="--once" (
  echo.
  echo Running one scan. Alerts only unless autotrade was armed in the local panel.
  echo.
  python -m src.main --once
  if errorlevel 1 goto :fail
  endlocal
  goto :eof
)

if /I "%~1"=="--reset-ledger" (
  echo.
  echo Resetting local paper ledger only. No live orders are sent by this command.
  echo.
  python -m src.main --reset-ledger
  if errorlevel 1 goto :fail
  endlocal
  goto :eof
)

if /I "%~1"=="--restart" (
  echo.
  echo Replacing any old panel process, then starting the local panel.
  echo This window is the service log. Default: alerts only, no orders.
  echo.
  python -m src.server --replace
  if errorlevel 1 goto :fail
  endlocal
  goto :eof
)

echo.
echo Starting local panel at http://127.0.0.1:8765/
echo This window is the service log. Default: alerts only, no orders.
echo The panel should open in your browser. Press Ctrl+C to stop.
echo.
python -m src.server
if errorlevel 1 goto :fail
endlocal
goto :eof

:fail
echo.
pause
endlocal
exit /b 1
