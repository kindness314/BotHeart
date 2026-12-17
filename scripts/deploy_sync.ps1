<#
.SYNOPSIS
    Sync changed BotHeart files to Cloud Docker container and/or Fedora relay host with SHA-256 verification.
.DESCRIPTION
    Fast single-stream tar + single-roundtrip batch SHA-256 verifier.
    Never hardcode private IPs or tokens in this script; pass via parameters or environment variables:
      BOTHEART_DEPLOY_CLOUD_HOST    e.g. root@<cloud-tailscale-ip>
      BOTHEART_DEPLOY_CLOUD_DIR     e.g. /home/botheart/botheart
      BOTHEART_DEPLOY_CONTAINER     default: botheart
      BOTHEART_DEPLOY_FEDORA_HOST    e.g. user@<fedora-tailscale-ip>
      BOTHEART_DEPLOY_FEDORA_KEY     e.g. C:\Users\<user>\.ssh\botheart_fedora
      BOTHEART_DEPLOY_FEDORA_DIR     e.g. /home/<user>/.local/lib/botheart-automation
      BOTHEART_DEPLOY_FEDORA_YSU_DIR e.g. /home/<user>/.local/lib/botheart-ysu
#>
[CmdletBinding()]
param(
    [string]$CloudHost = $env:BOTHEART_DEPLOY_CLOUD_HOST,
    [string]$CloudDir = $(if ($env:BOTHEART_DEPLOY_CLOUD_DIR) { $env:BOTHEART_DEPLOY_CLOUD_DIR } else { "/home/botheart/botheart" }),
    [string]$Container = $(if ($env:BOTHEART_DEPLOY_CONTAINER) { $env:BOTHEART_DEPLOY_CONTAINER } else { "botheart" }),
    [string]$FedoraHost = $env:BOTHEART_DEPLOY_FEDORA_HOST,
    [string]$FedoraKey = $env:BOTHEART_DEPLOY_FEDORA_KEY,
    [string]$FedoraDir = $env:BOTHEART_DEPLOY_FEDORA_DIR,
    [string]$FedoraYsuDir = $env:BOTHEART_DEPLOY_FEDORA_YSU_DIR,
    [string]$SinceRef = "HEAD~1",
    [switch]$RebuildImage,
    [switch]$Isolated = ($env:BOTHEART_DEPLOY_ISOLATED -in @("1", "true", "yes")),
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
    if ($FedoraYsuDir -and $FedoraYsuDir -notmatch '^/[A-Za-z0-9_./-]+$') { throw "Invalid FedoraYsuDir: $FedoraYsuDir" }
    if ($FedoraKey -and ($FedoraKey -match '^-' -or -not (Test-Path -LiteralPath $FedoraKey -PathType Leaf))) {
        throw "Invalid FedoraKey path: $FedoraKey"
    }

    $diffPaths = @("botheart/")
    if ($RebuildImage) {
        $diffPaths += "docker/"
    }
    $changed = @(git -c core.quotepath=false diff --no-renames --name-only --diff-filter=AM $SinceRef HEAD -- @diffPaths | Where-Object { $_ })
    if ($LASTEXITCODE -ne 0) { throw "git diff (AM) failed for ref '$SinceRef'" }
    $deleted = @(git -c core.quotepath=false diff --no-renames --name-only --diff-filter=D $SinceRef HEAD -- @diffPaths | Where-Object { $_ })
    if ($LASTEXITCODE -ne 0) { throw "git diff (D) failed for ref '$SinceRef'" }
    if ($changed.Count -eq 0 -and $deleted.Count -eq 0) {
        Write-Host "No changed or deleted files in ($($diffPaths -join ', ')) since $SinceRef."
        return
    }
    $appChanged = @($changed | Where-Object { $_ -like "botheart/*" })
    $appDeleted = @($deleted | Where-Object { $_ -like "botheart/*" })
    if ($changed.Count -gt 0) {
        Write-Host "Files to sync/verify ($($changed.Count)):"
        $changed | ForEach-Object { Write-Host "  + $_" }
    }
    if ($deleted.Count -gt 0) {
        Write-Host "Files to remove ($($deleted.Count)):"
        $deleted | ForEach-Object { Write-Host "  - $_" }
    }
    $localHashes = Get-LocalHashes $changed

    if ($CloudHost) {
        $cleanCloudDir = $CloudDir.TrimEnd("/")
        $qCloudDir = Quote-Sh $cleanCloudDir
        $qContainer = Quote-Sh $Container
        $tarPath = Join-Path $env:TEMP ("bh-cloud-" + [guid]::NewGuid().ToString("N") + ".tar")
        try {
            if (-not $VerifyOnly) {
                $cloudSteps = @("set -e")
                if ($changed.Count -gt 0) {
                    & tar -cf $tarPath -- @changed
                    if ($LASTEXITCODE -ne 0) { throw "tar create failed" }
                    $remoteTar = "/tmp/bh-sync-" + [guid]::NewGuid().ToString("N") + ".tar"
                    $qRemoteTar = Quote-Sh $remoteTar
                    scp -q -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -- $tarPath "${CloudHost}:${remoteTar}"
                    if ($LASTEXITCODE -ne 0) { throw "scp cloud tar failed" }
                    $cloudSteps += "trap 'rm -f $remoteTar' EXIT"
                    $cloudSteps += "tar -xf $qRemoteTar -C $qCloudDir"
                    if (-not $RebuildImage) {
                        $cloudSteps += "docker exec -i $qContainer tar -xf - -C /app < $qRemoteTar"
                    }
                }
                if ($deleted.Count -gt 0) {
                    $delHost = ($deleted | ForEach-Object { Quote-Sh "$cleanCloudDir/$_" }) -join " "
                    $cloudSteps += "rm -f -- $delHost"
                    if (-not $RebuildImage) {
                        $delCtr = ($deleted | ForEach-Object { Quote-Sh "/app/$_" }) -join " "
                        $cloudSteps += "docker exec $qContainer rm -f -- $delCtr"
                    }
                }
                if ($RebuildImage) {
                    if ($Isolated) {
                        $composeArgs = "-f docker-compose.yml -f docker-compose.isolated.yml"
                        # 隔离重建前校验合并配置、重建后核验实际容器均严禁为 privileged: true（R3-P0-1）
                        $privCheckAwk = '/^  botheart:/{f=1} f && /^  [a-zA-Z0-9_-]+:/ && !/^  botheart:/{f=0} f && /privileged: true/{exit 1}'
                        $privGuard = Quote-Sh ("docker compose -f docker-compose.yml -f docker-compose.isolated.yml config | awk " + (Quote-Sh $privCheckAwk))
                        $postVerify = Quote-Sh 'priv=$(docker inspect -f {{.HostConfig.Privileged}} $1 2>/dev/null || true); [ x$priv = xfalse ] || { echo REFUSE_REBUILT_CONTAINER_PRIVILEGED >&2; exit 2; }'
                        $cloudSteps += "cd $qCloudDir/docker && sh -c $privGuard && docker compose $composeArgs up -d --build && sh -c $postVerify _ $qContainer"
                    } else {
                        # 防御：若远端容器当前以非特权隔离模式运行，拒绝未带 -Isolated 的单文件重建静默退回特权模式（R3-P0-1）
                        $detectScript = Quote-Sh 'priv=$(docker inspect -f {{.HostConfig.Privileged}} $1 2>/dev/null || true); if [ x$priv = xfalse ]; then echo REFUSE_NON_PRIVILEGED_DOWNGRADE >&2; exit 2; fi'
                        $cloudSteps += "sh -c $detectScript _ $qContainer"
                        $cloudSteps += "cd $qCloudDir/docker && docker compose up -d --build $qContainer"
                    }
                } else {
                    $cloudSteps += "docker restart $qContainer >/dev/null"
                }
                $remoteCmd = $cloudSteps -join "; "
                ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -- $CloudHost $remoteCmd
                if ($LASTEXITCODE -ne 0) { throw "cloud unpack/restart failed" }
                if (-not $RebuildImage) {
                    Write-Host "Note: Hot-synced to container writable layer; run with -RebuildImage before recreating container."
                }
            }
            if ($appChanged.Count -gt 0) {
                $remotePaths = ($appChanged | ForEach-Object { Quote-Sh "/app/$_" }) -join " "
                $remoteLines = @(ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -- $CloudHost "docker exec $qContainer sha256sum $remotePaths")
                if ($LASTEXITCODE -ne 0) { throw "cloud sha256sum failed" }
                $remoteMap = Parse-RemoteHashes $remoteLines "/app/"
                $mismatches = 0
                foreach ($f in $appChanged) {
                    if ($remoteMap[$f] -ne $localHashes[$f]) {
                        Write-Warning "CLOUD MISMATCH: $f (local=$($localHashes[$f]) remote=$($remoteMap[$f]))"
                        $mismatches++
                    }
                }
                if ($mismatches -gt 0) { throw "Cloud SHA-256 verification failed ($mismatches mismatches)" }
                Write-Host "Cloud SHA-256 OK ($($appChanged.Count)/$($appChanged.Count))."
            }
            if ($appDeleted.Count -gt 0) {
                $delCheck = ($appDeleted | ForEach-Object { Quote-Sh "/app/$_" }) -join " "
                $delPy = Quote-Sh 'import os,sys; sys.exit(1 if any(os.path.exists(p) for p in sys.argv[1:]) else 0)'
                ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -- $CloudHost "docker exec $qContainer /opt/venv/bin/python -c $delPy $delCheck"
                if ($LASTEXITCODE -ne 0) { throw "Cloud deletion verification failed" }
                Write-Host "Cloud deletion OK ($($appDeleted.Count) removed)."
            }
        } finally {
            Remove-Item -Force -ErrorAction SilentlyContinue $tarPath
        }
    }

    function Sync-FedoraGroup(
        [string]$Label,
        [string]$TargetDir,
        [string[]]$AddFiles,
        [string[]]$DelFiles,
        [string[]]$Services
    ) {
        if ($AddFiles.Count -eq 0 -and $DelFiles.Count -eq 0) { return }
        if (-not $TargetDir) {
            throw "Fedora $Label files changed but target directory is not configured."
        }
        $cleanTarget = $TargetDir.TrimEnd("/")
        $qTarget = Quote-Sh $cleanTarget
        $sshOpts = @("-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=yes")
        if ($FedoraKey) { $sshOpts += @("-i", $FedoraKey) }
        $ftPath = Join-Path $env:TEMP ("bh-fedora-" + $Label + "-" + [guid]::NewGuid().ToString("N") + ".tar")
        try {
            if (-not $VerifyOnly) {
                $qServices = ($Services | ForEach-Object { Quote-Sh $_ }) -join " "
                $remoteParts = @('set -e; dest_dir="$1"')
                $posArgs = @($qTarget)
                if ($AddFiles.Count -gt 0) {
                    & tar -cf $ftPath -- @AddFiles
                    if ($LASTEXITCODE -ne 0) { throw "fedora $Label tar create failed" }
                    $fRemoteTar = "/tmp/bh-fedora-$Label-" + [guid]::NewGuid().ToString("N") + ".tar"
                    $qFRemoteTar = Quote-Sh $fRemoteTar
                    scp -q @sshOpts -- $ftPath "${FedoraHost}:${fRemoteTar}"
                    if ($LASTEXITCODE -ne 0) { throw "scp fedora $Label tar failed" }
                    $remoteParts += 'tar_path="$2"; cleanup() { rm -f "$tar_path"; }; trap cleanup EXIT; tar -xf "$tar_path" -C "$dest_dir"'
                    $posArgs += $qFRemoteTar
                }
                if ($DelFiles.Count -gt 0) {
                    $delList = ($DelFiles | ForEach-Object { Quote-Sh "$cleanTarget/$_" }) -join " "
                    $remoteParts += "rm -f -- $delList"
                }
                foreach ($svcSpec in $Services) {
                    if ($svcSpec -like "*|*") {
                        $alts = ($svcSpec -split '\|' | ForEach-Object { Quote-Sh $_ }) -join " "
                        $remoteParts += "u=''; for c in $alts; do if systemctl --user cat `$c >/dev/null 2>&1; then u=`$c; break; fi; done; [ x`$u != x ] && systemctl --user restart `$u && systemctl --user is-active `$u"
                    } else {
                        $qSvc = Quote-Sh $svcSpec
                        $remoteParts += "systemctl --user restart $qSvc"
                        $remoteParts += "systemctl --user is-active $qSvc"
                    }
                }
                $fedoraScript = $remoteParts -join "; "
                $argStr = $posArgs -join " "
                ssh @sshOpts -- $FedoraHost "sh -c $(Quote-Sh $fedoraScript) _ $argStr"
                if ($LASTEXITCODE -ne 0) { throw "fedora $Label unpack/restart failed" }
            }
            if ($AddFiles.Count -gt 0) {
                $fRemotePaths = ($AddFiles | ForEach-Object { Quote-Sh "$cleanTarget/$_" }) -join " "
                $fLines = @(ssh @sshOpts -- $FedoraHost "sha256sum $fRemotePaths")
                if ($LASTEXITCODE -ne 0) { throw "fedora $Label sha256sum failed" }
                $fMap = Parse-RemoteHashes $fLines "$cleanTarget/"
                $fm = 0
                foreach ($f in $AddFiles) {
                    if ($fMap[$f] -ne $localHashes[$f]) {
                        Write-Warning "FEDORA $Label MISMATCH: $f (local=$($localHashes[$f]) remote=$($fMap[$f]))"
                        $fm++
                    }
                }
                if ($fm -gt 0) { throw "Fedora $Label SHA-256 verification failed ($fm mismatches)" }
                Write-Host "Fedora $Label SHA-256 OK ($($AddFiles.Count)/$($AddFiles.Count))."
            }
            if ($DelFiles.Count -gt 0) {
                $fDelCheck = ($DelFiles | ForEach-Object { Quote-Sh "$cleanTarget/$_" }) -join " "
                $fDelPy = Quote-Sh 'import os,sys; sys.exit(1 if any(os.path.exists(p) for p in sys.argv[1:]) else 0)'
                ssh @sshOpts -- $FedoraHost "python3 -c $fDelPy $fDelCheck"
                if ($LASTEXITCODE -ne 0) { throw "Fedora $Label deletion verification failed" }
                Write-Host "Fedora $Label deletion OK ($($DelFiles.Count) removed)."
            }
        } finally {
            Remove-Item -Force -ErrorAction SilentlyContinue $ftPath
        }
    }

    if ($FedoraHost) {
        $autoChanged = @($changed | Where-Object { $_ -match "^botheart/(douyin_|anyrouter_)" })
        $autoDeleted = @($deleted | Where-Object { $_ -match "^botheart/(douyin_|anyrouter_)" })
        if ($autoChanged.Count -gt 0 -or $autoDeleted.Count -gt 0) {
            Sync-FedoraGroup -Label "automation" -TargetDir $FedoraDir -AddFiles $autoChanged -DelFiles $autoDeleted -Services @("botheart-douyin-relay.service|botheart-douyin-recovery.service", "botheart-anyrouter-relay.service")
        }

        $ysuChanged = @($changed | Where-Object { $_ -match "^botheart/ysu/" })
        $ysuDeleted = @($deleted | Where-Object { $_ -match "^botheart/ysu/" })
        if ($ysuChanged.Count -gt 0 -or $ysuDeleted.Count -gt 0) {
            $resolvedYsuDir = $FedoraYsuDir
            if (-not $resolvedYsuDir -and $FedoraDir) {
                $parentDir = ($FedoraDir.TrimEnd("/") -replace '/[^/]+$', '')
                if ($parentDir) { $resolvedYsuDir = "$parentDir/botheart-ysu" }
            }
            Sync-FedoraGroup -Label "ysu" -TargetDir $resolvedYsuDir -AddFiles $ysuChanged -DelFiles $ysuDeleted -Services @("botheart-ysu-relay.service")
        }
    }
} finally {
    Pop-Location
}
