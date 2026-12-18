"""Phase 2.3: the safe swap, on a temp "share" with real ffmpeg-made videos.

Checks that the original lands in quarantine, the new file sits at the original path, undo puts the
original back byte for byte, and a failed verify leaves the original untouched.
"""

import hashlib
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from reeldeal import db
from reeldeal.analysis.devices import EXAMPLE_SETUPS
from reeldeal.config import Settings
from reeldeal.jobs import JobRunner, Plan
from reeldeal.scanner import Scanner
from reeldeal.swap import Expect, check_output, decode_points, quarantine_path, safe_swap

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG or not shutil.which("ffprobe"), reason="needs ffmpeg + ffprobe")


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture()
def share(tmp_path):
    """A share with one movie: H.264 + AC-3 5.1 (default) + AAC stereo + a subtitle track."""
    root = tmp_path / "share"
    movie = root / "Movies" / "Film (2020)" / "Film (2020).mkv"
    movie.parent.mkdir(parents=True)
    srt = tmp_path / "subs.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8")
    subprocess.run([FFMPEG, "-v", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=660:duration=3", "-i", str(srt),
                    "-map", "0", "-map", "1", "-map", "2", "-map", "3",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a:0", "ac3", "-ac:a:0", "6", "-c:a:1", "aac", "-ac:a:1", "2",
                    "-c:s", "srt", "-disposition:a:0", "default", "-disposition:a:1", "0", str(movie)], check=True)
    return root, movie


@pytest.fixture()
def rig(tmp_path, share):
    root, movie = share
    settings = Settings(tmp_path)
    settings.data["scan"]["min_size_mb"] = 0
    settings.data["setups"] = EXAMPLE_SETUPS
    settings.data["sources"] = [{"display": str(root), "path": str(root), "enabled": True}]
    sc = Scanner(tmp_path / "t.db", settings)
    sc.start(settings["sources"])
    sc.wait(60)
    runner = JobRunner(tmp_path / "t.db", settings, tmp_path)
    runner.rescan = sc.rescan_one
    runner.start()
    conn = db.connect(tmp_path / "t.db")
    fid = conn.execute("SELECT id FROM files WHERE path = ?", (str(movie),)).fetchone()[0]
    yield runner, conn, fid, root, movie
    runner.stop()


def flip_default(ctx):
    """Like 2.4's free-fix: copy everything, make audio track 2 the default."""
    out = ctx.work / "out.mkv"
    cmd = [FFMPEG, "-hide_banner", "-y", "-i", ctx.file["path"], "-map", "0", "-c", "copy",
           "-disposition:a:0", "0", "-disposition:a:1", "default", str(out)]
    return Plan(cmd=cmd, finish=lambda c: safe_swap(c, out, Expect(default_audio=1)))


def drop_a_track(ctx):
    out = ctx.work / "out.mkv"
    cmd = [FFMPEG, "-hide_banner", "-y", "-i", ctx.file["path"], "-map", "0:v", "-map", "0:a:0", "-map", "0:s", "-c", "copy", str(out)]
    return Plan(cmd=cmd, finish=lambda c: safe_swap(c, out, Expect(default_audio=0)))


def run_job(runner, fid, action):
    job = runner.submit(fid, action)
    end = time.time() + 60
    while time.time() < end and runner.get(job["id"])["state"] not in ("done", "failed", "cancelled"):
        time.sleep(0.05)
    return runner.get(job["id"])


@needs_ffmpeg
def test_swap_then_undo(rig, tmp_path):
    runner, conn, fid, root, movie = rig
    before = sha(movie)
    runner.builders["free-fix"] = flip_default
    j = run_job(runner, fid, "free-fix")
    assert j["state"] == "done", (j["error"], j["log_tail"])

    q = root / ".reeldeal-quarantine" / "Movies" / "Film (2020)" / "Film (2020).mkv"
    assert q.exists() and sha(q) == before  # the original, untouched, in quarantine
    assert (root / ".reeldeal-quarantine" / ".plexignore").read_text(encoding="utf-8").strip() == "*"
    assert movie.exists() and sha(movie) != before and sha(movie) == j["undo"]["new_sha256"]
    assert not list(movie.parent.glob("*.reeldeal-tmp*"))
    assert j["undo"]["quarantine"] == str(q) and j["undo"]["original"] == str(movie)
    assert not (tmp_path / "work" / f"job-{j['id']}").exists()

    rec = db.get(conn, fid)  # rescanned in place: same row, new facts
    assert [a["default"] for a in rec["media"]["audio"]] == [False, True]
    assert rec["size"] == movie.stat().st_size

    # a second swap of the same file keeps both originals (no overwrite in quarantine)
    assert quarantine_path(movie, str(root), ".reeldeal-quarantine").name == "Film (2020) (2).mkv"

    u = runner.undo(j["id"])
    assert u["state"] == "undone"
    assert sha(movie) == before  # byte for byte
    undone = q.with_name("Film (2020).reeldeal-undone.mkv")
    assert undone.exists() and sha(undone) == j["undo"]["new_sha256"]
    assert not q.exists()
    assert [a["default"] for a in db.get(conn, fid)["media"]["audio"]] == [True, False]


@needs_ffmpeg
def test_failed_verify_leaves_original_alone(rig):
    runner, conn, fid, root, movie = rig
    before, mtime = sha(movie), movie.stat().st_mtime
    runner.builders["free-fix"] = drop_a_track
    j = run_job(runner, fid, "free-fix")
    assert j["state"] == "failed"
    assert "Verify failed" in j["error"] and "1 audio track(s), expected 2" in j["error"]
    assert sha(movie) == before and movie.stat().st_mtime == mtime
    assert not (root / ".reeldeal-quarantine").exists()
    assert not list(movie.parent.glob("*.reeldeal-tmp*"))
    assert j["undo"] is None


@needs_ffmpeg
def test_original_changed_while_queued(rig):
    runner, conn, fid, root, movie = rig
    runner.builders["free-fix"] = flip_default
    seen = []

    def touch_on_verify(job_id, job):  # someone re-downloads the movie mid-job
        if job["state"] == "verifying" and not seen:
            seen.append(1)
            with open(movie, "ab") as f:
                f.write(b"\0")
    runner.listeners.append(touch_on_verify)
    size = movie.stat().st_size
    j = run_job(runner, fid, "free-fix")
    assert j["state"] == "failed" and "changed since the last scan" in j["error"]
    assert movie.stat().st_size == size + 1  # still the (changed) original, not swapped
    assert not (root / ".reeldeal-quarantine").exists() and not list(movie.parent.glob("*.reeldeal-tmp*"))


def _media(**video):
    return {"duration": 100.0, "video": {"codec": "hevc", "width": 3840, "height": 2160, **video},
            "audio": [{"default": True}, {"default": False}]}


RAW = {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}, {"codec_type": "audio"}, {"codec_type": "subtitle"}]}
HDR = dict(hdr_base="HDR10", color_transfer="smpte2084", color_primaries="bt2020", bit_depth=10,
           mastering={"max_nits": 1000}, content_light={"max_cll": 900})


def test_check_output_rules():
    src = _media(**HDR)
    assert check_output(RAW, src, RAW, _media(**HDR), Expect()) == []
    # HDR tags lost (the FFmpeg 9.1 libx265 trap from the handoff)
    p = check_output(RAW, src, RAW, _media(hdr_base="SDR", color_transfer="unknown", color_primaries="unknown", bit_depth=10), Expect())
    assert any("transfer" in x for x in p) and any("colors" in x for x in p) and any("mastering" in x for x in p)
    p = check_output(RAW, src, RAW, _media(**{**HDR, "content_light": None}), Expect())
    assert p == ["HDR brightness info (MaxCLL/MaxFALL) is missing"]
    # an SDR source with no mastering info doesn't need any
    assert check_output(RAW, _media(hdr_base="SDR"), RAW, _media(hdr_base="SDR"), Expect()) == []
    # duration: 0.5 s slack
    assert check_output(RAW, src, RAW, {**_media(**HDR), "duration": 100.4}, Expect()) == []
    assert "length" in check_output(RAW, src, RAW, {**_media(**HDR), "duration": 99.4}, Expect())[0]
    # codec / resolution
    assert "video is h264" in check_output(RAW, src, RAW, _media(**{**HDR, "codec": "h264"}), Expect())[0]
    assert check_output(RAW, _media(codec="h264"), RAW, _media(codec="hevc"), Expect(video_codec="hevc")) == []
    # default audio: exactly one, the intended one
    two = {**_media(**HDR), "audio": [{"default": True}, {"default": True}]}
    assert "2 audio tracks are marked default" in check_output(RAW, src, RAW, two, Expect())[0]
    assert "should be only track 2" in check_output(RAW, src, RAW, _media(**HDR), Expect(default_audio=1))[0]
    # add-dd: one more audio track expected
    raw3 = {"streams": RAW["streams"] + [{"codec_type": "audio"}]}
    assert check_output(RAW, src, raw3, _media(**HDR), Expect(audio_count=3)) == []
    assert "3 audio track(s), expected 2" in check_output(RAW, src, raw3, _media(**HDR), Expect())[0]


def test_decode_points():
    assert decode_points(600) == [(None, None)]
    assert decode_points(7200) == [(1440.0, 120.0), (3600.0, 120.0), (5760.0, 120.0)]


@needs_ffmpeg
@pytest.mark.parametrize("failure", ["mkdir", "rename"])
def test_disk_full_settles_failed(rig, monkeypatch, failure):
    from reeldeal import swap
    runner, conn, fid, root, movie = rig
    runner.builders["free-fix"] = flip_default
    monkeypatch.setattr(runner, "max_attempts", lambda: 1)
    original = sha(movie)
    rename = swap.os.rename

    def fail(src, dst):
        if src == swap.tmp_path_for(movie):
            raise OSError(28, "disk full")
        rename(src, dst)

    mkdir = Path.mkdir

    def fail_mkdir(path, *args, **kwargs):
        if path == root / ".reeldeal-quarantine" / "Movies" / movie.parent.name:
            raise OSError(28, "disk full")
        mkdir(path, *args, **kwargs)

    if failure == "mkdir":
        monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    else:
        monkeypatch.setattr(swap.os, "rename", fail)
    job = run_job(runner, fid, "free-fix")
    assert job["state"] == "failed" and not job["journal"] and "disk full" in job["error"]
    assert sha(movie) == original and not job["undo"] and not swap.tmp_path_for(movie).exists()


def test_failed_swap_keeps_substituted_staging_file(tmp_path, monkeypatch):
    from reeldeal import swap
    original, staged = tmp_path / "movie", tmp_path / "stage"
    original.write_bytes(b"original")
    staged.write_bytes(b"encoded")

    def refuse(*args):
        staged.write_bytes(b"another file")
        raise PermissionError()

    monkeypatch.setattr(swap.os, "rename", refuse)
    with pytest.raises(swap.JobError, match="changed"):
        swap.swap_in(original, staged, str(tmp_path), "held", q=tmp_path / "held")
    assert original.read_bytes() == b"original"
    assert staged.read_bytes() == b"another file"


def test_cancel_during_copy_excludes_partial_from_scans(tmp_path):
    from threading import Event
    from types import SimpleNamespace
    from reeldeal import naming, swap
    original, encoded = tmp_path / "movie.MKV", tmp_path / "encoded.mkv"
    original.write_bytes(b"original")
    encoded.write_bytes(b"output")
    ctx = SimpleNamespace(cancelled=Event())
    ctx.cancelled.set()
    with pytest.raises(swap.JobError, match="cancelled"):
        swap.stage_copy(ctx, encoded, original)
    partial = swap.tmp_path_for(original)
    assert original.read_bytes() == b"original" and partial.exists()
    assert naming.is_video(original.name) and not naming.is_video(partial.name)
    with pytest.raises(swap.JobError, match="already exists"):
        swap.stage_copy(ctx, encoded, original)
