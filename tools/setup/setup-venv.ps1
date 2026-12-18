param([string]$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path, [switch]$Dev)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
if ($env:OS -ne 'Windows_NT' -or [Environment]::OSVersion.Version.Major -lt 10 -or
    -not [Environment]::Is64BitOperatingSystem -or $PSVersionTable.PSVersion -lt [version]'5.1') {
    throw 'ReelDeal needs 64-bit Windows 10 or 11 with PowerShell 5.1 or later.'
}
$venv = Join-Path $Root '.venv'
$py = Join-Path $venv 'Scripts\python.exe'
function Test-ReelPython([string]$Exe, [string[]]$Flags = @()) {
    if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) { return $false }
    try {
        & $Exe @Flags -I -c "import sys, venv, ensurepip; sys.exit(0 if sys.version_info[:2]==(3,14) and sys.maxsize>2**32 else 1)" | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}
if (-not (Test-ReelPython $py)) {
    $launcher = (Get-Command py.exe -ErrorAction SilentlyContinue).Source
    $flags = @('-3.14')
    if (-not ($launcher -and (Test-ReelPython $launcher $flags))) {
        $flags = @()
        $launcher = @((Get-Command python.exe -All -ErrorAction SilentlyContinue).Source
            "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\python.exe"
            "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe"
        ) | Where-Object { $_ -and $_ -notlike '*\WindowsApps\*' -and (Test-ReelPython $_) } | Select-Object -First 1
    }
    if (-not $launcher) {
        throw 'Install Python 3.14 (64-bit) from https://www.python.org/downloads/windows/ with pip and the py launcher. Reopen ReelDeal.cmd.'
    }
    if (Test-Path -LiteralPath $venv) {
        $backup = ".venv.broken-$([guid]::NewGuid())"
        Rename-Item -LiteralPath $venv -NewName $backup
        Write-Host "Saved unusable environment as $backup"
    }
    & $launcher @flags -m venv $venv
    if ($LASTEXITCODE -or -not (Test-ReelPython $py)) { throw 'Could not create .venv. Check folder permissions and Python installation.' }
}
$files = @(Join-Path $Root 'requirements.txt')
if ($Dev) { $files += Join-Path $Root 'requirements-dev.txt' }
& $py -I (Join-Path $PSScriptRoot 'packages.py') @files
if ($LASTEXITCODE) { throw 'Package install failed. Check internet access to PyPI and retry. If it persists, rename .venv and reopen ReelDeal.' }
