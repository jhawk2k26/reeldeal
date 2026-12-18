@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
if errorlevel 1 (
  echo See the error above for help starting ReelDeal.
  pause
  exit /b 1
)
