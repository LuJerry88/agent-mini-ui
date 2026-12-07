@echo off
setlocal
cd /d "%~dp0"
set "PYTHONNOUSERSITE="
set "PYTHONPATH="

if /I "%~1"=="--check" goto check

set "PY="
if exist "C:\Py310\python.exe" set "PY=C:\Py310\python.exe"
if not defined PY if exist "C:\Program Files\Python313\python.exe" set "PY=C:\Program Files\Python313\python.exe"
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY goto nopython

set "ARGS="
if /I "%~1"=="--lan" set "ARGS=--lan"
if /I "%~2"=="--lan" set "ARGS=--lan"

echo.
echo   Starting Agent Mini UI ...
if defined ARGS echo   LAN mode: phones and tablets on the same WiFi can connect.
echo   Close this window to stop the server.
echo.
"%PY%" server.py %ARGS%
echo.
echo   Server stopped.
pause
exit /b 0

:check
echo CHECK-OK
exit /b 0

:nopython
echo Python 3.9+ not found. Install it first: https://www.python.org/downloads/
pause
exit /b 1