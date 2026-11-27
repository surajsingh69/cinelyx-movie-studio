@echo off
cd /d "%~dp0"
title Cinelyx Studio Launcher (100% D: Drive)
echo ============================================================
echo   Launching Cinelyx Viral Clip Studio + Cloudflare Tunnel
echo   Everything running strictly on D: Drive (0 bytes on C:)
echo ============================================================
echo.

set "TEMP=%~dp0temp"
set "TMP=%~dp0temp"
set "TMPDIR=%~dp0temp"
if not exist "%TEMP%" mkdir "%TEMP%"

echo 1. Starting FastAPI Clipper Server on D:...
start "Cinelyx Clipper Server" cmd /k "cd /d ""%~dp0"" && start.bat"

echo 2. Waiting 3 seconds for server to initialize...
timeout /t 3 /nobreak >nul

echo 3. Starting Cloudflare Quick Tunnel from D:\...
start "Cloudflare Quick Tunnel" cmd /k "cd /d ""%~dp0"" && start_tunnel.bat"

echo.
echo All services launched!
echo Check the 'Cloudflare Quick Tunnel' window for your public https://*.trycloudflare.com URL.
echo.
pause
