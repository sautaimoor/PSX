@echo off
setlocal
call "%~dp0config.bat"
schtasks /Delete /TN "%TASK%" /F
pause
