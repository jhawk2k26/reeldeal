"""End-to-end scanner test on a tiny fake library built with real ffmpeg-encoded clips."""

import os
import shutil
import time

import pytest

from reeldeal import db
from reeldeal.analysis.devices import EXAMPLE_SETUPS
from reeldeal.config import Settings
from reeldeal.scanner import Scanner

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg + ffprobe on PATH")


def _scan(tmp_path, lib):
    settings = Settings(tmp_path)
    settings.data["scan"]["min_size_mb"] = 0
    settings.data["setups"] = EXAMPLE_SETUPS  # new installs start with no TVs
    sc = Scanner(tmp_path / "t.db", settings)
    assert sc.start([{"display": str(lib), "path": str(lib)}])
    sc.wait(120)
    return sc.snapshot(), db.connect(tmp_path / "t.db")


def test_scan_end_to_end(tmp_path, library):
    state, conn = _scan(tmp_path, library)
    assert state["phase"] == "done", state
    assert state["found"] == 5 and state["incomplete"] == 1 and state["probed"] == 4
    rows = {r["path"].replace(str(library), "").lstrip("\\/"): r for r in db.rows(conn)}
    assert not any("RECYCLE" in p for p in rows)                       # excluded folder skipped

    hdr = rows[os.path.join("Some Movie (2020)", "Some.Movie.2020.2160p.HDR.x265.mkv")]
    assert hdr["res"] == "4K" and hdr["hdr"] == "HDR10" and hdr["codec"] == "hevc" and hdr["bit_depth"] == 10
    assert hdr["playback"] == {"vizio": "direct", "samsung": "direct"}

    film = rows["Other Film 1999 1080p.mp4"]
    assert film["playback"]["samsung"] == "audio_convert" and "audio-convert" in film["attention"]

    ep = rows[os.path.join("Cool Show", "Season 01", "Cool Show S01E02.mkv")]
    assert (ep["kind"], ep["show"], ep["season"], ep["episode"]) == ("episode", "Cool Show", 1, 2)

    assert rows["Broken Thing 2001.mkv"]["status"] == "broken" and rows["Broken Thing 2001.mkv"]["attention"] == ["broken"]
    assert rows["Half Downloaded 2024.mkv.!qB"]["status"] == "incomplete"


def test_rescan_is_incremental_and_tracks_deletes(tmp_path, library):
    state, conn = _scan(tmp_path, library)
    assert state["probed"] == 4
    # Nothing changed: nothing re-probed.
    state, conn = _scan(tmp_path, library)
    assert state["probed"] == 0 and state["unchanged"] == 4
    # Touch one file (new mtime) and delete another.
    target = library / "Other Film 1999 1080p.mp4"
    later = time.time() + 60
    os.utime(target, (later, later))
    (library / "Cool Show" / "Season 01" / "Cool Show S01E02.mkv").unlink()
    state, conn = _scan(tmp_path, library)
    assert state["probed"] == 1 and state["removed"] == 1
    assert len(db.rows(conn)) == 4  # 3 videos + the in-progress download


def test_unreadable_folder_mid_walk_removes_nothing(tmp_path, library, monkeypatch):
    """A Wi-Fi blip while walking must not make files 'disappear' from the library."""
    state, conn = _scan(tmp_path, library)
    assert len(db.rows(conn)) == 5
    import reeldeal.scanner as scanner_mod

    real_scandir = os.scandir

    def flaky_scandir(path):
        if str(path).endswith("Season 01"):
            raise OSError(64, "The specified network name is no longer available")
        return real_scandir(path)

    monkeypatch.setattr(scanner_mod.os, "scandir", flaky_scandir)
    state, conn = _scan(tmp_path, library)
    assert state["phase"] == "done" and "couldn't be read" in state["message"]
    assert state["removed"] == 0 and len(db.rows(conn)) == 5  # the episode is still listed


def test_unreachable_source_reports_error(tmp_path):
    settings = Settings(tmp_path)
    sc = Scanner(tmp_path / "t.db", settings)
    sc.start([{"display": "X:\\gone", "path": str(tmp_path / "does-not-exist")}])
    sc.wait(30)
    snap = sc.snapshot()
    assert snap["phase"] == "done" and snap["errors"] == 1 and "not reachable" in snap["recent_errors"][0]["error"]


def test_zero_filled_tail_is_broken(tmp_path):
    """Cars 2 on the real share: right size, good header, all zeros from 53% on. ffprobe says fine."""
    import subprocess
    from reeldeal.probe import mark_zero_fill, zero_fill
    lib = tmp_path / "lib"
    lib.mkdir()
    good, bad = lib / "Good (2010).mkv", lib / "Cars 2 (2011).mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=10",
                    "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", str(good)], check=True)
    data = good.read_bytes()
    assert len(data) > 64 * 1024 * 20 * 4, len(data)
    cut = len(data) // 2
    bad.write_bytes(data[:cut] + bytes(len(data) - cut))  # what an unfinished download looks like
    assert zero_fill(str(good), len(data)) == []
    hits = zero_fill(str(bad), len(data))
    assert hits and hits[0] > 0.5 and len(hits) >= 9
    assert zero_fill(str(bad), 1000) == []  # too small to judge
    m = mark_zero_fill({"ok": True, "problems": []}, hits)
    assert m["ok"] is False and "unfinished download" in m["problems"][0]

    state, conn = _scan(tmp_path, lib)
    rows = {os.path.basename(r["path"]): r for r in db.rows(conn)}
    assert rows["Good (2010).mkv"]["status"] == "ok"
    assert rows["Cars 2 (2011).mkv"]["status"] == "broken" and rows["Cars 2 (2011).mkv"]["attention"] == ["broken"]
