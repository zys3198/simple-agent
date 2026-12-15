@echo off
rem Double-click stopper: stop the Docker container started by the start script.
rem Keep this file ASCII-only (see the start script comments).
chcp 65001 >nul
wsl -e bash -lc "docker stop simple-agent >/dev/null 2>&1 || true"
echo.
echo Done. Start again with the start script.
echo.
pause
