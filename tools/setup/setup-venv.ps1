<#
.SYNOPSIS
  Creates the Python virtual environment (<Root>\.venv) and installs ReelDeal's packages.
  Nothing is installed system-wide.

  Uses `py -<PyVersion>` when that Python is installed (the dev setup). Otherwise - or with -UseUv -
  it uses uv (astral-sh/uv; downloaded and SHA-256-checked by get-uv.ps1 if it isn't on PATH), which
  also downloads a private copy of Python into <Root>\tools\python. So no Python needs to be installed.
  -NoDev skips the test/dev packages (pytest, playwright): the installer uses it.
#>
[CmdletBinding()]
param(
    [string]$Root = '',
    [string]$PyVersion = '3.14',
    [switch]$UseUv,
    [switch]$NoDev
)
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 leaves $PSScriptRoot empty in param defaults, so resolve here.
if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path }
$PSNativeCommandUseErrorActionPreference = $true   # make pip failures stop the script (PowerShell 7.3+)

function Assert-Ok($what) { if ($LASTEXITCODE -ne 0) { throw "$what failed (exit $LASTEXITCODE)" } }

$venv = Join-Path $Root '.venv'
$py = Join-Path $venv 'Scripts\python.exe'
$reqs = @('-r', (Join-Path $Root 'requirements.txt'))
if (-not $NoDev -and (Test-Path (Join-Path $Root 'requirements-dev.txt'))) { $reqs += @('-r', (Join-Path $Root 'requirements-dev.txt')) }

$havePy = $false
if (-not $UseUv -and (Get-Command py -ErrorAction SilentlyContinue)) {
    try { & py "-$PyVersion" -c "import sys" 2>$null; $havePy = ($LASTEXITCODE -eq 0) } catch { $havePy = $false }
}

# A .venv that uv made has no pip: keep using uv for it.
if ((Test-Path $py) -and -not (Test-Path (Join-Path $venv 'Lib\site-packages\pip'))) { $havePy = $false }

if ($havePy) {
    if (-not (Test-Path $py)) {
        Write-Output "Creating .venv with Python $PyVersion (py launcher) ..."
        & py "-$PyVersion" -m venv $venv; Assert-Ok 'venv'
    }
    & $py -m pip install --upgrade pip --disable-pip-version-check --quiet; Assert-Ok 'pip upgrade'
    & $py -m pip install @reqs --disable-pip-version-check; Assert-Ok 'pip install'
} else {
    $uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
    if (-not $uv) {
        $out = @(& (Join-Path $PSScriptRoot 'get-uv.ps1') -Dest (Join-Path $Root 'tools\uv'))
        $out | Select-Object -SkipLast 1 | ForEach-Object { Write-Host $_ }
        $uv = $out | Select-Object -Last 1
    }
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $Root 'tools\python'   # private Python, removed with the program
    $env:UV_CACHE_DIR = Join-Path $Root '.cache\uv'
    $env:UV_PYTHON_PREFERENCE = 'only-managed'
    if (-not (Test-Path $py)) {
        Write-Output "Creating .venv with Python $PyVersion (uv) ..."
        & $uv venv --python $PyVersion $venv; Assert-Ok 'uv venv'
    }
    & $uv pip install --python $py @reqs; Assert-Ok 'uv pip install'
    Remove-Item -LiteralPath $env:UV_CACHE_DIR -Recurse -Force -ErrorAction SilentlyContinue   # only downloads; not needed after install
}
# Let `python -m reeldeal` work from any folder (shortcuts, launchers): put <Root> on the venv's path.
& $py -c "import sys, sysconfig, pathlib; pathlib.Path(sysconfig.get_paths()['purelib'], 'reeldeal-app.pth').write_text(sys.argv[1] + '\n')" $Root; Assert-Ok 'path file'
& $py -c "import sys, fastapi, uvicorn, guessit; print('OK python', sys.version.split()[0], '| fastapi', fastapi.__version__, '| uvicorn', uvicorn.__version__, '| guessit', guessit.__version__)"
Assert-Ok 'package check'
