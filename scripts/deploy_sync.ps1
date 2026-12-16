<#
.SYNOPSIS
    Sync changed BotHeart files to Cloud Docker container and/or Fedora relay host with SHA-256 verification.
.DESCRIPTION
    Fast single-stream tar + single-roundtrip batch SHA-256 verifier.
    Never hardcode private IPs or tokens in this script; pass via parameters or environment variables:
      BOTHEART_DEPLOY_CLOUD_HOST    e.g. root@<cloud-tailscale-ip>
      BOTHEART_DEPLOY_CLOUD_DIR     e.g. /home/botheart/botheart
      BOTHEART_DEPLOY_CONTAINER     default: botheart
      BOTHEART_DEPLOY_FEDORA_HOST   e.g. user@<fedora-tailscale-ip>
      BOTHEART_DEPLOY_FEDORA_KEY    e.g. C:\Users\<user>\.ssh\botheart_fedora
      BOTHEART_DEPLOY_FEDORA_DIR    e.g. /home/<user>/.local/lib/botheart-automation
#>
[CmdletBinding()]
param(
    [string]$CloudHost = $env:BOTHEART_DEPLOY_CLOUD_HOST,
    [string]$CloudDir = $(if ($env:BOTHEART_DEPLOY_CLOUD_DIR) { $env:BOTHEART_DEPLOY_CLOUD_DIR } else { "/home/botheart/botheart" }),
    [string]$Container = $(if ($env:BOTHEART_DEPLOY_CONTAINER) { $env:BOTHEART_DEPLOY_CONTAINER } else { "botheart" }),
    [string]$FedoraHost = $env:BOTHEART_DEPLOY_FEDORA_HOST,
    [string]$FedoraKey = $env:BOTHEART_DEPLOY_FEDORA_KEY,
    [string]$FedoraDir = $env:BOTHEART_DEPLOY_FEDORA_DIR,
    [string]$SinceRef = "HEAD~1",
    [switch]$VerifyOnly
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Push-Location $RepoRoot

function Get-LocalHashes([string[]]$RelPaths) {
    $map = @{}
    foreach ($p in $RelPaths) {
        $map[$p] = (Get-FileHash -Algorithm SHA256 -Path (Join-Path $RepoRoot $p)).Hash.ToLowerInvariant()
    }
    return $map
}

function Parse-RemoteHashes([string[]]$Lines, [string]$StripPrefix) {
    $map = @{}
    foreach ($line in $Lines) {
        if ($line -match "^([0-9a-fA-F]{64})\s+(.+)$") {
            $h = $matches[1].ToLowerInvariant()
            $p = $matches[2].Trim()
            if ($StripPrefix -and $p.StartsWith($StripPrefix)) {
                $p = $p.Substring($StripPrefix.Length).TrimStart("/")
            }
            $map[$p] = $h
        }
    }
    return $map
}

try {
    $changed = @(git diff --name-only --diff-filter=AM $SinceRef HEAD -- botheart/ | Where-Object { $_ })
    if ($changed.Count -eq 0) {
        Write-Host "No changed botheart/ files since $SinceRef."
        return
    }
    Write-Host "Files to sync/verify ($($changed.Count)):"
    $changed | ForEach-Object { Write-Host "  - $_" }
    $localHashes = Get-LocalHashes $changed

    if ($CloudHost) {
        $tarPath = Join-Path $env:TEMP ("bh-cloud-" + [guid]::NewGuid().ToString("N") + ".tar")
        try {
            if (-not $VerifyOnly) {
                & tar -cf $tarPath -- @changed
                if ($LASTEXITCODE -ne 0) { throw "tar create failed" }
                scp -q -o ConnectTimeout=8 $tarPath "${CloudHost}:/tmp/bh-sync.tar"
                if ($LASTEXITCODE -ne 0) { throw "scp cloud tar failed" }
                $remoteCmd = "set -e; tar -xf /tmp/bh-sync.tar -C '$CloudDir'; docker cp /tmp/bh-sync.tar '${Container}:/tmp/bh-sync.tar'; docker exec '$Container' tar -xf /tmp/bh-sync.tar -C /app; docker exec '$Container' rm -f /tmp/bh-sync.tar; rm -f /tmp/bh-sync.tar; docker restart '$Container' >/dev/null"
                ssh -o ConnectTimeout=8 $CloudHost $remoteCmd
                if ($LASTEXITCODE -ne 0) { throw "cloud unpack/restart failed" }
            }
            $remotePaths = ($changed | ForEach-Object { "'/app/$_'" }) -join " "
            $remoteLines = @(ssh -o ConnectTimeout=8 $CloudHost "docker exec '$Container' sha256sum $remotePaths")
            if ($LASTEXITCODE -ne 0) { throw "cloud sha256sum failed" }
            $remoteMap = Parse-RemoteHashes $remoteLines "/app/"
            $mismatches = 0
            foreach ($f in $changed) {
                if ($remoteMap[$f] -ne $localHashes[$f]) {
                    Write-Warning "CLOUD MISMATCH: $f (local=$($localHashes[$f]) remote=$($remoteMap[$f]))"
                    $mismatches++
                }
            }
            if ($mismatches -gt 0) { throw "Cloud SHA-256 verification failed ($mismatches mismatches)" }
            Write-Host "Cloud SHA-256 OK ($($changed.Count)/$($changed.Count))."
        } finally {
            Remove-Item -Force -ErrorAction SilentlyContinue $tarPath
        }
    }

    if ($FedoraHost -and $FedoraDir) {
        $fedoraFiles = @($changed | Where-Object { $_ -match "^botheart/(douyin_|anyrouter_)" })
        if ($fedoraFiles.Count -gt 0) {
            $sshOpts = @("-o", "ConnectTimeout=8")
            if ($FedoraKey) { $sshOpts += @("-i", $FedoraKey) }
            $ftPath = Join-Path $env:TEMP ("bh-fedora-" + [guid]::NewGuid().ToString("N") + ".tar")
            try {
                if (-not $VerifyOnly) {
                    & tar -cf $ftPath -- @fedoraFiles
                    if ($LASTEXITCODE -ne 0) { throw "fedora tar create failed" }
                    scp -q @sshOpts $ftPath "${FedoraHost}:/tmp/bh-fedora-sync.tar"
                    if ($LASTEXITCODE -ne 0) { throw "scp fedora tar failed" }
                    ssh @sshOpts $FedoraHost "tar -xf /tmp/bh-fedora-sync.tar -C '$FedoraDir' && rm -f /tmp/bh-fedora-sync.tar && systemctl --user restart botheart-douyin-relay.service botheart-anyrouter-relay.service && systemctl --user is-active botheart-douyin-relay.service botheart-anyrouter-relay.service"
                    if ($LASTEXITCODE -ne 0) { throw "fedora unpack/restart failed" }
                }
                $fRemotePaths = ($fedoraFiles | ForEach-Object { "'$FedoraDir/$_'" }) -join " "
                $fLines = @(ssh @sshOpts $FedoraHost "sha256sum $fRemotePaths")
                if ($LASTEXITCODE -ne 0) { throw "fedora sha256sum failed" }
                $fMap = Parse-RemoteHashes $fLines "$FedoraDir/"
                $fm = 0
                foreach ($f in $fedoraFiles) {
                    if ($fMap[$f] -ne $localHashes[$f]) {
                        Write-Warning "FEDORA MISMATCH: $f (local=$($localHashes[$f]) remote=$($fMap[$f]))"
                        $fm++
                    }
                }
                if ($fm -gt 0) { throw "Fedora SHA-256 verification failed ($fm mismatches)" }
                Write-Host "Fedora SHA-256 OK ($($fedoraFiles.Count)/$($fedoraFiles.Count))."
            } finally {
                Remove-Item -Force -ErrorAction SilentlyContinue $ftPath
            }
        }
    }
} finally {
    Pop-Location
}
