@echo off
rem Production start: serves the dashboard on your LAN address and runs the autopilot scheduler.
rem The address and port come from config.bat (control.bat > S changes them).
rem Public access is a router port-forward (external 84 -> HOST:PORT), see README before enabling it.
setlocal
call "%~dp0config.bat"
cd /d "%~dp0.."
title PSX Smart Advisor PROD - keep this window open
call "%~dp0_setup.bat"
if errorlevel 1 goto end
echo.
echo PSX Smart Advisor PROD  -  http://%HOST%:%PORT%/
echo Autopilot and WhatsApp only work while this window is open and the PC is awake.
echo.
".venv\Scripts\python.exe" psx_cli.py serve --host %HOST% --port %PORT% --prod
echo.
echo Server stopped. If you saw an address or bind error, check that this PC really has the IP %HOST% (ipconfig).
:end
pause
