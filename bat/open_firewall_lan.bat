@echo off
rem Run as Administrator (right-click > Run as administrator). Allows ONLY your local network to reach the port.
rem The network is taken from HOST in config.bat (192.168.10.4 -> 192.168.10.0/24). No rule is added for the public internet.
setlocal
call "%~dp0config.bat"
for /f "tokens=1-3 delims=." %%a in ("%HOST%") do set "NET=%%a.%%b.%%c.0/24"
netsh advfirewall firewall delete rule name="PSX Smart Advisor LAN" >nul 2>nul
netsh advfirewall firewall add rule name="PSX Smart Advisor LAN" dir=in action=allow protocol=TCP localport=%PORT% remoteip=%NET% profile=any
if errorlevel 1 (echo Failed - did you run this as Administrator?) else (echo Done. Devices on %NET% can now open http://%HOST%:%PORT%/)
pause
