@echo off
rem Installs the optional agents (PyBroker) into the app's own .venv. Close the app first, then start it again afterwards.
setlocal
cd /d "%~dp0.."
call "%~dp0_setup.bat"
if errorlevel 1 goto end
".venv\Scripts\python.exe" -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo PyBroker needs Python 3.11 or newer. This app's environment uses an older Python.
  echo Install Python 3.11+ from https://www.python.org/downloads/ and run bat\rebuild_venv.bat
  echo ^(or control.bat, option V^). It rebuilds the environment with the newer Python and installs PyBroker.
  goto end
)
echo Installing PyBroker. This can take a few minutes the first time...
".venv\Scripts\python.exe" -m pip install -r requirements-agents.txt
if errorlevel 1 (
  echo.
  echo Installation failed. Check your internet connection and the messages above.
  goto end
)
echo.
echo Done. Restart the app (control.bat, option 3) and the PyBroker agent will show as ready.
:end
pause
