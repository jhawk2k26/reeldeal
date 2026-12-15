<#
.SYNOPSIS
  Downloads Gyan.dev's FFmpeg "full" build into tools\ffmpeg\bin (project-local; nothing system-wide)
  and verifies the SHA-256 digest GitHub publishes for the release asset.
#>
[CmdletBinding()]
param(
    [string]$Version = '9.1',
    [string]$Root = ''
)
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 leaves $PSScriptRoot empty in param defaults, so resolve here.
if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path }
$ProgressPreference = 'SilentlyContinue'

$asset = "ffmpeg-$Version-full_build.zip"
$dlDir = Join-Path $Root '.cache\downloads'
$dest = Join-Path $Root 'tools\ffmpeg'
$binDest = Join-Path $dest 'bin'
New-Item -ItemType Directory -Force -Path $dlDir, $binDest | Out-Null

Write-Output "Looking up GyanD/codexffmpeg release $Version ..."
$rel = Invoke-RestMethod -Uri "https://api.github.com/repos/GyanD/codexffmpeg/releases/tags/$Version" -Headers @{ 'User-Agent' = 'ReelDeal-setup' } -TimeoutSec 30
$a = $rel.assets | Where-Object name -eq $asset
if (-not $a) { throw "Asset $asset not found in release $Version" }

$zip = Join-Path $dlDir $asset
if ((Test-Path $zip) -and ((Get-Item $zip).Length -eq $a.size)) {
    Write-Output "Already downloaded: $zip"
} else {
    Write-Output ("Downloading {0} ({1:N1} MB) ..." -f $asset, ($a.size / 1MB))
    $sw = [Diagnostics.Stopwatch]::StartNew()
    Invoke-WebRequest -Uri $a.browser_download_url -OutFile $zip -TimeoutSec 1800 -UseBasicParsing
    Write-Output ("Downloaded in {0:N1}s" -f $sw.Elapsed.TotalSeconds)
}

$hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
if ($a.digest) {
    $expected = ($a.digest -replace '^sha256:', '').ToLower()
    if ($hash -ne $expected) { throw "SHA-256 MISMATCH - expected $expected, got $hash. Not installing." }
    Write-Output "SHA-256 verified against GitHub's published digest: $hash"
} else {
    Write-Output "GitHub published no digest for this asset. SHA-256 is $hash"
}

$tmp = Join-Path $dlDir "extract-$Version"
if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
Expand-Archive -Path $zip -DestinationPath $tmp
$exe = Get-ChildItem $tmp -Recurse -Filter ffmpeg.exe | Select-Object -First 1
if (-not $exe) { throw 'ffmpeg.exe not found inside the archive' }
Copy-Item (Join-Path $exe.DirectoryName '*') $binDest -Force
$lic = Get-ChildItem $tmp -Recurse -Filter 'LICENSE*' | Select-Object -First 1
if ($lic) { Copy-Item $lic.FullName (Join-Path $dest 'LICENSE.txt') -Force }
Set-Content -Path (Join-Path $dest 'VERSION.txt') -Value "Gyan.dev FFmpeg $Version full build ($asset) sha256=$hash"
Remove-Item $tmp -Recurse -Force

$ff = Join-Path $binDest 'ffmpeg.exe'
Write-Output "Installed to $binDest"
& $ff -hide_banner -version | Select-Object -First 1

Write-Output '--- capability check ---'
$enc = (& $ff -hide_banner -encoders 2>$null) -join "`n"
foreach ($e in 'hevc_nvenc', 'av1_nvenc', 'h264_nvenc', 'hevc_qsv', 'hevc_amf', 'libx265', 'libsvtav1', 'libx264', 'ac3', 'eac3') {
    '{0,-12} {1}' -f $e, $(if ($enc -match "(?m)^\s*\S+\s+$e\s") { 'yes' } else { 'NO' })
}
$flt = (& $ff -hide_banner -filters 2>$null) -join "`n"
foreach ($f in 'libvmaf', 'libplacebo', 'zscale', 'tonemap', 'scale_cuda') {
    '{0,-12} {1}' -f $f, $(if ($flt -match "(?m)^\s*\S+\s+$f\s") { 'yes' } else { 'NO' })
}
