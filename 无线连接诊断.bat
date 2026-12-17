@echo off
setlocal
set "PY=D:\QishuiAndroid\venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERROR] Runtime not found. Run install_deps.bat first.
  pause
  exit /b 1
)
echo Step 1: pair first (on phone: Developer options - Wireless debugging - Pair device with pairing code)
echo         adb pair 192.168.x.x:PORT_PAIR   (enter the 6-digit code when asked)
echo.
set /p ADDR=Step 2: enter wireless debug address ip:port = 
"%PY%" "%~dp0qishui_android.py" --connect %ADDR% --diag
echo.
pause
exit /b 0
