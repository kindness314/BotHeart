# Local device matching is a convenience gate; the server still validates its token.
Add-Type -AssemblyName System.Security

function Get-BotHeartMacHashes {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $addresses = [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object {
            $_.NetworkInterfaceType -in @([Net.NetworkInformation.NetworkInterfaceType]::Ethernet, [Net.NetworkInformation.NetworkInterfaceType]::Wireless80211) -and
            $_.Description -notmatch 'Virtual|Hyper-V|VMware|VirtualBox|TAP|TUN|VPN|WSL'
        } | ForEach-Object { $_.GetPhysicalAddress().ToString().ToUpperInvariant() } | Where-Object {
            $_ -match '^[0-9A-F]{12}$' -and $_ -ne '000000000000'
        } | Sort-Object -Unique
        foreach ($address in $addresses) {
            $bytes = [Text.Encoding]::UTF8.GetBytes('BotHeart-device-v1:' + $address)
            ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '').ToLowerInvariant()
        }
    } finally { $sha.Dispose() }
}

function Save-BotHeartDeviceToken {
    param([string]$Path, [string]$SshHost, [string]$Token, [string[]]$MacHashes = @(Get-BotHeartMacHashes))
    if ($MacHashes.Count -eq 0 -or [string]::IsNullOrWhiteSpace($SshHost) -or $Token -notmatch '^[\x21-\x7e]{1,4096}$') {
        throw 'Cannot bind token: missing device identity or invalid credential.'
    }
    $payload = @{ version = 1; server = $SshHost; macs = @($MacHashes); token = $Token } | ConvertTo-Json -Compress
    $plain = [Text.Encoding]::UTF8.GetBytes($payload)
    try {
        $cipher = [Security.Cryptography.ProtectedData]::Protect($plain, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        $parent = Split-Path -Parent $Path
        [IO.Directory]::CreateDirectory($parent) | Out-Null
        $temporary = Join-Path $parent ([guid]::NewGuid().ToString('N') + '.tmp')
        try {
            [IO.File]::WriteAllText($temporary, [Convert]::ToBase64String($cipher), [Text.Encoding]::ASCII)
            Move-Item -LiteralPath $temporary -Destination $Path -Force
        } finally {
            if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force }
        }
    } finally { [Array]::Clear($plain, 0, $plain.Length) }
}

function Get-BotHeartDeviceToken {
    param([string]$Path, [string]$SshHost, [string[]]$MacHashes = @(Get-BotHeartMacHashes))
    if ($MacHashes.Count -eq 0 -or -not (Test-Path -LiteralPath $Path)) { return '' }
    $plain = $null
    try {
        if ((Get-Item -LiteralPath $Path).Length -gt 32768) { return '' }
        $cipher = [Convert]::FromBase64String([IO.File]::ReadAllText($Path))
        $plain = [Security.Cryptography.ProtectedData]::Unprotect($cipher, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        $record = [Text.Encoding]::UTF8.GetString($plain) | ConvertFrom-Json
        if ($record.version -ne 1 -or $record.server -cne $SshHost) { return '' }
        if (-not @($record.macs | Where-Object { $_ -cin $MacHashes }).Count) { return '' }
        if ($record.token -isnot [string] -or $record.token -notmatch '^[\x21-\x7e]{1,4096}$') { return '' }
        return $record.token
    } catch {
        Write-Warning 'BotHeart device credential cannot be unlocked; manual authentication is required.'
        return ''
    } finally {
        if ($null -ne $plain) { [Array]::Clear($plain, 0, $plain.Length) }
    }
}
