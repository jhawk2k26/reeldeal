# ReelDeal

by WebPCDesigns

ReelDeal scans your Plex library and explains every video in plain English:

- what it is (resolution, HDR, codec, sound, subtitles)
- whether each of your TVs will play it directly, or whether Plex has to convert it
- what's wrong with it (broken files, misleading names, fake HDR)
- whether re-encoding is worth it, how much space it would save and how long it would take

It can then shrink files for you, test-encode a sample first with a VMAF quality score, fix audio that
your TVs can't play, and queue the work. Underlined words and `?` badges explain the jargon: hover over
them, or tap them.

## Requirements

- **Windows 10 or 11** with PowerShell (built in). Linux and macOS are not supported yet.
- **Python 3.14** from [python.org](https://www.python.org/downloads/windows/) with the `py` launcher
  (ticked by default in the installer).
- **FFmpeg** is downloaded for you on first run (about 250 MB, see below).
- Your videos on a local drive, a mapped drive or a network share (`\\server\share`).
- Optional, for encoding: an NVIDIA GPU with NVENC (RTX 40-series or newer for AV1). Without one,
  ReelDeal can still encode on the CPU with x265 or SVT-AV1, just more slowly.
- Optional: Plex Media Server, so ReelDeal can ask Plex to rescan a folder after it changes a file.

## Install

**Friends and family:** download the release zip and follow [INSTALL.md](INSTALL.md) (no Python or admin needed).

From a git checkout (developers):

```powershell
git clone https://github.com/jhawk2k26/reeldeal.git
cd reeldeal
.\run.ps1
```

Or download the ZIP from GitHub, unpack it, and double-click `ReelDeal.cmd`.

The first run does two things, both inside the project folder (nothing is installed system-wide):

1. `tools\setup\setup-venv.ps1` creates a Python virtual environment in `.venv` and installs the packages
   in `requirements.txt`.
2. `tools\setup\get-ffmpeg.ps1` downloads the FFmpeg "full" build from
   [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) (via its GitHub releases), checks its SHA-256, and
   unpacks `ffmpeg.exe` and `ffprobe.exe` into `tools\ffmpeg\bin`.

To use an FFmpeg you already have, put its `ffmpeg.exe` and `ffprobe.exe` in `tools\ffmpeg\bin` before the
first run. It needs `libvmaf`, `libx265` and `libsvtav1` for every feature to work.

## Run

| Command | What it does |
|---|---|
| `ReelDeal.cmd` or `.\run.ps1` | Start the app. It opens at http://127.0.0.1:8795 in its own window. Close the console window to stop it. |
| `.\run.ps1 --no-window` | Start without opening a window; browse to http://127.0.0.1:8795 yourself. |
| `.\run.ps1 --port 9000` | Use another port. |
| `.\run.ps1 --scan D:\Movies` | Scan without the app, print a summary, then exit. |

Scanning only reads your files. Later scans only re-read files whose size or date changed.

## Add your videos

1. Set up your TVs first in **Settings** (see below), since every verdict depends on them.
2. Open the **Scan** page. ReelDeal suggests drives it can see; or type a folder or drive
   (`D:\Movies`, `M:\` or `\\nas\media\Movies`) and press **Add**.
3. Start the scan. The **Library** page fills in as files are read.

Mapped drive letters only exist in your own Windows session, so ReelDeal stores the real network path
behind a drive letter and keeps showing you the letter.

A source can be marked as **footage** (drone or camera clips) instead of a Plex library. Footage gets
no TV checks or Plex naming rules.

### Your TVs

In **Settings**, under **Your TVs**, pick the TVs and streaming boxes in your home. Each file's "will it play" check uses
that list. If you test a file on a TV and it behaves differently, tell ReelDeal what you saw from the
file's drawer and it updates that TV.

### Plex (optional)

Paste your Plex server URL and [Plex token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/)
in **Settings**. ReelDeal uses them only to ask Plex to rescan a folder after a file changes. The token
is stored in your settings file and sent in a header, never in a URL.

## Encoders and presets

Open a file's drawer and press **Shrink** to see a quote before anything runs: time, size after,
space saved, and any warnings (for example, Dolby Vision or HDR10+ that would be dropped, or players
that can't play AV1).

**Codec**

- **HEVC**: plays almost everywhere.
- **AV1**: smaller, but only newer TVs and boxes play it.

**Hardware**

- **GPU** (`hevc_nvenc`, `av1_nvenc`): fast.
- **CPU** (`libx265`, `libsvtav1`): smaller files at the same quality, but much slower.
- **Hybrid**: GPU and CPU work on different files at the same time.

**Presets** (VMAF target, higher means closer to the original)

| Preset | VMAF target |
|---|---|
| Archive | 97 |
| Excellent | 95 |
| Great | 93 |
| Good | 90 |
| Compact | 87 |

**Sample first.** A sample job encodes a few short windows from across the file and scores them with
VMAF, so you can check the real quality and size before committing to the full encode. You can also
make a 60-second test clip, put it where Plex can see it, and play it on a TV.

The original file is only replaced after the new one has been checked, and ReelDeal never deletes a
video on its own.

## Calibration

Out of the box, size and time estimates are marked **ballpark**. Calibration measures how big and how
fast each encoder really is on your hardware, and the UI then shows **calibrated** numbers.

```powershell
.\.venv\Scripts\python.exe -m reeldeal.calibrate --plan       # list the files and the work, run nothing
.\.venv\Scripts\python.exe -m reeldeal.calibrate              # run it (resumes where it stopped)
.\.venv\Scripts\python.exe -m reeldeal.calibrate --fit-only   # rebuild calibration.json from what's measured
```

Useful options: `--until 06:30` (stop starting new steps at this time), `--encoders hevc_nvenc,libx265`,
`--gpu-workers 2`, `--cpu-workers 2`, `--cpu-threads 16` (cap x265's thread pool), and `--prefetch` (only
copy the sample windows locally, for example over a slow network).

It copies a few short windows of each file to a local work folder once, encodes them with every encoder
at several quality values, and scores each with VMAF. To keep Plex responsive, it pauses between 7 PM
and midnight. Results go to `calibration.json` in the data folder.

Note: today the sweep looks for the titles behind `tests/fixtures` in your library database. On a
library without those titles there is nothing to measure, and estimates stay ballpark.

## Where your data lives

- Library database, settings, job history and calibration: `%LOCALAPPDATA%\ReelDeal`. Set the
  `REELDEAL_DATA` environment variable to use another folder.
- Nothing is sent anywhere. ReelDeal makes no network requests except to your own Plex server and,
  during setup, the FFmpeg download.

## Safety

- It only listens on this computer (127.0.0.1). Pages from other sites can't use it: the server checks
  the `Host` header, and every change needs an `X-ReelDeal: 1` header.
- To use it from your phone, you can expose it on your own tailnet with
  `tailscale serve --bg 8795`. It is then reachable only from your Tailscale devices.
- ReelDeal never deletes a video.

## Developing

```powershell
.\.venv\Scripts\python -m pytest -q          # tests (real-file ffprobe fixtures + ffmpeg-made clips)
.\.venv\Scripts\python tools\dev\demo_db.py $env:TEMP\rd-demo
$env:REELDEAL_DATA="$env:TEMP\rd-demo"; .\.venv\Scripts\python -m reeldeal   # UI on demo data
```

- `reeldeal/probe.py`: ffprobe JSON in, normalized facts out
- `reeldeal/naming.py`: what the file name claims
- `reeldeal/analysis/`: playback per TV, health flags, estimates, plain-English summary
- `reeldeal/scanner.py`: incremental, parallel scan into SQLite
- `reeldeal/encoders.py`, `reeldeal/actions.py`, `reeldeal/jobs.py`: encoders, presets, job queue
- `reeldeal/web/`: FastAPI and a vanilla JS UI, with no build step and no CDN
- `reeldeal/glossary.json`: every tooltip. A local LLM drafted it, and each entry was fact-checked and rewritten.
- `tools/dev-mcp/`: an optional dev bridge for AI coding assistants (see its README)

## License

ReelDeal is released under the [MIT License](LICENSE).

FFmpeg is not part of this repository. The setup script downloads a GPL build of FFmpeg from its
publisher onto your own computer, and ReelDeal runs it as a separate program. FFmpeg's own license
applies to that download.
