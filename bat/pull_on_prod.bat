@echo off
rem Run this on the PRODUCTION PC. It backs up the database, downloads the latest code from GitHub, updates packages
rem if needed and restarts the app. Your database, settings, WhatsApp setup and price history are not touched.
rem Any manual edit made to code files on this PC is replaced by the GitHub version.
rem
rem The update replaces the files in this folder, including this one, so the script first copies itself to the
rem temp folder and runs from there.
if not defined PSX_PULL_COPY (
  setlocal
  set "PSX_PULL_COPY=1"
  set "PSX_ROOT=%~dp0.."
  copy /y "%~f0" "%TEMP%\psx_pull_copy.bat" >nul
  call "%TEMP%\psx_pull_copy.bat" %*
  endlocal
  exit /b
)
setlocal EnableDelayedExpansion
for %%i in ("%PSX_ROOT%") do set "PSX_ROOT=%%~fi"
call "%PSX_ROOT%\bat\config.bat"
cd /d "%PSX_ROOT%"

where git >nul 2>nul
if errorlevel 1 (
  echo Git is not installed. Get it from https://git-scm.com/download/win then run this file again.
  goto end
)

set "OLD=none"
if not exist ".git" (
  echo First time: linking this folder to GitHub...
  git init
  git symbolic-ref HEAD refs/heads/%BRANCH%
  git remote add origin %REPO%
) else (
  git remote set-url origin %REPO%
  for /f %%h in ('git rev-parse HEAD 2^>nul') do set "OLD=%%h"
)

echo Backing up the database...
if exist "%PSX_ROOT%\bat\backup_db.bat" call "%PSX_ROOT%\bat\backup_db.bat" quiet

echo Downloading latest code...
git fetch origin %BRANCH%
if errorlevel 1 (
  echo Could not reach GitHub. Check the internet connection and, for a private repository, sign in when asked.
  goto end
)
git reset --hard origin/%BRANCH%
if errorlevel 1 goto end
git branch --set-upstream-to=origin/%BRANCH% %BRANCH% >nul 2>nul

set "NEW=none"
for /f %%h in ('git rev-parse HEAD') do set "NEW=%%h"
if "%OLD%"=="%NEW%" (
  echo Already up to date.
) else (
  echo Updated to !NEW:~0,7!.
  if "%OLD%"=="none" (
    if exist ".venv\.deps_ok" del ".venv\.deps_ok"
  ) else (
    git diff --name-only %OLD% %NEW% | findstr /i /x "requirements.txt" >nul
    if not errorlevel 1 (
      echo requirements.txt changed - packages will be reinstalled.
      if exist ".venv\.deps_ok" del ".venv\.deps_ok"
    )
  )
)

rem If auto-start at login is on, point it at the current location of start_prod.bat
schtasks /Query /TN "%TASK%" >nul 2>nul
if not errorlevel 1 (
  schtasks /Create /TN "%TASK%" /TR "\"%PSX_ROOT%\bat\start_prod.bat\"" /SC ONLOGON /RL LIMITED /F >nul 2>nul
  if not errorlevel 1 echo Auto-start at login updated.
)

echo.
choice /m "Restart the app now"
if errorlevel 2 goto end
echo Stopping the running app...
call "%PSX_ROOT%\bat\stop_app.bat"
timeout /t 3 /nobreak >nul
start "" "%PSX_ROOT%\bat\start_prod.bat"
echo Started. Check the new window, then press Ctrl+F5 in the browser.

:end
pause
