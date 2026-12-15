<#
.SYNOPSIS
  Removes ReelDeal installed by install.ps1: stops it, removes its shortcuts and the program folder,
  then asks before deleting your data (library database, settings) in %LOCALAPPDATA%\ReelDeal.
  -RemoveData / -KeepData answer that question without asking.
#>
[CmdletBinding()]
param(
    [string]$Target = '',
    [switch]$RemoveData,
    [switch]$KeepData
)
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 leaves $PSScriptRoot empty in param defaults, so resolve here.
if (-not $Target) { $Target = $PSScriptRoot }
$Target = [IO.Path]::GetFullPath($Target).TrimEnd('\')

if (-not (Test-Path -LiteralPath (Join-Path $Target 'reeldeal\__init__.py'))) { throw "$Target does not look like a ReelDeal install." }
if (Test-Path -LiteralPath (Join-Path $Target '.git')) { throw "$Target is a git checkout, not an install. Not deleting it." }

Write-Host "Removing ReelDeal from $Target" -ForegroundColor Cyan
Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($Target + '\', [StringComparison]::OrdinalIgnoreCase) } | Stop-Process -Force
Start-Sleep -Seconds 1

# Shortcuts that point into this install (Start menu, and "Start with Windows").
$sh = New-Object -ComObject WScript.Shell
foreach ($dir in [Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Startup')) {
    Get-ChildItem -LiteralPath $dir -Filter '*.lnk' -ErrorAction SilentlyContinue | ForEach-Object {
        $l = $sh.CreateShortcut($_.FullName)
        if (($l.TargetPath + ' ' + $l.Arguments + ' ' + $l.WorkingDirectory) -like "*$Target*") { Remove-Item -LiteralPath $_.FullName -Force; Write-Host "removed shortcut $($_.Name)" }
    }
}

Set-Location -LiteralPath $env:TEMP
Remove-Item -LiteralPath $Target -Recurse -Force
Write-Host 'Program removed.'

$data = if ($env:REELDEAL_DATA) { $env:REELDEAL_DATA } else { Join-Path $env:LOCALAPPDATA 'ReelDeal' }
if (Test-Path -LiteralPath $data) {
    $yes = $RemoveData
    if (-not $RemoveData -and -not $KeepData) { $yes = ((Read-Host "Also delete your ReelDeal data (library database, settings, work files) in $data ? [y/N]") -match '^(y|yes)$') }
    if ($yes) { Remove-Item -LiteralPath $data -Recurse -Force; Write-Host 'Data removed.' } else { Write-Host "Kept your data in $data" }
}
Write-Host 'ReelDeal is uninstalled.' -ForegroundColor Green