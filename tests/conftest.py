import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from reeldeal.analysis import analyze
from reeldeal.naming import parse
from reeldeal.probe import normalize

FIXTURES = Path(__file__).parent / "fixtures"
FFMPEG = shutil.which("ffmpeg")


def load(key: str):
    meta = json.loads((FIXTURES / f"{key}.meta.json").read_text(encoding="utf-8-sig"))
    raw = json.loads((FIXTURES / f"{key}.json").read_text(encoding="utf-8"))
    fpath = FIXTURES / f"{key}.frame.json"
    frame = json.loads(fpath.read_text(encoding="utf-8")) if fpath.exists() and os.path.getsize(fpath) else None
    media = normalize(raw, frame, size=meta["size"])
    name = parse(meta["display_path"], "P:\\")
    return media, name, analyze(media, name)


@pytest.fixture(scope="session")
def lib():
    keys = [p.name[: -len(".meta.json")] for p in FIXTURES.glob("*.meta.json")]
    return {k: load(k) for k in keys}


# ---- a tiny fake library of real ffmpeg-encoded clips (scanner + API tests)
def _clip(path, *args):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([FFMPEG, "-v", "error", "-y", *args, str(path)], check=True)


@pytest.fixture()
def library(tmp_path):
    lib = tmp_path / "lib"
    # 4K-ish HEVC 10-bit tagged as HDR10 (PQ / BT.2020), AC-3 5.1
    _clip(lib / "Some Movie (2020)" / "Some.Movie.2020.2160p.HDR.x265.mkv",
          "-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=24:duration=1", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
          # Color tags go on the frames (setparams): FFmpeg 9.x ignores -color_trc/-color_primaries for libx265.
          "-vf", "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc",
          "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=none",
          "-c:a", "ac3", "-ac", "6", "-shortest")
    # 1080p H.264 + AAC 5.1 (Rokus need that audio converted)
    _clip(lib / "Other Film 1999 1080p.mp4",
          "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=24:duration=1", "-f", "lavfi", "-i", "sine=duration=1",
          "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-ac", "6", "-shortest")
    # TV episode in a Plex-style folder tree
    _clip(lib / "Cool Show" / "Season 01" / "Cool Show S01E02.mkv",
          "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=1", "-f", "lavfi", "-i", "sine=duration=1",
          "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-ac", "2", "-shortest")
    (lib / "Broken Thing 2001.mkv").write_bytes(os.urandom(200_000))        # junk with a video extension
    (lib / "Some Movie (2020)" / "Sample").mkdir()                            # release samples: Plex skips them, so do we
    shutil.copy(lib / "Other Film 1999 1080p.mp4", lib / "Some Movie (2020)" / "Sample" / "clip.mp4")
    shutil.copy(lib / "Other Film 1999 1080p.mp4", lib / "Other.Film.1999.1080p.sample.mp4")
    (lib / "Half Downloaded 2024.mkv.!qB").write_bytes(b"\0" * 1000)         # qBittorrent in-progress file
    (lib / "$RECYCLE.BIN").mkdir()
    shutil.copy(lib / "Other Film 1999 1080p.mp4", lib / "$RECYCLE.BIN" / "Deleted Movie 2010.mp4")
    return lib


@pytest.fixture(autouse=True)
def _one_attempt_by_default(monkeypatch):
    """Auto-retry would turn every 'this job fails' test into a slow 'this job retries' one. Tests about
    retrying set jobs.max_attempts themselves."""
    from reeldeal import config
    monkeypatch.setitem(config.DEFAULT_SETTINGS["jobs"], "max_attempts", 1)


@pytest.fixture(scope="session")
def hevc_nvenc():
    from reeldeal.web.encode_api import capabilities
    if not FFMPEG or not capabilities().get("hevc_nvenc"):
        pytest.skip("No working HEVC NVENC device")
