@echo off
cd /d "%~dp0"
title Cinelyx Local Viral Clipper (D: Drive)

:: Lock all temp and cache folders strictly to D: drive
set "TEMP=%~dp0temp"
set "TMP=%~dp0temp"
set "TMPDIR=%~dp0temp"
set "HF_HOME=%~dp0cache\huggingface"
set "TORCH_HOME=%~dp0cache\torch"

if not exist "%TEMP%" mkdir "%TEMP%"
if not exist "%HF_HOME%" mkdir "%HF_HOME%"
if not exist "%TORCH_HOME%" mkdir "%TORCH_HOME%"

echo ============================================================
echo   Starting Cinelyx Local Viral Clipper (100%% on D: Drive)
echo   Local URL: http://127.0.0.1:8000
echo   Storage Root: %~dp0
echo ============================================================
echo.
start "" http://127.0.0.1:8000
python app.py
pause
