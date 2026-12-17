@echo off
setlocal
set "VENV=D:\QishuiAndroid\venv"
set "MIRROR=-i https://pypi.tuna.tsinghua.edu.cn/simple"

echo [1/3] Check Python ...
where py >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Install Python 3.10+ and tick "Add to PATH".
  pause
  exit /b 1
)

if not exist "%VENV%\Scripts\python.exe" (
  echo [2/3] Create venv at %VENV% ...
  py -m venv "%VENV%"
) else (
  echo [2/3] venv already exists: %VENV%
)

echo [3/3] Install packages (pillow + rapidocr) ...
"%VENV%\Scripts\python.exe" -m pip install --upgrade pip %MIRROR%
"%VENV%\Scripts\python.exe" -m pip install pillow rapidocr-onnxruntime %MIRROR%

echo.
echo Done. You can close this window and run 启动.bat
pause
exit /b 0
