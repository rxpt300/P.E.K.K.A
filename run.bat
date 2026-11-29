@echo off
setlocal EnableExtensions
title P.E.K.K.A - Setup and Desktop Launcher

REM Keep authentication and process startup in one PowerShell implementation.
REM Both the backend and Tauri must inherit the same PEKKA_CONTROL_TOKEN.
if /i "%~1"=="--check" (
    powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" -Check
) else (
    powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
)
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" (
    echo.
    echo P.E.K.K.A startup failed. See the error above.
    pause
)
exit /b %RESULT%
