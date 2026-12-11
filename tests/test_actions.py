"""Phase 2 actions end to end on ffmpeg-made clips shaped like real library problems.

2.4 free-fix: a Cars 2-shaped file (TrueHD default + a DD+ 5.1 track) ends with exactly one
default audio track, the DD+ one, and plays directly on both TVs after the rescan.
"""

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from reeldeal import db
from reeldeal.actions import disposition_args
from reeldeal.analysis.devices import EXAMPLE_SETUPS
from reeldeal.config import Settings
from reeldeal.jobs import JobError, JobRunner
from reeldeal.scanner import Scanner

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG or not shutil.which("ffprobe"), reason="needs ffmpeg + ffprobe")


def make(path: Path, *audio, extra=()):
    """A 4 s 1080p H.264 clip; each audio is (codec, channels, default?, title, extra args)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    args = [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=24:duration=4"]
    for i, _ in enumerate(audio):
        args += ["-f", "lavfi", "-i", f"sine=frequency={330 + 110 * i}:duration=4"]
    args += ["-map", "0"] + [x for i in range(len(audio)) for x in ("-map", str(i + 1))]
    args += ["-c:v", "libx264", "-preset", "ultrafast"]
    for i, (codec, ch, default, title, more) in enumerate(audio):
        args += [f"-c:a:{i}", codec, f"-ac:a:{i}", str(ch), f"-disposition:a:{i}", "default" if default else "0",
                 f"-metadata:s:a:{i}", "language=eng", f"-metadata:s:a:{i}", f"title={title}", *more]
    args += [*extra, str(path)]
    subprocess.run(args, check=True)
    return path


@pytest.fixture()
def rig(tmp_path):
    root = tmp_path / "share"
    root.mkdir()
    settings = Settings(tmp_path)
    settings.data["scan"]["min_size_mb"] = 0
    settings.data["setups"] = EXAMPLE_SETUPS
    settings.data["sources"] = [{"display": str(root), "path": str(root), "enabled": True}]
    sc = Scanner(tmp_path / "t.db", settings)
    runner = JobRunner(tmp_path / "t.db", settings, tmp_path)
    runner.rescan = sc.rescan_one
    runner.start()

    def scan():
        sc.start(settings["sources"])
        sc.wait(60)
        return db.connect(tmp_path / "t.db")
    yield root, scan, runner
    runner.stop()


def wait(runner, job_id, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        j = runner.get(job_id)
        if j["state"] in ("done", "failed", "cancelled"):
            return j
        time.sleep(0.05)
    raise AssertionError("job never finished")


def file_id(conn, path):
    return conn.execute("SELECT id FROM files WHERE path = ?", (str(path),)).fetchone()[0]


def test_disposition_args():
    audio = [{"forced": False}, {"forced": True}, {"forced": False}]
    assert disposition_args(audio, 1) == ["-disposition:a:0", "0", "-disposition:a:1", "default+forced",
                                          "-disposition:a:2", "0"]
    assert disposition_args(audio, 0)[1::2] == ["default", "forced", "0"]


@needs_ffmpeg
def test_free_fix_cars2_shape(rig):
    root, scan, runner = rig
    movie = make(root / "Cars 2 (2011)" / "Cars 2 (2011).mkv",
                 ("truehd", 6, True, "TrueHD 5.1", ["-strict", "-2", "-ch_layout:a:0", "5.1(side)"]),  # ffmpeg can't encode TrueHD 7.1
                 ("eac3", 6, False, "DD+ 5.1", []))
    conn = scan()
    fid = file_id(conn, movie)
    rec = db.get(conn, fid)
    assert "free-fix" in rec["row"]["attention"], rec["row"]
    fix = next(f for f in rec["analysis"]["estimate"]["fixes"] if f["id"] == "default-track")
    assert fix["track_index"] == 1
    assert set(rec["row"]["playback"].values()) == {"audio_convert"}

    j = wait(runner, runner.submit(fid, "free-fix")["id"])
    assert j["state"] == "done", (j["error"], j["log_tail"])

    rec = db.get(conn, fid)  # rescanned by the job
    defaults = [(a["codec"], a["default"]) for a in rec["media"]["audio"]]
    assert defaults == [("truehd", False), ("eac3", True)]  # exactly one default: the DD+ one
    assert rec["row"]["playback"] == {"vizio": "direct", "samsung": "direct"}
    assert "free-fix" not in rec["row"]["attention"]
    assert len(rec["media"]["audio"]) == 2 and rec["media"]["audio"][0]["title"] == "TrueHD 5.1"  # nothing lost
    q = root / ".reeldeal-quarantine" / "Cars 2 (2011)" / "Cars 2 (2011).mkv"
    assert q.exists()


@needs_ffmpeg
def test_free_fix_keeps_forced_flag_and_mp4(rig):
    root, scan, runner = rig
    movie = make(root / "Film (2019).mp4",
                 ("aac", 6, True, "AAC 5.1", []),
                 ("ac3", 6, False, "DD 5.1", ["-disposition:a:1", "forced"]))
    conn = scan()
    fid = file_id(conn, movie)
    j = wait(runner, runner.submit(fid, "free-fix")["id"])
    assert j["state"] == "done", (j["error"], j["log_tail"])
    audio = db.get(conn, fid)["media"]["audio"]
    assert [(a["codec"], a["default"], a["forced"]) for a in audio] == [("aac", False, False), ("ac3", True, True)]
    assert movie.suffix == ".mp4" and movie.exists()


@needs_ffmpeg
def test_free_fix_refuses_when_nothing_to_fix(rig):
    root, scan, runner = rig
    movie = make(root / "Fine (2018).mkv", ("ac3", 6, True, "DD 5.1", []))
    conn = scan()
    fid = file_id(conn, movie)
    j = wait(runner, runner.submit(fid, "free-fix")["id"])
    assert j["state"] == "failed" and "no free fix" in j["error"]
    j = wait(runner, runner.submit(fid, "free-fix", {"track_index": 3})["id"])
    assert j["state"] == "failed" and "doesn't exist" in j["error"]
    j = wait(runner, runner.submit(fid, "free-fix", {"track_index": 0})["id"])
    assert j["state"] == "failed" and "already the only default" in j["error"]
    assert not (root / ".reeldeal-quarantine").exists()
    assert JobError  # (imported for readers: builders refuse with JobError)


# ---------------------------------------------------------------- 2.5 add-dd
def test_add_dd_source_skips_commentary():
    from reeldeal.actions import add_dd_source, dd_layout
    audio = [{"default": True, "commentary": True}, {"default": False, "commentary": False}]
    assert add_dd_source(audio) == 1
    assert add_dd_source([{"default": False}, {"default": True}]) == 1
    assert dd_layout({"channels": 8})[:2] == (6, "640k") and "7.1" in dd_layout({"channels": 8})[2]
    assert dd_layout({"channels": 6}) == (6, "640k", None)
    assert dd_layout({"channels": 2}) == (2, "192k", None)


@needs_ffmpeg
def test_add_dd_talladega_shape(rig):
    """DTS 5.1 default (the Samsung can't play DTS): gets DD 5.1 640k first + default, DTS kept."""
    root, scan, runner = rig
    movie = make(root / "Talladega Nights (2006)" / "Talladega Nights (2006).mkv",
                 ("dca", 6, True, "DTS 5.1", ["-strict", "-2"]),
                 ("aac", 2, False, "Commentary", ["-disposition:a:1", "comment"]),
                 extra=["-metadata", "title=Talladega Nights"])
    conn = scan()
    fid = file_id(conn, movie)
    rec = db.get(conn, fid)
    assert rec["row"]["playback"]["samsung"] == "audio_convert"
    assert any(f["id"] == "add-dd" for f in rec["analysis"]["estimate"]["fixes"])

    j = wait(runner, runner.submit(fid, "add-dd")["id"])
    assert j["state"] == "done", (j["error"], j["log_tail"])
    assert j["result"]["added"] == "Dolby Digital 5.1" and j["result"]["made_from"].startswith("track 1 (DTS")

    rec = db.get(conn, fid)
    audio = rec["media"]["audio"]
    assert [(a["codec"], a["channels"], a["default"]) for a in audio] == [("ac3", 6, True), ("dts", 6, False), ("aac", 2, False)]
    assert audio[0]["bitrate"] == 640_000 and audio[0]["title"] == "Dolby Digital 5.1" and audio[0]["language"] == "eng"
    assert audio[2]["commentary"]  # flags on the other tracks survive
    assert rec["row"]["playback"]["samsung"] == "direct"
    assert rec["media"]["title_tag"] == "Talladega Nights"  # file metadata kept

    # undo puts the DTS-only original back
    runner.undo(j["id"])
    assert [a["codec"] for a in db.get(conn, fid)["media"]["audio"]] == ["dts", "aac"]


@needs_ffmpeg
def test_add_dd_from_non_commentary_and_mp4(rig):
    root, scan, runner = rig
    # MKV keeps per-track titles, so a commentary default is spotted and skipped
    mkv = make(root / "Other (2015).mkv",
               ("aac", 2, True, "Director commentary", []),
               ("aac", 6, False, "AAC 5.1", []))
    # MP4 stays MP4
    mp4 = make(root / "Third (2016).mp4", ("aac", 6, True, "AAC 5.1", []))
    conn = scan()
    j = wait(runner, runner.submit(file_id(conn, mkv), "add-dd")["id"])
    assert j["state"] == "done", (j["error"], j["log_tail"])
    audio = db.get(conn, file_id(conn, mkv))["media"]["audio"]
    assert [(a["codec"], a["channels"], a["default"]) for a in audio] == [("ac3", 6, True), ("aac", 2, False), ("aac", 6, False)]
    j = wait(runner, runner.submit(file_id(conn, mp4), "add-dd")["id"])
    assert j["state"] == "done", (j["error"], j["log_tail"])
    audio = db.get(conn, file_id(conn, mp4))["media"]["audio"]
    assert [(a["codec"], a["default"]) for a in audio] == [("ac3", True), ("aac", False)]
    assert mp4.exists() and mp4.suffix == ".mp4"


@needs_ffmpeg
def test_add_dd_refusals(rig):
    root, scan, runner = rig
    stereo = make(root / "Stereo (2010).mkv", ("aac", 2, True, "AAC", []))
    has_dd = make(root / "HasDD (2011).mkv", ("dca", 6, True, "DTS", ["-strict", "-2"]), ("ac3", 6, False, "DD", []))
    conn = scan()
    j = wait(runner, runner.submit(file_id(conn, stereo), "add-dd")["id"])
    assert j["state"] == "failed" and "Stereo AAC" in j["error"]
    j = wait(runner, runner.submit(file_id(conn, has_dd), "add-dd")["id"])
    assert j["state"] == "failed" and "free fix" in j["error"]


# ---------------------------------------------------------------- 2.7 shrink
def _has_nvenc():
    if not FFMPEG:
        return False
    return " hevc_nvenc " in subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout


needs_nvenc = pytest.mark.skipif(not _has_nvenc(), reason="no NVENC here")


def test_for_first_video():
    from reeldeal.actions import for_first_video
    assert for_first_video(["-c:v", "hevc_nvenc", "-preset", "p7", "-b:v", "0", "-cq", "22"]) == \
        ["-c:v:0", "hevc_nvenc", "-preset:v:0", "p7", "-b:v:0", "0", "-cq:v:0", "22"]


@needs_nvenc
def test_shrink_hdr10_with_dd_in_one_pass(rig):
    """A fat HDR10 file with DTS: shrinks to HEVC 10-bit, keeps HDR10 tags + mastering/MaxCLL,
    adds the DD track in the same pass, and the original waits in quarantine."""
    root, scan, runner = rig
    movie = root / "Big HDR (2020)" / "Big HDR (2020).mkv"
    movie.parent.mkdir(parents=True)
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=24:duration=8",
                    "-f", "lavfi", "-i", "sine=duration=8",
                    "-vf", "format=yuv420p10le,setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc",
                    "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
                    "log-level=none:crf=4:hdr10=1:repeat-headers=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)"
                    "WP(15635,16450)L(10000000,1):max-cll=1000,400",
                    "-c:a", "dca", "-strict", "-2", "-ac", "6", str(movie)], check=True)
    conn = scan()
    fid = file_id(conn, movie)
    before = db.get(conn, fid)
    assert before["media"]["video"]["hdr_base"] == "HDR10" and before["media"]["video"]["mastering"]

    j = wait(runner, runner.submit(fid, "shrink", {"preset": "good", "add_dd": True})["id"], timeout=180)
    assert j["state"] == "done", (j["error"], j["log_tail"])
    assert j["result"]["cq"] == 28 and j["result"]["added_dd"] and j["result"]["size_after"] < j["result"]["size_before"]
    after = db.get(conn, fid)
    v = after["media"]["video"]
    assert v["codec"] == "hevc" and v["bit_depth"] == 10 and v["hdr_base"] == "HDR10"
    assert v["mastering"] and v["content_light"]["max_cll"] == 1000
    assert [(a["codec"], a["default"]) for a in after["media"]["audio"]] == [("ac3", True), ("dts", False)]
    assert (root / ".reeldeal-quarantine" / "Big HDR (2020)" / "Big HDR (2020).mkv").exists()


@needs_nvenc
def test_shrink_sdr_uses_sample_cq_and_refuses_bigger(rig):
    root, scan, runner = rig
    movie = make(root / "Plain (2004).mkv", ("ac3", 6, True, "DD", []))  # tiny ultrafast H.264: shrink won't win
    conn = scan()
    fid = file_id(conn, movie)
    rec = db.get(conn, fid)
    db.sample_add(conn, {"file_id": fid, "job_id": None, "file_size": rec["size"], "file_mtime": rec["mtime"],
                         "created": time.time(), "preset": "great", "target": 93.0, "encoder": "hevc_nvenc",
                         "cq": 51, "passed": 1, "model": "vmaf", "approximate": 0, "vmaf_mean": 93.5, "vmaf_p5": 91,
                         "vmaf_min": 90, "projected_size": 1, "elapsed": 1.0, "detail": {}})
    j = wait(runner, runner.submit(fid, "shrink", {"preset": "great"})["id"], timeout=120)
    if j["state"] == "done":  # CQ 51 makes it tiny, so it should be done, from the sample's CQ
        assert j["result"]["cq"] == 51 and j["result"]["cq_from"].startswith("from the sample")
    else:
        pytest.fail(f"{j['error']} {j['log_tail']}")
    j = wait(runner, runner.submit(fid, "shrink", {"preset": "excellent", "cq": 0.5})["id"], timeout=120)
    assert j["state"] == "failed" and "isn't smaller" in j["error"]  # near-lossless HEVC of an already-HEVC file


def test_apply_clip_result():
    from reeldeal.actions import apply_clip_result
    setups = [{"id": "den", "tv": {"dts": None, "hdr10plus": None}}]
    assert apply_clip_result(setups, "den", "dts", "no_sound") == {"tv.dts": False}
    assert apply_clip_result(setups, "den", "hdr10plus", "played_fine") == {"tv.hdr10plus": True}
    assert apply_clip_result(setups, "den", "dv8", "wrong_colors") == {"dv8_ok": False}
    assert setups[0] == {"id": "den", "tv": {"dts": False, "hdr10plus": True}, "dv8_ok": False}
    assert apply_clip_result(setups, "den", "general", "no_sound") == {}
    with pytest.raises(JobError):
        apply_clip_result(setups, "den", "dts", "wrong_colors")  # not an answer to a sound test
    with pytest.raises(JobError):
        apply_clip_result(setups, "kitchen", "dts", "played_fine")


@needs_ffmpeg
def test_test_clip_lands_next_to_the_library(rig):
    root, scan, runner = rig
    src = make(root / "Heat (1995)" / "Heat (1995).mkv", ("ac3", 6, True, "Surround", ()))
    conn = scan()
    j = wait(runner, runner.submit(file_id(conn, src), "test-clip", {"test": "dts"})["id"])
    assert j["state"] == "done", j.get("error")
    clip = Path(j["result"]["clip"])
    assert clip.parent == root / "ReelDeal Test Clips" and clip.name == "Heat (1995) - DTS sound test.mkv"
    assert clip.exists() and src.exists() and j["result"]["outcomes"] == ["no_sound", "played_fine"]
    j2 = wait(runner, runner.submit(file_id(conn, src), "test-clip", {"test": "dts"})["id"])
    assert Path(j2["result"]["clip"]) != clip  # never overwrites an earlier clip
    bad = wait(runner, runner.submit(file_id(conn, src), "test-clip", {"test": "smell-o-vision"})["id"])
    assert bad["state"] == "failed" and "Unknown test" in bad["error"]
    conn = scan()  # the clips folder is excluded: no new library rows
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1


@needs_ffmpeg
def test_add_dd_is_not_fooled_by_dd_plus(rig):
    """DD+ (E-AC3) is exactly what many TVs can't pass through, so it doesn't count as 'already has DD'."""
    root, scan, runner = rig
    ddp = make(root / "DDPlus (2012).mkv", ("eac3", 6, True, "DD+", []))
    conn = scan()
    j = wait(runner, runner.submit(file_id(conn, ddp), "add-dd")["id"])
    assert "compatible Dolby Digital" not in (j.get("error") or "")


def test_sdr_color_copies_the_source_tags():
    from reeldeal.sample import SDR_COLOR, _sdr_color
    assert _sdr_color(None) == SDR_COLOR
    assert _sdr_color({"color_primaries": None}) == SDR_COLOR
    pal = _sdr_color({"color_primaries": "bt470bg", "color_transfer": "smpte170m", "color_space": "bt470bg"})
    assert pal == ["-color_primaries", "bt470bg", "-color_trc", "smpte170m", "-colorspace", "bt470bg", "-color_range", "tv"]
    assert "-color_trc" not in _sdr_color({"color_primaries": "bt709", "color_transfer": "unknown"})
