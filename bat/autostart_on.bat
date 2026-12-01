@echo off
rem Makes the dashboard + autopilot start automatically each time you log in to Windows.
setlocal
call "%~dp0config.bat"
schtasks /Create /TN "%TASK%" /TR "\"%~dp0start_prod.bat\"" /SC ONLOGON /RL LIMITED /F
if errorlevel 1 (
  echo Could not create the scheduled task.
) else (
  echo.
  echo Done. PSX Smart Advisor will start when you log in. Turn it off from control.bat or autostart_off.bat
  echo Remember: the PC must be on and awake during market hours.
)
pause
