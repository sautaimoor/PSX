@echo off
rem Run as Administrator (right-click > Run as administrator). Allows ONLY your local network (192.168.10.x) to reach port 8501.
rem Do not add a rule for the public internet unless you have read the security notes in README.md.
netsh advfirewall firewall delete rule name="PSX Smart Advisor LAN" >nul 2>nul
netsh advfirewall firewall add rule name="PSX Smart Advisor LAN" dir=in action=allow protocol=TCP localport=8501 remoteip=192.168.10.0/24 profile=any
if errorlevel 1 (echo Failed - did you run this as Administrator?) else (echo Done. Devices on 192.168.10.x can now open http://192.168.10.4:8501/)
pause
