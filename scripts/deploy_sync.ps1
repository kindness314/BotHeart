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

function Quote-Sh([string]$s) {
    # 不含双引号的 POSIX 单引号转义，避免 Windows PowerShell 5.1 向原生 ssh.exe 传参时剥离双引号
    return "'" + ($s -replace "'", "'\''") + "'"
}

try {
    if ($SinceRef -match '^-' -or $SinceRef -match '\s') { throw "Invalid SinceRef: $SinceRef" }
    if ($Container -notmatch '^[A-Za-z0-9_.-]+$') { throw "Invalid Container name: $Container" }
    if ($CloudHost -and $CloudHost -notmatch '^[A-Za-z0-9][A-Za-z0-9._:@-]*$') { throw "Invalid CloudHost: $CloudHost" }
    if ($CloudDir -and $CloudDir -notmatch '^/[A-Za-z0-9_./-]+$') { throw "Invalid CloudDir: $CloudDir" }
    if ($FedoraHost -and $FedoraHost -notmatch '^[A-Za-z0-9][A-Za-z0-9._:@-]*$') { throw "Invalid FedoraHost: $FedoraHost" }
    if ($FedoraDir -and $FedoraDir -notmatch '^/[A-Za-z0-9_./-]+$') { throw "Invalid FedoraDir: $FedoraDir" }
    if ($FedoraKey -and ($FedoraKey -match '^-' -or -not (Test-Path -LiteralPath $FedoraKey -PathType Leaf))) {
        throw "Invalid FedoraKey path: $FedoraKey"
    }

    $changed = @(git -c core.quotepath=false diff --name-only --diff-filter=AM $SinceRef HEAD -- botheart/ | Where-Object { $_ })
    if ($changed.Count -eq 0) {
        Write-Host "No changed botheart/ files since $SinceRef."
        return
    }
    Write-Host "Files to sync/verify ($($changed.Count)):"
    $changed | ForEach-Object { Write-Host "  - $_" }
    $localHashes = Get-LocalHashes $changed

    if ($CloudHost) {
        $cleanCloudDir = $CloudDir.TrimEnd("/")
        $qCloudDir = Quote-Sh $cleanCloudDir
        $qContainer = Quote-Sh $Container
        $tarPath = Join-Path $env:TEMP ("bh-cloud-" + [guid]::NewGuid().ToString("N") + ".tar")
        try {
            if (-not $VerifyOnly) {
                & tar -cf $tarPath -- @changed
                if ($LASTEXITCODE -ne 0) { throw "tar create failed" }
                $remoteTar = "/tmp/bh-sync-" + [guid]::NewGuid().ToString("N") + ".tar"
                $qRemoteTar = Quote-Sh $remoteTar
                scp -q -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -- $tarPath "${CloudHost}:${remoteTar}"
                if ($LASTEXITCODE -ne 0) { throw "scp cloud tar failed" }
                $remoteCmd = "set -e; trap 'rm -f $remoteTar' EXIT; tar -xf $qRemoteTar -C $qCloudDir; docker exec -i $qContainer tar -xf - -C /app < $qRemoteTar; docker restart $qContainer >/dev/null"
                ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -- $CloudHost $remoteCmd
                if ($LASTEXITCODE -ne 0) { throw "cloud unpack/restart failed" }
            }
            $remotePaths = ($changed | ForEach-Object { Quote-Sh "/app/$_" }) -join " "
            $remoteLines = @(ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -- $CloudHost "docker exec $qContainer sha256sum $remotePaths")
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
        $cleanFedoraDir = $FedoraDir.TrimEnd("/")
        $qFedoraDir = Quote-Sh $cleanFedoraDir
        $fedoraFiles = @($changed | Where-Object { $_ -match "^botheart/(douyin_|anyrouter_)" })
        if ($fedoraFiles.Count -gt 0) {
            $sshOpts = @("-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=yes")
            if ($FedoraKey) { $sshOpts += @("-i", $FedoraKey) }
            $ftPath = Join-Path $env:TEMP ("bh-fedora-" + [guid]::NewGuid().ToString("N") + ".tar")
            try {
                if (-not $VerifyOnly) {
                    & tar -cf $ftPath -- @fedoraFiles
                    if ($LASTEXITCODE -ne 0) { throw "fedora tar create failed" }
                    $fRemoteTar = "/tmp/bh-fedora-sync-" + [guid]::NewGuid().ToString("N") + ".tar"
                    $qFRemoteTar = Quote-Sh $fRemoteTar
                    scp -q @sshOpts -- $ftPath "${FedoraHost}:${fRemoteTar}"
                    if ($LASTEXITCODE -ne 0) { throw "scp fedora tar failed" }
                    # 通过位置参数传入远端路径，彻底避免单引号嵌套与 fish login shell 语法差异
                    $fedoraScript = 'set -e; tar_path="$1"; dest_dir="$2"; cleanup() { rm -f "$tar_path"; }; trap cleanup EXIT; tar -xf "$tar_path" -C "$dest_dir"; systemctl --user restart botheart-douyin-relay.service botheart-anyrouter-relay.service; systemctl --user is-active botheart-douyin-relay.service botheart-anyrouter-relay.service'
                    ssh @sshOpts -- $FedoraHost "sh -c $(Quote-Sh $fedoraScript) _ $qFRemoteTar $qFedoraDir"
                    if ($LASTEXITCODE -ne 0) { throw "fedora unpack/restart failed" }
                }
                $fRemotePaths = ($fedoraFiles | ForEach-Object { Quote-Sh "$cleanFedoraDir/$_" }) -join " "
                $fLines = @(ssh @sshOpts -- $FedoraHost "sha256sum $fRemotePaths")
                if ($LASTEXITCODE -ne 0) { throw "fedora sha256sum failed" }
                $fMap = Parse-RemoteHashes $fLines "$cleanFedoraDir/"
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
