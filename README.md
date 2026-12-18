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

- **64-bit Windows 10 or 11** with PowerShell 5.1 or newer (built in). Linux and macOS are not supported yet.
- **64-bit Python 3.14** from [python.org](https://www.python.org/downloads/windows/) with the `py` launcher
  (ticked by default in the installer).
- **FFmpeg** is downloaded for you on first run (about 250 MB, see below).
- Your videos on a local drive, a mapped drive or a network share (`\\server\share`).
- Optional, for encoding: an NVIDIA GPU with NVENC (RTX 40-series or newer for AV1). Without one,
  ReelDeal can still encode on the CPU with x265 or SVT-AV1, just more slowly.
- Optional: Plex Media Server, so ReelDeal can ask Plex to rescan a folder after it changes a file.

## Install

1. Install Python as described above. You do not need Git for a ZIP.
2. Choose **Code > Download ZIP** on GitHub or use the portable ZIP. Right-click it, select **Extract All**, and choose a writable local folder such as Documents.
3. Open the extracted folder containing ReelDeal.cmd and double-click it. Leave the console open during downloads and while using ReelDeal. If the browser stays closed, visit http://127.0.0.1:8795 after startup.
4. Start with a folder of test copies. Confirm your TV settings before queueing any changes.

For Git users, run these commands in PowerShell instead.

```powershell
git clone https://github.com/jhawk2k26/reeldeal.git
cd reeldeal
.\ReelDeal.cmd
```

The first run does two things, both inside the project folder (nothing is installed system-wide):

1. `tools\setup\setup-venv.ps1` creates a Python virtual environment in `.venv` and installs the packages
   in `requirements.txt`.
2. `tools\setup\media.py` downloads the FFmpeg "full" build from
   [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) (via its GitHub releases), checks its SHA-256, and
   unpacks `ffmpeg.exe` and `ffprobe.exe` into `tools\ffmpeg\bin`.

After a pull or interrupted setup, reopen ReelDeal.cmd. It checks the pinned runtime packages
and both tools on every launch. Keep the folder writable. If Python is missing, install the version
above with pip and the launcher. If setup cannot repair a damaged environment, close ReelDeal,
rename .venv and try again. Keep any .venv.broken-* backups until the replacement works.

On the welcome screen, choose folders and set up your TVs. Leave Plex blank to skip automatic
refresh. Settings shows working encoders after a short test. Without NVENC the encoding panel
uses the CPU. Restart after changing drivers.

To use an FFmpeg you already have, put its `ffmpeg.exe` and `ffprobe.exe` in `tools\ffmpeg\bin` before the
first run. It needs libvmaf, zscale, tonemap, libx265, libsvtav1, libx264, AC3 and AAC. If the tools fail validation,
setup saves the old bin folder under tools/ffmpeg/bin.backup-* before installing the replacement.

## Updates and troubleshooting

Close ReelDeal after jobs finish. Open PowerShell in its folder. Run `.\ReelDeal.cmd --check-update` to see incoming main commits or the latest published ZIP tag. No scheduled checks. A missing release can return HTTP 404.

For a clean Git main checkout, run `.\ReelDeal.cmd --upgrade` to accept the latest official main, including unreleased changes. It saves library.db under backups in the data folder (%LOCALAPPDATA%\ReelDeal or REELDEAL_DATA), then fast-forwards and migrates. Reopen normally to install any changed packages. Save local changes before retrying a refused update. A failed schema transaction leaves the old data intact and switches to a rollback branch. Keep that branch until fixed. If interrupted, inspect Git status before retrying. Keep backups private and never restore stale job records over newer media operations.

For ZIP upgrades, close all instances, copy the entire data folder to a private backup, then extract into a new folder and start there. Keep the old folder. If startup fails before any media work, close the app and restore the complete saved data folder separately before starting the old version. Update any sign-in shortcut.

If setup stalls, check free space, write access, PyPI and GitHub connectivity. Retry from the extracted folder. For a digest error, retry later without bypassing verification. If a mapped drive is missing, reconnect it in Explorer as the same Windows user.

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
in **Settings**. ReelDeal can ask Plex to rescan a folder after a file changes. The token
is stored in your settings file and sent in a header, never in a URL.

### Optional automation

In **Settings → Automation**, choose any of these options.

- **Pause queue during Plex playback** checks Plex about every five seconds. Playback, buffering or an
  unavailable server holds new jobs. Chunked encodes pause at a safe boundary. Other running jobs finish.
  An idle server releases the playback hold. Manual pauses and scheduled hours still apply. To continue
  during an outage, turn off playback pauses.
- **Watch enabled folders** looks for new videos about once a minute while ReelDeal runs. A video must
  stay the same size and modification time across two checks and pass probing. Keep unfinished downloads
  outside the library or use a partial extension until complete. Use Scan for changed or removed files.
  Monitoring never queues an encode.
- **Job alerts** appear in ReelDeal by default. Choose Desktop and allow browser notifications, or select
  Off. Keep a ReelDeal tab open. Desktop alerts omit filenames.

To open ReelDeal at Windows sign-in, launch it once normally using the default data folder. In PowerShell
from this folder run `powershell -NoProfile -ExecutionPolicy Bypass -File .\Startup.ps1 Enable`.
This registers the normal launcher for your Windows account. Use the same command with `Disable`
before moving or deleting the folder.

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

## Compare frames and export reports

In **Queue**, choose **Compare frames** for a recent completed shrink that still has Undo.
Enter seconds from the start to view both main video tracks at the same time. Each request
reads both files to verify their hashes. Large videos on network drives can take several minutes.
Previews are PNGs up to 1920 pixels wide. HDR previews may look different on your TV.

In **Settings**, choose **Calculate totals** or download the CSV or PDF.

- Reclaimed bytes count recorded original purges minus replacement sizes, plus duplicate
  purges recorded since reporting was added. A larger replacement reduces the total.
  Pending bytes show the net change if the remaining recorded originals are purged.
  Undo cancels the savings. Quarantine includes visible undone copies and may miss offline drives.
- Reports cover retained completed and undone jobs. Estimates use the first run's settings.
  Active time includes completed attempts, copying and verification, excluding queued waits.
  A crash can leave timing incomplete. Older jobs may show only the last attempt.
  Realtime speed divides video duration by active time. The CPU and GPU totals include
  completed shrinks even if you later used Undo.
- **Portable settings** backs up saved TV profiles and numeric scan preferences. Restore
  replaces those preferences and recalculates library verdicts. Keep the JSON private if
  TV names identify your household. Configure folders, exclusions, Plex, queue controls and
  automation separately on each PC.

## Where your data lives

- Library database, settings, job history and calibration: `%LOCALAPPDATA%\ReelDeal`. Set the
  `REELDEAL_DATA` environment variable to use another folder.
- Nothing is sent anywhere. ReelDeal makes no network requests except to your own Plex server and,
  during setup or repair, Python package and FFmpeg downloads.

## Safety

An interrupted copy can leave a file named `movie.reeldeal-tmp.mkv` next to the original. Scans ignore these staging files. Let ReelDeal finish any pending recovery first. If a retry is blocked, close ReelDeal, verify the original and quarantine copies, and move the staging file to a separate review folder only when you can identify it. Preserve all copies if unsure.

- It only listens on this computer (127.0.0.1). Pages from other sites can't use it: the server checks
  the `Host` header, and every change needs an `X-ReelDeal: 1` header.
- To use it from your phone, you can expose it on your own tailnet with
  `tailscale serve --bg 8795`. It is then reachable only from your Tailscale devices.
- **Clean up** groups possible matches by movie title, year and edition. Review different cuts yourself.
  Only compatible copies with identical SHA-256 hashes can move to quarantine. This frees no space.
  Use Restore there to return a duplicate to its unoccupied path. Keep the original folder available.
- Held duplicates are protected for 30 days by default. Set `jobs.duplicate_retention_days` in
  `settings.json` to a nonnegative whole number and restart. Zero allows immediate manual deletion.
  Nothing expires automatically. Select files and type DELETE to permanently remove them.
  Deleting a swapped original disables Undo. Both files must verify first. Older records lacking
  full hashes and unlinked files require manual review. Keep backups.
- Full verification can take time on large files. Avoid editing media during operations. Use one
  running instance per library. After interruption, reconnect the drive and restart. If a swap
  cannot be verified, keep all copies and review the paths in the job error before proceeding.

## Developing

```powershell
.\tools\setup\setup-venv.ps1 -Dev
.\.venv\Scripts\python -m playwright install chromium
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
