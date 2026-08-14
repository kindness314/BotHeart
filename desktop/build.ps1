# ============================================================
# BotHeart 桌面应用打包脚本（Windows）
# 产物：desktop/dist/BotHeart.exe（单文件，无需安装，双击即用）
# ============================================================

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "=== 构建 BotHeart 桌面应用 ===" -ForegroundColor Cyan

# 1. 安装打包依赖（复用项目 venv）
$py = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "[错误] 未找到 .venv，请先运行：python -m venv .venv" -ForegroundColor Red
    exit 1
}

Write-Host "[1/3] 安装 pywebview / pyinstaller……"
& $py -m pip install pywebview pyinstaller -q

# 2. 打包
Write-Host "[2/3] 打包（约 1-2 分钟）……"
& $py -m PyInstaller --noconfirm --onefile --windowed --name BotHeart desktop_app.py

# 3. 完成
$exe = Join-Path $PSScriptRoot "dist\BotHeart.exe"
if (Test-Path $exe) {
    Write-Host "[3/3] 打包完成：$exe" -ForegroundColor Green
    Write-Host "提示：把 BotHeart.exe 放在项目根目录（与 docker/、data/ 同级）运行即可。"
} else {
    Write-Host "[错误] 打包失败，请查看上方 PyInstaller 输出。" -ForegroundColor Red
    exit 1
}
