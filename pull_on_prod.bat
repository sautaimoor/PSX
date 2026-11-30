@echo off
rem Run this on the PRODUCTION PC. It downloads the latest code from GitHub, updates packages if needed,
rem and restarts the app. Your database, settings, WhatsApp setup and price history are not touched.
rem Any manual edit made to code files on this PC is replaced by the GitHub version.
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set "REPO=https://github.com/sautaimoor/PSX.git"
set "BRANCH=main"
set "PORT=8501"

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

echo.
choice /m "Restart the app now"
if errorlevel 2 goto end
echo Stopping the running app on port %PORT%...
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }"
timeout /t 3 /nobreak >nul
start "" "%~dp0start_prod.bat"
echo Started. Check the new window, then press Ctrl+F5 in the browser.

:end
pause
