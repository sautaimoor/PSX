@echo off
rem Starts the dashboard + autopilot on THIS PC only (http://127.0.0.1:5000).
rem   start_psx.bat            normal start, opens the browser
rem   start_psx.bat demo       fake data in .\demo_home (safe to experiment)
rem   start_psx.bat nobrowser  do not open the browser
setlocal
call "%~dp0config.bat"
cd /d "%~dp0.."
title PSX Smart Advisor - keep this window open
set "OPEN=1"
set "DEMOFLAG="
:args
if "%~1"=="" goto go
if /i "%~1"=="nobrowser" set "OPEN=0"
if /i "%~1"=="demo" set "DEMOFLAG=--demo"
shift
goto args

:go
call "%~dp0_setup.bat"
if errorlevel 1 goto end
if "%OPEN%"=="1" start "" /min powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 6; Start-Process 'http://127.0.0.1:%LOCAL_PORT%'"
echo.
echo Starting PSX Smart Advisor. Dashboard: http://127.0.0.1:%LOCAL_PORT%
echo Autopilot and WhatsApp only work while this window is open and the PC is awake.
echo Press Ctrl+C to stop.
echo.
".venv\Scripts\python.exe" psx_cli.py %DEMOFLAG% serve --port %LOCAL_PORT%
:end
if "%OPEN%"=="1" (
  echo.
  echo PSX Smart Advisor stopped.
  pause
)
