[CmdletBinding()]
param(
    [string]$SshHost = 'botheart',
    [string]$SshConnectHost = '',
    [string]$SshHostKeyAlias = '',
    [string]$DirectUrl = ''
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'device-token.ps1')
$ssh = (Get-Command ssh -ErrorAction Stop).Source
# Capture only in this process; never echo the credential or store plaintext.
if ($SshHost -notmatch '^[A-Za-z0-9][A-Za-z0-9._:@-]*$') { throw "Invalid SshHost: $SshHost" }
if ($SshConnectHost -and $SshConnectHost -notmatch '^[A-Za-z0-9][A-Za-z0-9._:-]*$') { throw "Invalid SshConnectHost: $SshConnectHost" }
if ($SshHostKeyAlias -and $SshHostKeyAlias -notmatch '^[A-Za-z0-9][A-Za-z0-9._:-]*$') { throw "Invalid SshHostKeyAlias: $SshHostKeyAlias" }
$directBindingKey = ''
if (-not [string]::IsNullOrWhiteSpace($DirectUrl)) {
    $cleanDirect = $DirectUrl.Trim().TrimEnd('/')
    $parsedDirect = $null
    if (-not [Uri]::TryCreate($cleanDirect, [UriKind]::Absolute, [ref]$parsedDirect)) {
        throw "Invalid DirectUrl: $DirectUrl"
    }
    $scheme = $parsedDirect.Scheme.ToLowerInvariant()
    $hostLower = $parsedDirect.Host.ToLowerInvariant()
    $hasNoExtras = ([string]::IsNullOrEmpty($parsedDirect.UserInfo) -and [string]::IsNullOrEmpty($parsedDirect.Query) -and [string]::IsNullOrEmpty($parsedDirect.Fragment) -and ($parsedDirect.AbsolutePath -eq '/' -or [string]::IsNullOrEmpty($parsedDirect.AbsolutePath)))
    if (-not ($hasNoExtras -and ($scheme -eq 'https' -or ($scheme -eq 'http' -and ($hostLower -eq '127.0.0.1' -or $hostLower -eq 'localhost'))))) {
        throw "DirectUrl only allows bare https:// or loopback http://127.0.0.1 origin: $cleanDirect"
    }
    $directBindingKey = 'direct:' + $cleanDirect.ToLowerInvariant()
}
$remoteCode = 'from pathlib import Path; import urllib.request; from botheart.config import settings; tok=(settings.admin_token or "").strip(); p=Path(settings.data_dir)/"admin_token.txt"; tok=tok or (p.read_text(encoding="utf-8").strip() if p.is_file() else ""); assert tok; opener=urllib.request.build_opener(urllib.request.ProxyHandler({})); r=urllib.request.Request("http://127.0.0.1:8080/api/status",headers={"Authorization":"Bearer "+tok}); response=opener.open(r,timeout=10); assert response.status==200; print(tok)'
$remoteCommand = 'docker exec -i -w /app botheart /opt/venv/bin/python'
$sshArgs = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=yes')
if ($SshConnectHost) { $sshArgs += @('-o', "HostName=$SshConnectHost") }
if ($SshHostKeyAlias) { $sshArgs += @('-o', "HostKeyAlias=$SshHostKeyAlias") }
$sshArgs += @('--', $SshHost, $remoteCommand)
$received = @($remoteCode | & $ssh @sshArgs)
if ($LASTEXITCODE -ne 0 -or $received.Count -ne 1) { throw 'Cannot read and validate server token via SSH.' }
$token = ([string]$received[0]).Trim()
$tokenBindingKey = if ($directBindingKey) {
    $directBindingKey
} elseif ($SshConnectHost -or $SshHostKeyAlias) {
    "${SshHost}|${SshConnectHost}|${SshHostKeyAlias}"
} else {
    $SshHost
}
try {
    $path = Join-Path $PSScriptRoot '..\data\desktop-device-token.dat'
    Save-BotHeartDeviceToken -Path $path -SshHost $tokenBindingKey -Token $token
    $unlocked = Get-BotHeartDeviceToken -Path $path -SshHost $tokenBindingKey
    if ($unlocked -cne $token) { throw 'Device credential verification failed.' }
    Write-Output "BotHeart device bound ($tokenBindingKey). Server authentication and encrypted local unlock verified."
} finally {
    $token = $null
    $unlocked = $null
    $received = $null
}
