@echo off
chcp 65001 >nul
setlocal
echo ================================================================
echo  微信聊天窗口 100%% 离线自动翻页抓取 + 本机 Ollama 隐私画像
echo  - 不破解数据库 / 不联网 / 零截图落盘 / 零聊天原件落盘
echo  - 仅识别屏幕框选气泡文字，跑完只在桌面生成脱敏分析报告
echo ================================================================
echo.
echo 使用前请先做两步：
echo   1. 打开电脑微信，点进目标联系人聊天窗口，拉到最底部（最新消息）
echo   2. 建议把微信窗口拉宽一点（聊天文字更清晰，识别更快）
echo.

set /p TARGET_LABEL=1. 给这份报告起个称呼（例如对方昵称，直接回车默认 TA）: 
if "%TARGET_LABEL%"=="" set TARGET_LABEL=TA

set /p MAX_PAGES=2. 最多向上翻多少页（直接回车默认 120 页，约 1500 条；随时按 Esc 立刻停止并分析）: 
if "%MAX_PAGES%"=="" set MAX_PAGES=120

set /p MODEL_NAME=3. 本机 Ollama 模型名（直接回车默认 qwen3:14b）: 
if "%MODEL_NAME%"=="" set MODEL_NAME=qwen3:14b

set PY_EXE=%~dp0..\.venv\Scripts\python.exe
if not exist "%PY_EXE%" set PY_EXE=python

echo.
echo 即将弹出半透明框选蒙版：请用鼠标左键框选微信中间的【聊天消息区】！
echo （避开左侧会话列表和底部输入框）
echo.
"%PY_EXE%" "%~dp0wechat_screen_capture.py" --name "%TARGET_LABEL%" --max-pages "%MAX_PAGES%" --model "%MODEL_NAME%"
echo.
pause
