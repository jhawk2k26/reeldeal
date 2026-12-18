param([string]$Version = '9.1', [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path)
$ErrorActionPreference = 'Stop'
& (Join-Path $Root '.venv\Scripts\python.exe') (Join-Path $PSScriptRoot 'media.py') $Root $Version
if ($LASTEXITCODE) { throw 'FFmpeg setup failed. Check the connection and retry ReelDeal.cmd.' }
