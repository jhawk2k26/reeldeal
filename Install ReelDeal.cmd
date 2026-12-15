@echo off
rem Double-click to install ReelDeal for this user (no admin needed). See INSTALL.md.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
pause