# Run from the checkout after a successful manual launch. Only affects this Windows account.
[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory)][ValidateSet('Enable','Disable')][string]$Mode)
$ErrorActionPreference = 'Stop'
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$launcher = Join-Path $PSScriptRoot 'run.ps1'
$command = '"{0}\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "{1}"' -f $env:SystemRoot, $launcher
if (-not $PSCmdlet.ShouldProcess('ReelDeal for the current user', "$Mode Windows sign-in launch")) { return }
if (-not (Test-Path -LiteralPath $key)) {
    if ($Mode -eq 'Disable') { return }
    New-Item -Path $key | Out-Null
}
$current = Get-ItemProperty -LiteralPath $key -ErrorAction Stop
if ($null -ne $current.ReelDeal -and $current.ReelDeal -ne $command) {
    throw 'A different ReelDeal startup entry exists. Disable it from its original folder first.'
}
if ($Mode -eq 'Enable') {
    if ($env:REELDEAL_DATA) { throw 'Startup requires the default data folder.' }
    if ($command.Length -gt 259) { throw 'Move ReelDeal to a shorter path before enabling startup.' }
    New-ItemProperty -LiteralPath $key -Name ReelDeal -PropertyType String -Value $command -Force | Out-Null
} elseif ($null -ne $current.ReelDeal) {
    Remove-ItemProperty -LiteralPath $key -Name ReelDeal
}
