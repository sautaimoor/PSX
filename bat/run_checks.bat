@echo off
rem Runs the offline self-check, then the LIVE connectivity test of PSX and Investing.com.
setlocal
cd /d "%~dp0.."
title PSX Smart Advisor - checks
call "%~dp0_setup.bat"
if errorlevel 1 goto end
echo.
echo ===== 1/2 Offline check =====
".venv\Scripts\python.exe" psx_cli.py check
echo.
echo ===== 2/2 Live test of PSX and Investing.com =====
".venv\Scripts\python.exe" psx_cli.py selftest
echo.
echo If any line says FAIL, zip the folder data\selftest and send it to Claude.
:end
pause
