@echo off
rem Shared setup: finds Python, creates .venv in the project folder, installs packages once.
cd /d "%~dp0.."
set "PY="
rem Which Python is used to create .venv (first match wins):
rem   1) the PSX_PYTHON environment variable   2) the first line of bat\python.txt (full path to python.exe)
rem   3) the newest 3.11 or newer found by the "py" launcher   4) py -3   5) python on PATH
if defined PSX_PYTHON if exist "%PSX_PYTHON%" set PY="%PSX_PYTHON%"
if not defined PY if exist "%~dp0python.txt" for /f "usebackq delims=" %%p in ("%~dp0python.txt") do if not defined PY if exist "%%~p" set PY="%%~p"
if not defined PY where py >nul 2>nul && for %%v in (3.15 3.14 3.13 3.12 3.11) do if not defined PY py -%%v -c "import sys" >nul 2>nul && set "PY=py -%%v"
if not defined PY where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY goto nopython

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  %PY% --version
  %PY% -m venv .venv
  if errorlevel 1 goto fail
)
if not exist ".venv\.deps_ok" (
  echo Installing packages, first run only...
  ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto fail
  echo ok> ".venv\.deps_ok"
)
exit /b 0

:nopython
echo.
echo Python 3 was not found. Install it from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during setup, then run this file again.
exit /b 1

:fail
echo.
echo Setup failed. Check your internet connection and the messages above.
exit /b 1
