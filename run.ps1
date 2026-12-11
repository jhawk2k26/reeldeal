# Start ReelDeal. It opens in its own window; closing this console stops it.
#   .\run.ps1                 start the app (or just open the window if it's already running)
#   .\run.ps1 --no-window     start without opening a window
#   .\run.ps1 --scan P:\      scan without the app, print a summary, exit
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$py = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $py)) {
    Write-Host 'First run: setting up the Python packages ReelDeal needs...' -ForegroundColor Cyan
    & (Join-Path $PSScriptRoot 'tools\setup\setup-venv.ps1')
}
if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'tools\ffmpeg\bin\ffprobe.exe'))) {
    Write-Host 'First run: downloading FFmpeg (about 250 MB)...' -ForegroundColor Cyan
    & (Join-Path $PSScriptRoot 'tools\setup\get-ffmpeg.ps1')
}

$Host.UI.RawUI.WindowTitle = 'ReelDeal (close this window to stop it)'
& $py -m reeldeal @args
exit $LASTEXITCODE
