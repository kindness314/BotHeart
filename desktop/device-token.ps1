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
    $bindings = @{}
    if (Test-Path -LiteralPath $Path) {
        $prevPlain = $null
        try {
            if ((Get-Item -LiteralPath $Path).Length -le 32768) {
                $prevCipher = [Convert]::FromBase64String([IO.File]::ReadAllText($Path))
                $prevPlain = [Security.Cryptography.ProtectedData]::Unprotect($prevCipher, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
                $prev = [Text.Encoding]::UTF8.GetString($prevPlain) | ConvertFrom-Json
                if (@($prev.macs | Where-Object { $_ -cin $MacHashes }).Count -gt 0) {
                    if ($prev.version -eq 1 -and ($prev.server -is [string]) -and -not [string]::IsNullOrWhiteSpace($prev.server) -and ($prev.token -is [string]) -and $prev.token -match '^[\x21-\x7e]{1,4096}$') {
                        $bindings[$prev.server] = $prev.token
                    } elseif ($prev.version -eq 2 -and $null -ne $prev.bindings) {
                        foreach ($prop in $prev.bindings.PSObject.Properties) {
                            if (-not [string]::IsNullOrWhiteSpace($prop.Name) -and ($prop.Value -is [string]) -and $prop.Value -match '^[\x21-\x7e]{1,4096}$') {
                                $bindings[$prop.Name] = $prop.Value
                            }
                        }
                    }
                }
            }
        } catch {
            # Existing file unreadable or corrupted; replace cleanly with new binding.
        } finally {
            if ($null -ne $prevPlain) { [Array]::Clear($prevPlain, 0, $prevPlain.Length) }
        }
    }
    $bindings[$SshHost] = $Token
    $payload = @{ version = 2; macs = @($MacHashes); bindings = $bindings } | ConvertTo-Json -Compress -Depth 4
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
    if ($MacHashes.Count -eq 0 -or [string]::IsNullOrWhiteSpace($SshHost) -or -not (Test-Path -LiteralPath $Path)) { return '' }
    $plain = $null
    try {
        if ((Get-Item -LiteralPath $Path).Length -gt 32768) { return '' }
        $cipher = [Convert]::FromBase64String([IO.File]::ReadAllText($Path))
        $plain = [Security.Cryptography.ProtectedData]::Unprotect($cipher, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        $record = [Text.Encoding]::UTF8.GetString($plain) | ConvertFrom-Json
        if (-not @($record.macs | Where-Object { $_ -cin $MacHashes }).Count) { return '' }
        $matched = ''
        if ($record.version -eq 1) {
            if ($record.server -ceq $SshHost -and ($record.token -is [string])) {
                $matched = $record.token
            }
        } elseif ($record.version -eq 2 -and $null -ne $record.bindings) {
            foreach ($prop in $record.bindings.PSObject.Properties) {
                if ($prop.Name -ceq $SshHost -and ($prop.Value -is [string])) {
                    $matched = $prop.Value
                    break
                }
            }
        }
        if ($matched -notmatch '^[\x21-\x7e]{1,4096}$') { return '' }
        return $matched
    } catch {
        Write-Warning 'BotHeart device credential cannot be unlocked; manual authentication is required.'
        return ''
    } finally {
        if ($null -ne $plain) { [Array]::Clear($plain, 0, $plain.Length) }
    }
}
