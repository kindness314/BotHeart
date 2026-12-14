# ============================================================
# BotHeart 桌面应用打包脚本（Windows PowerShell 5.1+）
# 产物：desktop/dist/BotHeart.exe（单文件，已内置面板静态资源）
# 说明：远程模式（BOTHEART_API_URL）下 exe 不依赖仓库、docker/ 或 data/
# ============================================================

param(
    # 面板静态资源目录；默认用仓库内 botheart/web/static。
    # 发布验证时传实际部署的那份，保证打包面板与线上一致。
    [string]$StaticDir = ""
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$py = Join-Path $repoRoot ".venv\Scripts\python.exe"
$entry = Join-Path $PSScriptRoot "desktop_app.py"
if ([string]::IsNullOrWhiteSpace($StaticDir)) {
    $staticDir = Join-Path $repoRoot "botheart\web\static"
} else {
    $staticDir = (Resolve-Path $StaticDir).Path
}
$distDir = Join-Path $PSScriptRoot "dist"
$workDir = Join-Path $PSScriptRoot "build"
$exe = Join-Path $distDir "BotHeart.exe"

Write-Host "=== 构建 BotHeart 桌面应用 ===" -ForegroundColor Cyan

if (-not (Test-Path $py)) {
    Write-Host "[错误] 未找到 .venv，请先运行：python -m venv .venv 并安装项目依赖。" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $entry)) {
    Write-Host "[错误] 未找到入口脚本：$entry" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path (Join-Path $staticDir "index.html"))) {
    Write-Host "[错误] 未找到面板静态资源：$staticDir\index.html" -ForegroundColor Red
    Write-Host "        静态资源会以 botheart/web/static 打进 exe，缺失时面板是空白页。" -ForegroundColor Red
    exit 1
}

# 1. 打包依赖（复用项目 venv）
Write-Host "[1/4] 安装 pywebview / pyinstaller……"
& $py -m pip install pywebview pyinstaller -q
if ($LASTEXITCODE -ne 0) {
    Write-Host "[错误] 依赖安装失败（pip 退出码 $LASTEXITCODE）。" -ForegroundColor Red
    exit 1
}

# 面板依赖大量运行时动态导入：uvicorn 的 loop / protocol / lifespan 实现、
# pywebview 的平台后端、以及 desktop_app 里的两种 PanelProxy 导入分支，
# PyInstaller 静态分析看不到，必须显式声明。
$hiddenImports = @(
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "webview.platforms.mshtml",
    "fastapi",
    "starlette",
    "starlette.routing",
    "starlette.responses",
    "starlette.websockets",
    "anyio",
    "h11",
    "websockets",
    "websockets.legacy",
    "websockets.legacy.server",
    "websockets.server",
    "websockets.asyncio",
    "websockets.asyncio.server",
    "aiohttp",
    "aiohttp.client",
    "multidict",
    "yarl",
    "yarl._quoting_c",
    "uvicorn.logging",
    "uvicorn.loops.asyncio",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.protocols.websockets.websockets_sansio_impl",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "panel_proxy",
    "desktop.panel_proxy"
)

# --paths 同时给出仓库根与 desktop/，保证 `from desktop.panel_proxy import ...`
# 与开发态 `from panel_proxy import ...` 两个分支都能被分析到。
$pyinstallerArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onefile",
    "--windowed",
    "--name", "BotHeart",
    "--paths", $repoRoot,
    "--paths", $PSScriptRoot,
    "--add-data", "$staticDir;botheart/web/static",
    "--distpath", $distDir,
    "--workpath", $workDir,
    "--specpath", $workDir
)
$icon = Join-Path $PSScriptRoot 'botheart.ico'
if (Test-Path $icon) { $pyinstallerArgs += @('--icon', $icon) }
foreach ($mod in $hiddenImports) {
    $pyinstallerArgs += @("--hidden-import", $mod)
}
$pyinstallerArgs += $entry

# 2. 打包
Write-Host "[2/4] 打包（约 1-2 分钟）……"
& $py @pyinstallerArgs
$buildCode = $LASTEXITCODE
if ($buildCode -ne 0) {
    Write-Host "[错误] PyInstaller 打包失败（退出码 $buildCode），请查看上方输出。" -ForegroundColor Red
    exit 1
}

# 3. 校验产物
Write-Host "[3/4] 校验产物……"
if (-not (Test-Path $exe)) {
    Write-Host "[错误] 打包命令成功但未生成 $exe。" -ForegroundColor Red
    exit 1
}
$exeSizeMB = [math]::Round((Get-Item $exe).Length / 1MB, 1)

# 4. 完成
Write-Host "[4/4] 打包完成：$exe（$exeSizeMB MB，面板静态资源已以 botheart/web/static 打入）" -ForegroundColor Green
Write-Host "本机模式：把 exe 放在项目根目录（与 docker/、data/ 同级）运行，会自动拉起本地后端。"
Write-Host "远程模式：首次运行 desktop/bind-device-token.ps1 绑定本机，之后用 desktop/start-remote.ps1 自动建立 SSH 隧道、解锁令牌打开面板，不需要本机 Docker。"
