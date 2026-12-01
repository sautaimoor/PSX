@echo off
rem Copies the database (trades, ledger, settings, WhatsApp setup) to the backups folder. Safe while the app is running.
rem Keeps the newest 14 copies. Usage: backup_db.bat   or   backup_db.bat quiet
setlocal
cd /d "%~dp0.."
if not exist "psx_autopilot.db" (
  if /i not "%~1"=="quiet" echo No database yet, nothing to back up.
  exit /b 0
)
if not exist "backups" mkdir "backups"
if not exist ".venv\Scripts\python.exe" (
  echo The app has not been set up yet, so a safe copy cannot be made. Run start_prod.bat once first.
  exit /b 1
)
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd_HH-mm"') do set "STAMP=%%d"
set "OUT=backups\psx_autopilot_%STAMP%.db"
".venv\Scripts\python.exe" -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "psx_autopilot.db" "%OUT%"
if errorlevel 1 (
  echo Backup failed.
  exit /b 1
)
powershell -NoProfile -Command "Get-ChildItem 'backups\psx_autopilot_*.db' | Sort-Object LastWriteTime -Descending | Select-Object -Skip 14 | Remove-Item -Force" >nul 2>nul
if /i not "%~1"=="quiet" echo Backup saved: %OUT%
exit /b 0
