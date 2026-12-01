@echo off
rem Makes the dashboard + autopilot start automatically each time you log in to Windows.
cd /d "%~dp0"
schtasks /Create /TN "PSX Smart Advisor" /TR "\"%~dp0start_prod.bat\"" /SC ONLOGON /RL LIMITED /F
if errorlevel 1 (
  echo Could not create the scheduled task.
) else (
  echo.
  echo Done. PSX Smart Advisor will start when you log in. Remove it with autostart_off.bat
  echo Remember: the PC must be on and awake during market hours.
)
pause
