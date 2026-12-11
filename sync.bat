@echo off
REM four-door-desk 一键同步：从 GitHub 拉最新代码与策略配置，并自动重启面板。
REM 用法：双击本文件。不动 var\（账本、密钥、偏好全部保留）。
setlocal
cd /d %~dp0
chcp 65001 >nul
echo 正在从 GitHub 同步 four-door-desk ...
if exist "%TEMP%\four-door-desk-sync" rmdir /s /q "%TEMP%\four-door-desk-sync"
git clone --depth 1 https://github.com/Naivexyz/four-door-desk "%TEMP%\four-door-desk-sync"
if errorlevel 1 (
  echo 克隆失败，请检查网络后重试。
  pause
  exit /b 1
)
xcopy "%TEMP%\four-door-desk-sync\src" "src" /E /Y /Q
xcopy "%TEMP%\four-door-desk-sync\web" "web" /E /Y /Q
xcopy "%TEMP%\four-door-desk-sync\tests" "tests" /E /Y /Q
xcopy "%TEMP%\four-door-desk-sync\scripts" "scripts" /E /Y /Q
if exist "config.yaml" copy /Y "config.yaml" "config.yaml.bak" >nul
copy /Y "%TEMP%\four-door-desk-sync\config.yaml" "config.yaml" >nul
copy /Y "%TEMP%\four-door-desk-sync\README.md" "README.md" >nul
copy /Y "%TEMP%\four-door-desk-sync\run.bat" "run.bat" >nul
copy /Y "%TEMP%\four-door-desk-sync\sync.bat" "sync.bat" >nul
rmdir /s /q "%TEMP%\four-door-desk-sync"
echo 同步完成（旧配置已备份为 config.yaml.bak，var\ 账本与密钥未动）。
echo 正在自动重启面板以加载最新代码...
call run.bat --restart
pause
