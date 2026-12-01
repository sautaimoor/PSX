@echo off
rem Rebuilds the app's private Python environment (.venv) with a newer Python and installs the optional agents (PyBroker).
rem Usage:  rebuild_venv.bat                                  uses the newest Python 3.11+ it can find
rem         rebuild_venv.bat "C:\path\to\python.exe"         uses exactly that Python
rem The old environment is kept as .venv_old, so nothing is lost. Your database and settings are not touched.
setlocal
cd /d "%~dp0.."
if not "%~1"=="" set "PSX_PYTHON=%~1"
if defined PSX_PYTHON if not exist "%PSX_PYTHON%" goto nopy
if exist ".venv_old" goto oldexists

echo Stopping the app if it is running...
call "%~dp0stop_app.bat"
timeout /t 2 /nobreak >nul

if exist ".venv" (
  ren ".venv" ".venv_old"
  if errorlevel 1 goto locked
)
call "%~dp0_setup.bat"
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -c "import sys; print('New environment uses Python', sys.version.split()[0]); sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo.
  echo That Python is older than 3.11, which PyBroker needs. Run this file again with the path to a newer python.exe.
  goto failed
)
echo.
echo Installing PyBroker. This can take a few minutes...
".venv\Scripts\python.exe" -m pip install -r requirements-agents.txt
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -c "import pybroker; print('PyBroker', pybroker.__version__, 'is ready')"
if errorlevel 1 goto failed
echo.
echo Done. The old environment was kept as .venv_old; delete that folder when you are happy.
echo Start the app again with control.bat, option 1.
goto end

:nopy
echo Python not found at: %PSX_PYTHON%
goto end

:oldexists
echo A folder named .venv_old already exists from an earlier rebuild. Delete or rename it, then run this file again.
goto end

:locked
echo Could not move .venv aside. Something is still using it: close the app and any command windows, then try again.
goto end

:failed
echo.
echo The rebuild did not finish. Putting the old environment back...
if exist ".venv" (
  if exist ".venv_failed" rd /s /q ".venv_failed"
  ren ".venv" ".venv_failed"
)
if exist ".venv_old" ren ".venv_old" ".venv"
echo The old environment is back in place and the app works as before.

:end
pause
