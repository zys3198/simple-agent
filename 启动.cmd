@echo off
rem Double-click launcher: build and start the Docker container, then open the browser.
rem Keep this file ASCII-only: cmd reads batch files in the OEM code page and
rem mangles UTF-8 Chinese bytes, which then breaks the following lines.
chcp 65001 >nul
setlocal
for /f "usebackq delims=" %%i in (`wsl -e wslpath -a "%~dp0."`) do set "WSLREPO=%%i"
wsl -e bash "%WSLREPO%docker-up.sh"
if errorlevel 1 goto failed
for /f "usebackq delims=" %%i in (`wsl -e bash -lc "hostname -I"`) do set "IPLINE=%%i"
for /f "tokens=1" %%a in ("%IPLINE%") do set "IP=%%a"
start "" "http://%IP%:8765"
echo.
echo URL:  http://%IP%:8765
echo Logs: wsl -e bash -lc "docker logs simple-agent"
echo Stop: double-click the stop script
echo.
pause
exit /b 0

:failed
echo.
echo Start failed. Run: wsl -e bash "%WSLREPO%docker-up.sh"
echo.
pause
exit /b 1
