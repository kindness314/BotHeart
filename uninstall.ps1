# ============================================================
# BotHeart 一键卸载脚本（Windows）
# 用法：双击 uninstall.bat，或右键「使用 PowerShell 运行」
# 功能：停止并删除全部容器与数据卷 → 删除本地数据 → 删除镜像
# 注意：此操作不可恢复，会清空记忆/日志/QQ 登录态
# ============================================================

$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot

Write-Host ""
Write-Host "=== BotHeart 一键卸载 ===" -ForegroundColor Red
Write-Host "将删除：容器、数据卷（记忆/日志/QQ 登录态）、本地 data/ 目录、相关镜像。"
Write-Host "此操作不可恢复！项目代码与 .env 配置保留。" -ForegroundColor Red
Write-Host ""
$confirm = Read-Host "确认卸载？输入 yes 继续"
if ($confirm -ne "yes") {
    Write-Host "已取消卸载。"
    Read-Host "按回车退出"
    exit 0
}

# 1. 停止并删除容器与数据卷
Write-Host "[1/4] 停止并删除容器与数据卷……"
if (Get-Command docker -ErrorAction SilentlyContinue) {
    Push-Location "docker"
    docker compose down -v
    Pop-Location
} else {
    Write-Host "      Docker 不可用，跳过容器清理。"
}

# 2. 删除本地数据目录
Write-Host "[2/4] 删除本地数据目录 data/……"
if (Test-Path "data") {
    Remove-Item "data" -Recurse -Force
    Write-Host "      已删除 data/"
}

# 3. 删除相关镜像
Write-Host "[3/4] 删除相关镜像……"
foreach ($img in @("botheart:latest", "mlikiowa/napcat-docker:latest", "qdrant/qdrant:latest")) {
    docker rmi $img 2>$null | Out-Null
}
Write-Host "      镜像已清理（失败项可忽略，多为未拉取过）"

# 4. 完成
Write-Host "[4/4] 卸载完成。" -ForegroundColor Green
Write-Host "项目文件保留在 $PSScriptRoot，如需彻底删除请手动移除该目录。"
Write-Host ""
Read-Host "按回车关闭本窗口"
