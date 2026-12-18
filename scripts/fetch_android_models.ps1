<#
.SYNOPSIS
    Verify (and optionally verify/sync) BotHeart Android offline voice models & Sherpa-ONNX AAR against client/models.sha256.
.EXAMPLE
    pwsh -File scripts/fetch_android_models.ps1 -VerifyOnly
    pwsh -File scripts/fetch_android_models.ps1 -MirrorBaseUrl "https://your-mirror.example/botheart-models"
#>
param(
    [switch]$VerifyOnly,
    [string]$MirrorBaseUrl = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$ClientDir = Join-Path $RepoRoot "client"
$Manifest = Join-Path $ClientDir "models.sha256"

if (-not (Test-Path $Manifest)) {
    throw "Missing checksum manifest: $Manifest"
}

$entries = Get-Content $Manifest | Where-Object { $_ -and -not $_.TrimStart().StartsWith("#") }
$okCount = 0
$missing = @()
$mismatch = @()

foreach ($line in $entries) {
    $parts = $line.Trim() -split "\s+", 2
    if ($parts.Count -ne 2) { continue }
    $expected = $parts[0].ToLowerInvariant()
    $relPath = $parts[1].Trim()
    $target = Join-Path $ClientDir ($relPath -replace "/", [IO.Path]::DirectorySeparatorChar)

    if (-not (Test-Path $target)) {
        if (-not $VerifyOnly -and $MirrorBaseUrl) {
            $parent = Split-Path -Parent $target
            if (-not (Test-Path $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
            $url = $MirrorBaseUrl.TrimEnd("/") + "/" + $relPath
            Write-Host "[DOWNLOAD] $url -> $relPath"
            Invoke-WebRequest -Uri $url -OutFile $target -UseBasicParsing
        } else {
            $missing += $relPath
            Write-Warning "[MISSING] $relPath"
            continue
        }
    }

    $actual = (Get-FileHash -Path $target -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        $mismatch += "$relPath (expected=$expected actual=$actual)"
        Write-Warning "[MISMATCH] $relPath"
    } else {
        $okCount++
        Write-Host "[OK] $relPath"
    }
}

Write-Host ""
Write-Host "Summary: $okCount/$($entries.Count) verified."
if ($missing.Count -gt 0 -or $mismatch.Count -gt 0) {
    if ($missing.Count -gt 0) {
        Write-Host "Missing files (provide -MirrorBaseUrl or copy from release bundle):"
        $missing | ForEach-Object { Write-Host "  - $_" }
    }
    if ($mismatch.Count -gt 0) {
        Write-Host "Checksum mismatches:"
        $mismatch | ForEach-Object { Write-Host "  - $_" }
    }
    exit 1
}
exit 0
