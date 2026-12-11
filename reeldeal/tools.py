"""Find and run ffprobe."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .config import PROJECT_DIR

IS_WIN = sys.platform == "win32"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console flashing on Windows


def find_tool(name: str) -> str | None:
    exe = f"{name}.exe" if IS_WIN else name
    candidates = []
    if os.environ.get("REELDEAL_FFMPEG_DIR"):
        candidates.append(Path(os.environ["REELDEAL_FFMPEG_DIR"]) / exe)
    candidates.append(PROJECT_DIR / "tools" / "ffmpeg" / "bin" / exe)
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which(name)


def long_path(path: str) -> str:
    """Windows chokes on paths over 260 chars unless they carry the \\\\?\\ prefix."""
    if not IS_WIN or len(path) < 250 or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


_long_path = long_path


def _run(args: list[str], timeout: float) -> tuple[int | None, bytes, bytes]:
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return None, b"", b"timed out"
    except OSError as e:
        return None, b"", str(e).encode()


def ffprobe(path: str, timeout: float = 90) -> tuple[dict | None, str | None]:
    exe = find_tool("ffprobe")
    if not exe:
        return None, "ffprobe not found"
    code, out, err = _run(
        [exe, "-v", "error", "-hide_banner", "-print_format", "json", "-show_format",
         "-show_streams", "-show_chapters", "-show_error", _long_path(path)],
        timeout,
    )
    if code is None:
        return None, f"ffprobe {err.decode(errors='replace')} after {timeout:.0f}s"
    try:
        data = json.loads(out.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return None, (err.decode(errors="replace").strip() or "ffprobe returned junk")[:500]
    msg = None
    if data.get("error"):
        msg = str(data["error"].get("string") or data["error"])
    elif code != 0:
        msg = err.decode(errors="replace").strip()[:500] or f"ffprobe exit code {code}"
    return data, msg


def ffprobe_first_frame(path: str, timeout: float = 30) -> dict | None:
    """Decode just the first video frame - the only place HDR10+ shows up.

    Only call this for files that DO have an HDR video track: on a broken file ffprobe will
    crawl the whole thing looking for a frame (found the hard way on a busted 17 GB file).
    """
    exe = find_tool("ffprobe")
    if not exe:
        return None
    code, out, _ = _run(
        [exe, "-v", "error", "-hide_banner", "-select_streams", "v:0", "-read_intervals", "%+#1",
         "-show_frames", "-print_format", "json", _long_path(path)],
        timeout,
    )
    if code is None:
        return None
    try:
        return json.loads(out.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return None


def version_info() -> dict:
    exe = find_tool("ffprobe")
    if not exe:
        return {"ffprobe": None, "version": None}
    code, out, _ = _run([exe, "-hide_banner", "-version"], 15)
    first = out.decode(errors="replace").splitlines()[0] if out else ""
    return {"ffprobe": exe, "version": first.replace("ffprobe version ", "").split(" Copyright")[0] or None}
