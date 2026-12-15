# Installing ReelDeal

ReelDeal installs for your user only: no admin rights, and you don't need Python. The installer fetches
everything it needs and checks each download against its published SHA-256:

- **uv** (from astral-sh/uv on GitHub), which sets up a private copy of Python 3.14 and ReelDeal's packages
- **FFmpeg** (Windows: Gyan.dev's full build; Linux: BtbN's static GPL build, or your system FFmpeg if it is
  7.0 or newer and has libx265 and libvmaf)

It needs about 1 GB of disk space and an internet connection while it installs.

## Windows

1. Download `ReelDeal-<version>-windows.zip` from the GitHub Releases page into your **Downloads** folder.
2. Open **PowerShell** (Start menu, type `powershell`). You don't need "Run as administrator".
3. Paste this line and press Enter:

```powershell
$z = Get-ChildItem "$HOME\Downloads\ReelDeal-*-windows.zip" | Sort-Object LastWriteTime | Select-Object -Last 1; $d = "$env:TEMP\ReelDeal-setup"; Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue; Expand-Archive $z.FullName $d; Get-ChildItem $d -Recurse | Unblock-File; powershell -NoProfile -ExecutionPolicy Bypass -File "$d\install.ps1"
```

That line unpacks the newest ReelDeal zip from Downloads, clears the "downloaded from the internet" mark on
those files only (`Unblock-File`), and runs the installer with `-ExecutionPolicy Bypass` for that one
PowerShell process. Your system's script policy is not changed.

The installer puts ReelDeal in `%LOCALAPPDATA%\Programs\ReelDeal`, adds **ReelDeal** and **Uninstall ReelDeal**
to the Start menu and starts it. ReelDeal lives in the tray (next to the clock): right-click the reel icon for
**Open ReelDeal**, **Start/Stop server**, **Start with Windows** and **Quit**. The app itself opens at
http://127.0.0.1:8795.

Prefer clicking? Right-click the zip > **Extract All**, open the folder and double-click `Install ReelDeal.cmd`.

### "Windows protected your PC" / unknown publisher

ReelDeal isn't code-signed (a certificate costs money every year), so Windows SmartScreen doesn't know it
and may warn about `Install ReelDeal.cmd`. Choose **More info > Run anyway**, or use the PowerShell line
above, which doesn't trigger SmartScreen. Everything ReelDeal runs is plain text you can read: the
`.ps1` and `.py` files in the folder.

### Upgrading

Run the new version's installer the same way. It replaces the program and keeps your library, settings
and the downloaded Python and FFmpeg. Your data lives separately in `%LOCALAPPDATA%\ReelDeal`.

### Uninstalling

Start menu > **Uninstall ReelDeal**, or:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Programs\ReelDeal\uninstall.ps1"
```

It stops ReelDeal, removes its shortcuts and program folder, then asks before deleting your data folder.

## Linux (x86-64 or ARM64, glibc)

Needs `curl`, `tar` and `sha256sum` (all standard). No root.

```bash
tar -xzf ReelDeal-*-linux.tar.gz
./reeldeal-*/install.sh
```

The program goes in `~/.local/lib/reeldeal`, launchers in `~/.local/bin` (`reeldeal`, `reeldeal-tray`,
`reeldeal-uninstall`) and a menu entry in `~/.local/share/applications`. Your data lives in
`~/.local/share/reeldeal`. Run `reeldeal` and open http://127.0.0.1:8795, or `reeldeal --no-window` on a
server.

The tray icon needs a desktop with a system tray / AppIndicator area (on GNOME, the "AppIndicator and
KStatusNotifierItem Support" extension). Without one, `reeldeal-tray` just starts the app. "Start at login"
in the tray menu adds `~/.config/autostart/reeldeal.desktop`.

Options: `--target DIR`, `--bin-dir DIR`, `--no-desktop`, `--no-start`. To force the downloaded FFmpeg even
when the system one qualifies: `REELDEAL_FFMPEG=download ./install.sh`.

Uninstall: `reeldeal-uninstall` (asks before deleting `~/.local/share/reeldeal`; `--keep-data` or
`--remove-data` answer without asking).

## Encode worker (coming later)

`install.ps1 -Worker` / `install.sh --worker` are reserved for making a PC an encode worker for another
ReelDeal. They aren't available yet and only print a message.

## For developers

A git checkout still runs with `.\run.ps1` (Windows). `tools\setup\setup-venv.ps1` uses `py -3.14` when
installed, otherwise uv. Build the release archives with `python tools/release/make-zip.py` (writes `dist/`).