@echo off
rem Stops the app: whatever is listening on the production port and on the local port.
setlocal EnableDelayedExpansion
call "%~dp0config.bat"
set "FOUND=0"
for %%P in (%PORT% %LOCAL_PORT%) do (
  for /f "tokens=5" %%I in ('netstat -ano ^| findstr /r /c:":%%P .*LISTENING"') do (
    taskkill /PID %%I /F /T >nul 2>nul
    if not errorlevel 1 (
      echo Stopped the app on port %%P, process %%I.
      set "FOUND=1"
    )
  )
)
if "!FOUND!"=="0" echo The app was not running.
exit /b 0
