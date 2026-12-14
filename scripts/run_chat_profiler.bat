@echo off
chcp 65001 >nul
setlocal
title BotHeart 本机离线聊天喜好与性格分析（零联网·跑完自动粉碎原文件）

echo ==============================================================
echo   BotHeart 本机离线聊天分析工具（仅连 127.0.0.1 Ollama）
echo   提示：运行前你完全可以断开电脑 Wi-Fi / 拔网线离线执行！
echo   分析完成并保存报告后，原始聊天记录文件将被自动覆写删除。
echo ==============================================================
echo.

set /p INPUT_PATH=1. 请拖入导出的聊天文件（.txt/.csv/.json/.html）或文件夹后回车: 
set INPUT_PATH=%INPUT_PATH:"=%

set /p TARGET_NAME=2. 请输入对方在聊天记录中的昵称（多个曾用名用英文逗号隔开）: 
set /p SELF_NAME=3. 请输入你自己的昵称（直接回车默认「我」）: 
if "%SELF_NAME%"=="" set SELF_NAME=我

set /p MODEL_NAME=4. 本地模型名（直接回车默认 qwen3:14b，也可选 qwen3.5:35b-a3b）: 
if "%MODEL_NAME%"=="" set MODEL_NAME=qwen3:14b

set OUT_FILE=%USERPROFILE%\Desktop\人物喜好与性格分析_%TARGET_NAME%.md
echo.
echo 输出报告路径：%OUT_FILE%
echo.

set PY_EXE=%~dp0..\.venv\Scripts\python.exe
if not exist "%PY_EXE%" set PY_EXE=python

"%PY_EXE%" "%~dp0local_chat_profiler.py" --input "%INPUT_PATH%" --output "%OUT_FILE%" --target "%TARGET_NAME%" --self-name "%SELF_NAME%" --model "%MODEL_NAME%"

echo.
if %ERRORLEVEL% EQU 0 (
  echo [完成] 报告已保存到桌面，原始聊天文件已覆写清零并删除。
) else (
  echo [提示] 运行未完成，原始聊天文件未被删除。请检查 Ollama 是否正在运行。
)
pause
