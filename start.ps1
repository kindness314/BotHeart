# ============================================================
# BotHeart 一键部署启动脚本（Windows）
# 用法：双击 start.bat，或右键「使用 PowerShell 运行」
# 功能：检查 Docker → 准备 .env → 构建启动三件套 → 打开面板
# ============================================================

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host ""
Write-Host "=== BotHeart 一键部署 ===" -ForegroundColor Cyan
Write-Host ""

# 1. 检查 Docker
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host "[错误] 未找到 Docker。请先安装 Docker Desktop：" -ForegroundColor Red
    Write-Host "       https://www.docker.com/products/docker-desktop/"
    Read-Host "按回车退出"
    exit 1
}
Write-Host "[1/5] Docker 已就绪"

# 2. 准备 .env（同时确保 docker/.env 为文件而非目录）
if (-not (Test-Path ".env")) {
    Write-Host "[提示] 未找到 .env，正在从 .env.example 创建……" -ForegroundColor Yellow
    Copy-Item ".env.example" ".env"
    Write-Host "[提示] 已创建 .env。API Key 可在面板「设置」页填写（不填则进入演示模式）。" -ForegroundColor Yellow
} else {
    Write-Host "[2/5] .env 已存在"
}
if (Test-Path "docker\.env" -PathType Container) {
    Write-Host "[错误] docker\.env 是目录而非文件，请删除后重试。" -ForegroundColor Red
    Read-Host "按回车退出"
    exit 1
} elseif (-not (Test-Path "docker\.env" -PathType Leaf)) {
    New-Item -ItemType File -Path "docker\.env" -Force | Out-Null
}

# 3. 构建并启动容器
Push-Location "docker"
Write-Host "[3/5] 构建并启动容器（首次会拉取镜像，可能较慢）……"
docker compose up -d --build
$code = $LASTEXITCODE
Pop-Location
if ($code -ne 0) {
    Write-Host "[错误] 容器启动失败（exit=$code）。国内网络拉取镜像超时请见 README FAQ。" -ForegroundColor Red
    Read-Host "按回车退出"
    exit $code
}
Write-Host "[4/5] 容器已启动"

# 4. 等待面板就绪
Write-Host "      等待面板就绪……"
$ready = $false
for ($i = 0; $i -lt 90; $i++) {
    Start-Sleep -Seconds 1
    try {
        $req = [System.Net.HttpWebRequest]::Create("http://127.0.0.1:8080/api/panel/meta")
        $req.Timeout = 2000
        $req.Proxy = $null
        $req.AllowAutoRedirect = $false
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        if ($code -eq 200) { $ready = $true; break }
    } catch [System.Net.WebException] {
        if ($_.Exception.Response) {
            try {
                $code = [int]$_.Exception.Response.StatusCode
                if ($code -eq 401 -or $code -eq 403) { $ready = $true; break }
            } finally {
                $_.Exception.Response.Close()
            }
        }
    } catch { }
}
if ($ready) {
    Write-Host "[5/5] 面板已就绪，正在打开……" -ForegroundColor Green
} else {
    Write-Host "[警告] 面板 90 秒内未就绪，请稍后手动打开 http://127.0.0.1:8080" -ForegroundColor Yellow
}

# 5. 打开面板
Start-Process "http://127.0.0.1:8080"

Write-Host ""
Write-Host "完成！" -ForegroundColor Green
Write-Host "  管理面板：http://127.0.0.1:8080（可在面板内扫码登录 QQ / 配置机器人）"
Write-Host "  提示：QQ 登录一次后自动保存，重启容器无需重新扫码。"
Write-Host ""
Read-Host "按回车关闭本窗口"
