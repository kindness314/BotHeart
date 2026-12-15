@echo off
chcp 65001 >nul
setlocal
set "PY_EXE=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"
if "%~1"=="" (
  "%PY_EXE%" "%~dp0wechat_screen_capture.py" --interactive
) else (
  "%PY_EXE%" "%~dp0wechat_screen_capture.py" %*
)
echo.
if "%~1"=="" pause
