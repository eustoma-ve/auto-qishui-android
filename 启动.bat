@echo off
setlocal
set "PY=D:\QishuiAndroid\venv\Scripts\python.exe"
if not exist "%PY%" goto nodeps
"%PY%" "%~dp0qishui_android.py" --web
if errorlevel 1 pause
exit /b 0

:nodeps
echo.
echo [ERROR] Runtime not found: %PY%
echo Run install_deps.bat once, then start again.
echo.
pause
exit /b 1
