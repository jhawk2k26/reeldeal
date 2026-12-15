<#
.SYNOPSIS
  Downloads uv (astral-sh/uv, the Python installer/package manager) from its GitHub release into
  <Dest>\uv.exe and verifies it against the SHA-256 that the release publishes. Per-user, no admin.
  Prints the path of uv.exe as the last line of output.
#>
[CmdletBinding()]
param(
    [string]$Dest = '',
    [string]$Version = 'latest'
)
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 leaves $PSScriptRoot empty in param defaults, so resolve here.
if (-not $Dest) { $Dest = Join-Path (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path 'tools\uv' }
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$uv = Join-Path $Dest 'uv.exe'
if (Test-Path -LiteralPath $uv) { Write-Output $uv; return }

$arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'aarch64' } else { 'x86_64' }
$asset = "uv-$arch-pc-windows-msvc.zip"
$api = if ($Version -eq 'latest') { 'https://api.github.com/repos/astral-sh/uv/releases/latest' } else { "https://api.github.com/repos/astral-sh/uv/releases/tags/$Version" }
Write-Output "Looking up uv release ($Version) ..."
$rel = Invoke-RestMethod -Uri $api -Headers @{ 'User-Agent' = 'ReelDeal-setup' } -TimeoutSec 30 -UseBasicParsing
$a = $rel.assets | Where-Object { $_.name -eq $asset }
$s = $rel.assets | Where-Object { $_.name -eq "$asset.sha256" }
if (-not $a -or -not $s) { throw "uv release $($rel.tag_name) has no $asset (+ .sha256)" }

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("reeldeal-uv-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
try {
    $zip = Join-Path $tmp $asset
    Write-Output "Downloading uv $($rel.tag_name) ($asset) ..."
    Invoke-WebRequest -Uri $a.browser_download_url -OutFile $zip -UseBasicParsing -TimeoutSec 600
    $published = ((Invoke-WebRequest -Uri $s.browser_download_url -UseBasicParsing -TimeoutSec 60).Content)
    if ($published -is [byte[]]) { $published = [Text.Encoding]::ASCII.GetString($published) }
    $expected = ($published.Trim() -split '\s+')[0].ToLower()
    $hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLower()
    if ($hash -ne $expected) { throw "uv SHA-256 MISMATCH - expected $expected, got $hash. Not installing." }
    if ($a.digest -and (($a.digest -replace '^sha256:', '').ToLower() -ne $hash)) { throw "uv SHA-256 does not match GitHub's digest. Not installing." }
    Write-Output "uv SHA-256 verified: $hash"
    Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $tmp 'x') -Force
    New-Item -ItemType Directory -Force -Path $Dest | Out-Null
    Get-ChildItem -LiteralPath (Join-Path $tmp 'x') -Recurse -Filter 'uv*.exe' | Copy-Item -Destination $Dest -Force
} finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
if (-not (Test-Path -LiteralPath $uv)) { throw 'uv.exe not found in the download' }
Write-Output $uv