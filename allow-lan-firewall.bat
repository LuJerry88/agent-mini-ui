@echo off
setlocal
net session >nul 2>&1
if errorlevel 1 (
  echo.
  echo   Please right-click this file and choose "Run as administrator".
  echo.
  pause
  exit /b 1
)
netsh advfirewall firewall delete rule name="Agent Mini UI 8765" >nul 2>&1
rem profile=any：公用/专用网络都放行，避免电脑被系统标成“公用网络”时手机连不上
netsh advfirewall firewall add rule name="Agent Mini UI 8765" dir=in action=allow protocol=TCP localport=8765 profile=any
echo.
echo   Done. Phones and tablets on the same WiFi can now open:
echo   http://YOUR-PC-IP:8765
echo.
pause