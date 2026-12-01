@echo off
rem PSX Smart Advisor - control panel. Double-click for the menu, or give a command:
rem   control.bat status | start | stop | restart | open | local | demo | push | pull | backup | checks | autostart | agents | rebuild
setlocal EnableDelayedExpansion
call "%~dp0config.bat"
cd /d "%~dp0.."
title PSX Smart Advisor - control panel
set "ONESHOT="
if not "%~1"=="" (
  set "ONESHOT=1"
  call :probe
  if /i "%~1"=="status" ( call :header & exit /b 0 )
  if /i "%~1"=="start" goto do_start
  if /i "%~1"=="stop" goto do_stop
  if /i "%~1"=="restart" goto do_restart
  if /i "%~1"=="open" goto do_open
  if /i "%~1"=="local" goto do_local
  if /i "%~1"=="demo" goto do_demo
  if /i "%~1"=="push" goto do_push
  if /i "%~1"=="pull" goto do_pull
  if /i "%~1"=="backup" goto do_backup
  if /i "%~1"=="checks" goto do_checks
  if /i "%~1"=="agents" goto do_agents
  if /i "%~1"=="rebuild" goto do_rebuild
  if /i "%~1"=="autostart" goto do_autostart
  echo Unknown command "%~1". Use: status start stop restart open local demo push pull backup checks autostart agents rebuild
  exit /b 1
)

call :cleanup_legacy
call :fixautostart
:menu
call :probe
cls
call :header
echo.
echo    RUN
echo      1  Start the server  - production, LAN address
echo      2  Stop the server
echo      3  Restart the server
echo      4  Open the dashboard in the browser
echo      5  Start on this PC only  - http://127.0.0.1:%LOCAL_PORT%
echo      6  Start demo mode  - fake data, safe to experiment
echo.
echo    UPDATE  via GitHub
echo      7  Push my changes to GitHub   - on the PC where you edit code
echo      8  Pull latest and restart     - on the production PC
echo.
echo    TOOLS
echo      9  Run checks  - tests and live PSX / Investing.com test
echo      B  Back up the database now
echo      G  Install optional agents  - PyBroker
echo      V  Rebuild the Python environment with a newer Python
echo      A  Turn auto-start at login on or off
echo      F  Open the firewall for the local network  - run as Administrator
echo      S  Settings  - address and port
echo      Q  Quit
echo.
set "C="
set /p "C=Choose: "
if /i "%C%"=="1" goto do_start
if /i "%C%"=="2" goto do_stop
if /i "%C%"=="3" goto do_restart
if /i "%C%"=="4" goto do_open
if /i "%C%"=="5" goto do_local
if /i "%C%"=="6" goto do_demo
if /i "%C%"=="7" goto do_push
if /i "%C%"=="8" goto do_pull
if /i "%C%"=="9" goto do_checks
if /i "%C%"=="B" goto do_backup
if /i "%C%"=="G" goto do_agents
if /i "%C%"=="V" goto do_rebuild
if /i "%C%"=="A" goto do_autostart
if /i "%C%"=="F" goto do_firewall
if /i "%C%"=="S" goto do_settings
if /i "%C%"=="Q" exit /b 0
goto menu

:back
if defined ONESHOT exit /b 0
echo.
pause
goto menu

rem ---------------------------------------------------------------- actions
:do_start
if defined PID_PROD (
  echo The server is already running on port %PORT%, process %PID_PROD%. Nothing to do.
  goto back
)
echo Starting the server in a new window. Keep that window open.
start "PSX Smart Advisor PROD" "%~dp0start_prod.bat"
call :waitup %PORT%
goto back

:do_stop
call "%~dp0stop_app.bat"
goto back

:do_restart
call "%~dp0stop_app.bat"
timeout /t 3 /nobreak >nul
echo Starting the server in a new window. Keep that window open.
start "PSX Smart Advisor PROD" "%~dp0start_prod.bat"
call :waitup %PORT%
goto back

:do_open
if not defined PID_PROD if not defined PID_LOCAL (
  echo The server is not running.
  if defined ONESHOT goto back
  set "A="
  set /p "A=Start it now? [Y/N] "
  if /i not "!A!"=="Y" goto back
  start "PSX Smart Advisor PROD" "%~dp0start_prod.bat"
  call :waitup %PORT%
)
if defined PID_PROD (
  start "" "http://%HOST%:%PORT%/"
) else if defined PID_LOCAL (
  start "" "http://127.0.0.1:%LOCAL_PORT%/"
) else (
  start "" "http://%HOST%:%PORT%/"
)
goto back

:do_local
if defined PID_LOCAL (
  echo A local server is already running on port %LOCAL_PORT%.
  start "" "http://127.0.0.1:%LOCAL_PORT%/"
  goto back
)
start "PSX Smart Advisor" "%~dp0start_psx.bat"
goto back

:do_demo
if defined PID_LOCAL (
  echo Something is already running on port %LOCAL_PORT%. Stop it first with option 2.
  goto back
)
start "PSX Smart Advisor DEMO" "%~dp0start_psx.bat" demo
goto back

:do_push
call "%~dp0push_to_github.bat" %2
goto back

:do_pull
echo The update replaces the program files, so it runs in its own window and this menu closes.
echo When it finishes, open control.bat again.
start "PSX update" "%~dp0pull_on_prod.bat"
exit /b 0

:do_checks
call "%~dp0run_checks.bat"
goto back

:do_backup
call "%~dp0backup_db.bat"
goto back

:do_agents
call "%~dp0install_agents.bat"
goto back

:do_rebuild
call "%~dp0rebuild_venv.bat"
goto back

:do_autostart
schtasks /Query /TN "%TASK%" >nul 2>nul
if errorlevel 1 (
  call "%~dp0autostart_on.bat"
) else (
  call "%~dp0autostart_off.bat"
)
goto back

:do_firewall
call "%~dp0open_firewall_lan.bat"
goto back

:do_settings
echo.
echo Current address: %HOST%   port: %PORT%   Leave a question empty to keep the current value.
set "NH="
set "NP="
set /p "NH=Server IP address of this PC [%HOST%]: "
set /p "NP=Port [%PORT%]: "
if defined NH (
  echo !NH!| findstr /r "^[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*$" >nul
  if errorlevel 1 (
    echo That is not an IP address like 192.168.10.4. Nothing changed.
    goto back
  )
  set "HOST=!NH!"
)
if defined NP (
  echo !NP!| findstr /r "^[0-9][0-9]*$" >nul
  if errorlevel 1 (
    echo The port must be a number. Nothing changed.
    goto back
  )
  set "PORT=!NP!"
)
> "%~dp0config.bat" (
  echo @echo off
  echo rem Shared settings for every script in this folder. Change them here, or use control.bat, option S.
  echo set "HOST=!HOST!"
  echo set "PORT=!PORT!"
  echo set "LOCAL_PORT=!LOCAL_PORT!"
  echo set "REPO=!REPO!"
  echo set "BRANCH=!BRANCH!"
  echo set "TASK=!TASK!"
)
echo Saved. Restart the server ^(option 3^) and, if the address changed, run option F again and update the router port-forward.
goto back

rem ---------------------------------------------------------------- helpers
:probe
set "PID_PROD="
set "PID_LOCAL="
for /f "tokens=5" %%I in ('netstat -ano ^| findstr /r /c:":%PORT% .*LISTENING"') do set "PID_PROD=%%I"
for /f "tokens=5" %%I in ('netstat -ano ^| findstr /r /c:":%LOCAL_PORT% .*LISTENING"') do set "PID_LOCAL=%%I"
exit /b 0

:header
echo ============================================================
echo    PSX Smart Advisor - control panel
echo ============================================================
if defined PID_PROD (
  echo    Server  : RUNNING   http://%HOST%:%PORT%/   process %PID_PROD%
) else (
  echo    Server  : stopped   would listen on http://%HOST%:%PORT%/
)
if defined PID_LOCAL (
  echo    Local   : RUNNING   http://127.0.0.1:%LOCAL_PORT%/   process %PID_LOCAL%
) else (
  echo    Local   : stopped
)
schtasks /Query /TN "%TASK%" >nul 2>nul
if errorlevel 1 (echo    Autostart: off) else (echo    Autostart: ON, starts when you log in)
set "VER="
if exist ".git" for /f "delims=" %%x in ('git log -1 --date=short "--format=%%h  %%cd" 2^>nul') do set "VER=%%x"
if defined VER (echo    Version : !VER!) else (echo    Version : not linked to GitHub yet)
set "DBINFO=no database yet"
if exist "psx_autopilot.db" (
  for %%F in ("psx_autopilot.db") do set /a MB=%%~zF/1048576
  set "DBINFO=!MB! MB"
)
set "LASTBK=never"
if exist "backups" for /f "delims=" %%b in ('dir /b /o-d "backups\psx_autopilot_*.db" 2^>nul') do if "!LASTBK!"=="never" set "LASTBK=%%b"
echo    Database: !DBINFO!, last backup: !LASTBK!
echo ------------------------------------------------------------
exit /b 0

:cleanup_legacy
rem Older versions kept these scripts in the project folder. They now live in the bat folder, so remove the old copies.
set "OLDN="
for %%f in (_setup autostart_off autostart_on open_firewall_lan pull_on_prod push_to_github run_checks start_prod start_psx) do (
  if exist "%%f.bat" (
    del /q "%%f.bat" >nul 2>nul
    set "OLDN=!OLDN! %%f.bat"
  )
)
if defined OLDN echo Moved to the bat folder, old copies removed:!OLDN!
exit /b 0

:fixautostart
rem Auto-start made by an older version points at the old location of start_prod.bat; move it to the bat folder.
schtasks /Query /TN "%TASK%" >nul 2>nul
if errorlevel 1 exit /b 0
schtasks /Query /TN "%TASK%" /XML 2>nul | findstr /i /c:"\bat\start_prod.bat" >nul
if not errorlevel 1 exit /b 0
schtasks /Create /TN "%TASK%" /TR "\"%~dp0start_prod.bat\"" /SC ONLOGON /RL LIMITED /F >nul 2>nul
if not errorlevel 1 echo Auto-start at login now points to the bat folder.
exit /b 0

:waitup
rem Waits up to 20 seconds for the port to start listening, then says so.
set "WP=%~1"
set "N=0"
:waitloop
set /a N+=1
timeout /t 2 /nobreak >nul
set "UP="
for /f "tokens=5" %%I in ('netstat -ano ^| findstr /r /c:":%WP% .*LISTENING"') do set "UP=%%I"
if defined UP (
  echo The server is up: http://%HOST%:%WP%/
  exit /b 0
)
if %N% GEQ 10 (
  echo Not listening yet. Look at the server window for messages; the first start installs packages and can take a minute.
  exit /b 0
)
goto waitloop
