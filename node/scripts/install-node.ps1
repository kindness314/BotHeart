# BotHeart Go 分支节点 Windows 静默开机自启安装脚本
# 用法：powershell -ExecutionPolicy Bypass -File node/scripts/install-node.ps1 -BinaryPath .\botheart-node.exe -ConfigPath .\node.json
param(
    [Parameter(Mandatory = $true)][string]$BinaryPath,
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [string]$TaskName = "BotHeart-Node-Agent"
)

$ErrorActionPreference = "Stop"
$bin = (Resolve-Path $BinaryPath).Path
$cfg = (Resolve-Path $ConfigPath).Path

& $bin -config $cfg -validate
if ($LASTEXITCODE -ne 0) {
    throw "node.json 配置校验失败，已中止安装。"
}

$action = New-ScheduledTaskAction -Execute $bin -Argument "-config `"$cfg`"" -WorkingDirectory (Split-Path $cfg -Parent)
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "[OK] 已注册并启动静默节点任务：$TaskName ($bin)" -ForegroundColor Green
