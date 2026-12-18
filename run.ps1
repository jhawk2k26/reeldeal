$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$py = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
try {
    $lock = [IO.File]::Open((Join-Path $PSScriptRoot '.setup.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
} catch { throw 'Close other setup windows and check that the ReelDeal folder is writable.' }
try {
    & .\tools\setup\setup-venv.ps1
    & $py tools\setup\media.py
    if ($LASTEXITCODE) { throw 'Check your connection and free space, close running encodes and retry ReelDeal.' }
    if ($args -contains '--upgrade') {
        # Keep setup out of the environment until migration or rollback finishes.
        & $py -m reeldeal @args
        exit $LASTEXITCODE
    }
} finally { $lock.Dispose() }
$Host.UI.RawUI.WindowTitle = 'ReelDeal (close this window to stop it)'
& $py -m reeldeal @args
exit $LASTEXITCODE
