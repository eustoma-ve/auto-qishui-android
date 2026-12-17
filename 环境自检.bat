@echo off
setlocal
set "PY=D:\QishuiAndroid\venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERROR] Runtime not found. Run install_deps.bat first.
  pause
  exit /b 1
)
"%PY%" "%~dp0qishui_android.py" --selftest
echo.
pause
exit /b 0
