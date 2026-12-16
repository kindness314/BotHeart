[CmdletBinding()]
param([string]$SshHost = 'botheart')
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'device-token.ps1')
$ssh = (Get-Command ssh -ErrorAction Stop).Source
# Capture only in this process; never echo the credential or store plaintext.
if ($SshHost -notmatch '^[A-Za-z0-9][A-Za-z0-9._:@-]*$') { throw "Invalid SshHost: $SshHost" }
$remoteCode = 'import urllib.request; from botheart.config import settings; opener=urllib.request.build_opener(urllib.request.ProxyHandler({})); r=urllib.request.Request("http://127.0.0.1:8080/api/status",headers={"Authorization":"Bearer "+settings.admin_token}); response=opener.open(r,timeout=10); assert response.status==200; print(settings.admin_token)'
$remoteCommand = 'docker exec -i -w /app botheart /opt/venv/bin/python'
$received = @($remoteCode | & $ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes -- $SshHost $remoteCommand)
if ($LASTEXITCODE -ne 0 -or $received.Count -ne 1) { throw 'Cannot read and validate server token via SSH.' }
$token = ([string]$received[0]).Trim()
try {
    $path = Join-Path $PSScriptRoot '..\data\desktop-device-token.dat'
    Save-BotHeartDeviceToken -Path $path -SshHost $SshHost -Token $token
    $unlocked = Get-BotHeartDeviceToken -Path $path -SshHost $SshHost
    if ($unlocked -cne $token) { throw 'Device credential verification failed.' }
    Write-Output 'BotHeart device bound. Server authentication and encrypted local unlock verified.'
} finally {
    $token = $null
    $unlocked = $null
    $received = $null
}
