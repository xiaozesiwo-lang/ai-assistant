@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
title AI Producer Bot

set "PY="
python --version >nul 2>&1 && set "PY=python"
if not defined PY (
  py -3 --version >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
  echo [1/3] Python not found. Installing Python 3.12 ...
  winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
  echo.
  echo Python installed. Please CLOSE this window and double-click start.bat again.
  echo If install failed, download Python from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
  pause
  exit /b
)

if not exist ".venv\Scripts\python.exe" (
  echo [2/3] Creating environment ...
  %PY% -m venv .venv
)

if not exist ".venv\installed.flag" (
  echo [3/3] Installing packages, first time takes 1-2 minutes ...
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
  if errorlevel 1 (
    echo Retry with default source ...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  )
  if errorlevel 1 (
    echo Package install failed. Take a screenshot of this window and send it to Claude.
    pause
    exit /b
  )
  echo ok> ".venv\installed.flag"
)

:run
".venv\Scripts\python.exe" bot.py
echo.
echo Bot stopped. Restarting in 10 seconds (close this window to quit) ...
timeout /t 10
goto run
