<#
.SYNOPSIS
  Installs ReelDeal for the current user (no admin, no Python needed beforehand).

  - copies the program to %LOCALAPPDATA%\Programs\ReelDeal (or -Target)
  - gets uv (SHA-256 checked), which installs a private Python and ReelDeal's packages
  - downloads FFmpeg (SHA-256 checked) and checks which encoders it has
  - adds Start menu shortcuts (ReelDeal, Uninstall ReelDeal) and starts ReelDeal in the tray
  Your library data stays in %LOCALAPPDATA%\ReelDeal and is never touched by an upgrade.

  Run it unblocked, for this one process only (see INSTALL.md):
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
#>
[CmdletBinding()]
param(
    [string]$Target = (Join-Path $env:LOCALAPPDATA 'Programs\ReelDeal'),
    [switch]$NoShortcuts,   # don't touch the Start menu
    [switch]$NoStart,       # don't start ReelDeal when done
    [switch]$Worker         # TODO(worker): "make this PC an encode worker" - a later step adds it
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$src = $PSScriptRoot

if ($Worker) {
    # TODO(worker): install as an encode worker for another ReelDeal PC. Not built yet.
    Write-Host 'Encode-worker mode is not available yet. Run install.ps1 without -Worker for the normal app.' -ForegroundColor Yellow
    exit 2
}
if (-not (Test-Path -LiteralPath (Join-Path $src 'reeldeal\__init__.py'))) { throw "Run install.ps1 from the unpacked ReelDeal folder ($src has no reeldeal\ package)." }

$Target = [IO.Path]::GetFullPath($Target)
$version = ((Select-String -LiteralPath (Join-Path $src 'reeldeal\__init__.py') -Pattern '__version__ = "(.+)"').Matches[0].Groups[1].Value)
Write-Host "Installing ReelDeal $version to $Target" -ForegroundColor Cyan

# 1. Stop a running copy of this install (its files would be locked).
$running = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($Target + '\', [StringComparison]::OrdinalIgnoreCase) }
if ($running) { Write-Host 'Stopping the running ReelDeal ...'; $running | Stop-Process -Force; Start-Sleep -Seconds 1 }

# 2. Copy the program. Keep .venv, the private Python, uv and FFmpeg from an earlier install.
New-Item -ItemType Directory -Force -Path $Target | Out-Null
if ([IO.Path]::GetFullPath($src).TrimEnd('\') -ne $Target.TrimEnd('\')) {
    $old = Join-Path $Target 'reeldeal'
    if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Recurse -Force }
    Get-ChildItem -LiteralPath $src -Force | Where-Object { $_.Name -notin @('.venv', '.git', '.cache', '.devlog') } |
        ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $Target -Recurse -Force }
}
# Downloaded files carry a "came from the internet" mark; clear it on our own files only.
Get-ChildItem -LiteralPath $Target -Recurse -File -Force -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -notlike (Join-Path $Target '.venv\*') } | Unblock-File -ErrorAction SilentlyContinue

# 3. Python + packages (uv downloads a private Python into <Target>\tools\python).
& (Join-Path $Target 'tools\setup\setup-venv.ps1') -Root $Target -UseUv -NoDev
$py = Join-Path $Target '.venv\Scripts\python.exe'
$pyw = Join-Path $Target '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pyw)) { $pyw = $py }

# 4. FFmpeg.
$ff = Join-Path $Target 'tools\ffmpeg\bin\ffmpeg.exe'
if (-not (Test-Path -LiteralPath $ff)) {
    Write-Host 'Downloading FFmpeg (about 250 MB) ...' -ForegroundColor Cyan
    & (Join-Path $Target 'tools\setup\get-ffmpeg.ps1') -Root $Target
    Remove-Item -LiteralPath (Join-Path $Target '.cache\downloads') -Recurse -Force -ErrorAction SilentlyContinue
}
$ErrorActionPreference = 'Continue'   # Windows PowerShell 5.1 turns native stderr into errors
$enc = (& $ff -hide_banner -encoders 2>$null) -join "`n"
$flt = (& $ff -hide_banner -filters 2>$null) -join "`n"
$ErrorActionPreference = 'Stop'
$have = @()
foreach ($e in 'hevc_nvenc', 'hevc_qsv', 'hevc_amf', 'libx265', 'libsvtav1') { if ($enc -match "\b$e\b") { $have += $e } }
if ($flt -match '\blibvmaf\b') { $have += 'libvmaf' }
Write-Host ("FFmpeg has: " + ($have -join ', '))
if ($have -notcontains 'libx265') { Write-Warning 'This FFmpeg has no libx265 - CPU (x265) shrinking will not work.' }
if ($have -notcontains 'libvmaf') { Write-Warning 'This FFmpeg has no libvmaf - quality checks will not work.' }

# 5. Icon + shortcuts.
$ico = Join-Path $Target 'reeldeal.ico'
& $py -m reeldeal.tray --write-icon $ico | Out-Null
if (-not $NoShortcuts) {
    $menu = Join-Path ([Environment]::GetFolderPath('Programs')) ''
    $sh = New-Object -ComObject WScript.Shell
    $l = $sh.CreateShortcut((Join-Path $menu 'ReelDeal.lnk'))
    $l.TargetPath = $pyw; $l.Arguments = '-m reeldeal.tray'; $l.WorkingDirectory = $Target
    $l.IconLocation = $ico; $l.Description = 'ReelDeal - understand, fix and shrink your video library'; $l.Save()
    $u = $sh.CreateShortcut((Join-Path $menu 'Uninstall ReelDeal.lnk'))
    $u.TargetPath = Join-Path $PSHOME 'powershell.exe'
    if (-not (Test-Path -LiteralPath $u.TargetPath)) { $u.TargetPath = 'powershell.exe' }
    $u.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $Target 'uninstall.ps1') + '"'
    $u.WorkingDirectory = $env:USERPROFILE; $u.IconLocation = $ico; $u.Save()
    Write-Host "Start menu: ReelDeal, Uninstall ReelDeal"
}

Write-Host "ReelDeal $version is installed in $Target" -ForegroundColor Green
$data = if ($env:REELDEAL_DATA) { $env:REELDEAL_DATA } else { Join-Path $env:LOCALAPPDATA 'ReelDeal' }
Write-Host "Open it from the Start menu (it lives in the tray, next to the clock). Your data: $data"
if (-not $NoStart) { Start-Process -FilePath $pyw -ArgumentList '-m', 'reeldeal.tray' -WorkingDirectory $Target }
