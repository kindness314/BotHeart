<#
.SYNOPSIS
    Sync changed BotHeart files to Cloud Docker container and/or Fedora relay host with SHA-256 verification.
.DESCRIPTION
    Parameterized deployment verifier to prevent drift between local repo, Cloud container, and Fedora automation lib.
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

function Get-LocalSha256([string]$RelPath) {
    (Get-FileHash -Algorithm SHA256 -Path (Join-Path $RepoRoot $RelPath)).Hash.ToLowerInvariant()
}

try {
    $changed = @(git diff --name-only --diff-filter=AM $SinceRef HEAD -- botheart/ | Where-Object { $_ })
    if ($changed.Count -eq 0) {
        Write-Host "No changed botheart/ files since $SinceRef."
        return
    }
    Write-Host "Files to sync/verify ($($changed.Count)):"
    $changed | ForEach-Object { Write-Host "  - $_" }

    if ($CloudHost) {
        if (-not $VerifyOnly) {
            foreach ($f in $changed) {
                $remoteDir = "$CloudDir/" + ([System.IO.Path]::GetDirectoryName($f) -replace "\\", "/")
                ssh -o ConnectTimeout=8 $CloudHost "mkdir -p '$remoteDir'" | Out-Null
                scp -q $f "${CloudHost}:$CloudDir/$f"
                ssh -o ConnectTimeout=8 $CloudHost "docker cp '$CloudDir/$f' '${Container}:/app/$f'" | Out-Null
            }
            Write-Host "Restarting Cloud container '$Container'..."
            ssh -o ConnectTimeout=8 $CloudHost "docker restart '$Container'" | Out-Null
        }
        Write-Host "Verifying SHA-256 inside Cloud container '$Container'..."
        $mismatches = 0
        foreach ($f in $changed) {
            $localHash = Get-LocalSha256 $f
            $remoteHash = (ssh -o ConnectTimeout=8 $CloudHost "docker exec '$Container' sha256sum '/app/$f' | awk '{print `$1}'").Trim().ToLowerInvariant()
            if ($localHash -ne $remoteHash) {
                Write-Warning "CLOUD MISMATCH: $f (local=$localHash remote=$remoteHash)"
                $mismatches++
            }
        }
        if ($mismatches -gt 0) { throw "Cloud SHA-256 verification failed ($mismatches mismatches)" }
        Write-Host "Cloud SHA-256 OK ($($changed.Count)/$($changed.Count))."
    }

    if ($FedoraHost -and $FedoraDir) {
        $fedoraFiles = @($changed | Where-Object { $_ -match "^botheart/(douyin_|anyrouter_)" })
        if ($fedoraFiles.Count -gt 0) {
            $sshOpts = @("-o", "ConnectTimeout=8")
            if ($FedoraKey) { $sshOpts += @("-i", $FedoraKey) }
            if (-not $VerifyOnly) {
                foreach ($f in $fedoraFiles) {
                    scp -q @sshOpts $f "${FedoraHost}:$FedoraDir/$f"
                }
                Write-Host "Restarting Fedora relay services..."
                ssh @sshOpts $FedoraHost "systemctl --user restart botheart-douyin-relay.service && systemctl --user is-active botheart-douyin-relay.service"
            }
            Write-Host "Verifying SHA-256 on Fedora..."
            $fm = 0
            foreach ($f in $fedoraFiles) {
                $localHash = Get-LocalSha256 $f
                $remoteHash = (ssh @sshOpts $FedoraHost "sha256sum '$FedoraDir/$f' | awk '{print `$1}'").Trim().ToLowerInvariant()
                if ($localHash -ne $remoteHash) {
                    Write-Warning "FEDORA MISMATCH: $f (local=$localHash remote=$remoteHash)"
                    $fm++
                }
            }
            if ($fm -gt 0) { throw "Fedora SHA-256 verification failed ($fm mismatches)" }
            Write-Host "Fedora SHA-256 OK ($($fedoraFiles.Count)/$($fedoraFiles.Count))."
        }
    }
} finally {
    Pop-Location
}
