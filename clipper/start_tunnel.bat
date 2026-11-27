@echo off
cd /d "%~dp0"
title Cloudflare Quick Tunnel (D: Drive Portable)
echo ============================================================
echo   Starting Cloudflare Tunnel from D: Drive
echo   Target: http://127.0.0.1:8000
echo ============================================================
echo.

set "CF_EXE=%~dp0bin\cloudflared.exe"

if not exist "%CF_EXE%" (
    echo [ERROR] cloudflared.exe not found at %CF_EXE%
    pause
    exit /b 1
)

echo Using portable binary: %CF_EXE%
echo.
echo Look for the public link ending with .trycloudflare.com below!
echo (Keep this window open while using the studio remotely)
echo.

"%CF_EXE%" tunnel --protocol http2 --url http://127.0.0.1:8000

pause
