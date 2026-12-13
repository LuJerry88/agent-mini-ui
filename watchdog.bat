@echo off
rem Agent Mini UI watchdog: start the server if port 8765 is not listening
netstat -ano | findstr /C:":8765" | findstr /C:"LISTENING" >nul
if errorlevel 1 (
  cd /d "%~dp0"
  start "" /min cmd /c start.bat
)
