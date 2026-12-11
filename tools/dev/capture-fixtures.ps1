<#
.SYNOPSIS
  Dev helper: snapshots ffprobe output for a handful of real library files into tests\fixtures,
  so the analysis code is unit-tested against reality instead of made-up JSON. Read-only on P:.
#>
[CmdletBinding()]
param(
    [string]$Library = 'P:\',
    [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
)
$ErrorActionPreference = 'Stop'
$ffprobe = Join-Path $Root 'tools\ffmpeg\bin\ffprobe.exe'
$out = Join-Path $Root 'tests\fixtures'
New-Item -ItemType Directory -Force -Path $out | Out-Null

$all = Get-ChildItem $Library -Recurse -File -Include *.mkv, *.mp4, *.m4v
$targets = [ordered]@{
    'pulp_fiction_dv7_remux'      = 'Pulp Fiction 1994 2160p UHD*'
    'zootopia2_dv8_hdr10plus'     = 'Zootopia.2*'
    'cars2_hdr10_truehd'          = 'Cars 2 2011*'
    'billy_madison_upscale'       = 'Billy Madison*'
    'talladega_h264_aac51'        = 'Talladega*'
    'inside_out2_hevc_ddp'        = 'Inside.Out.2*'
    'goonies_broken'              = 'The.Goonies.1985*'
    'toy_story5_mp4_dv'           = 'Toy.Story.5*'
    'monsters_inc_dv_truehd'      = 'Monsters, Inc*'
    'elf_on_shelf_dts'            = 'The.Elf.on.the.Shelf*'
    'tmnt1990_h264'               = 'Teenage.Mutant*'
    'south_park_episode'          = '*South Park*S0[1-9]E0[1-9]*'
    'married_children_episode'    = '*Married*'
    'goldbergs_episode'           = '*Goldbergs*'
}
foreach ($k in $targets.Keys) {
    $f = $all | Where-Object { $_.Name -like $targets[$k] -or $_.FullName -like "*$($targets[$k])" } | Sort-Object Length -Descending | Select-Object -First 1
    if (-not $f) { "MISSING  $k ($($targets[$k]))"; continue }
    $json = Join-Path $out "$k.json"
    & $ffprobe -v error -hide_banner -print_format json -show_format -show_streams -show_chapters -show_error -o $json $f.FullName
    $code = $LASTEXITCODE
    # First decoded frame, to see per-frame HDR side data (HDR10+ lives here, not in the headers).
    # ONLY for files that really have an HDR video track: on a broken file ffprobe will crawl the
    # whole thing looking for a frame (17 GB over Wi-Fi for the busted Goonies file), so we also cap it.
    $probe = Get-Content $json -Raw | ConvertFrom-Json
    $hdrVideo = $probe.streams | Where-Object { $_.codec_type -eq 'video' -and $_.color_transfer -in 'smpte2084', 'arib-std-b67' } | Select-Object -First 1
    if ($hdrVideo) {
        $p = Start-Process -FilePath $ffprobe -NoNewWindow -PassThru -ArgumentList @('-v', 'error', '-hide_banner', '-select_streams', 'v:0', '-read_intervals', '%+#1', '-show_frames', '-print_format', 'json', '-o', "`"$(Join-Path $out "$k.frame.json")`"", "`"$($f.FullName)`"")
        if (-not $p.WaitForExit(30000)) { $p.Kill(); "         (frame probe timed out after 30s)" }
    }
    $meta = @{ name = $f.Name; display_path = $f.FullName; size = $f.Length; mtime = $f.LastWriteTimeUtc.ToString('o') } | ConvertTo-Json -Compress
    Set-Content -Path (Join-Path $out "$k.meta.json") -Value $meta -Encoding utf8NoBOM
    "{0,-4} {1,-28} {2,8:N2} GB  {3}" -f $code, $k, ($f.Length / 1GB), $f.Name
}
