<#
.SYNOPSIS
  Creates the project-local Python virtual environment (.venv) and installs ReelDeal's packages.
  Nothing is installed system-wide.
#>
[CmdletBinding()]
param(
    [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path,
    [string]$PyVersion = '3.14'
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true   # make pip failures stop the script

$venv = Join-Path $Root '.venv'
$py = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $py)) {
    Write-Output "Creating .venv with Python $PyVersion ..."
    py "-$PyVersion" -m venv $venv
}
& $py -m pip install --upgrade pip --disable-pip-version-check --quiet
& $py -m pip install -r (Join-Path $Root 'requirements.txt') -r (Join-Path $Root 'requirements-dev.txt') --disable-pip-version-check
& $py -c "import sys, fastapi, uvicorn, guessit; print('OK python', sys.version.split()[0], '| fastapi', fastapi.__version__, '| uvicorn', uvicorn.__version__, '| guessit', guessit.__version__)"
